import hashlib, json, math, os, subprocess, tempfile, wave
from pathlib import Path
import urllib.request, urllib.parse, urllib.error, time
import numpy as np
from faster_whisper import WhisperModel
from huggingface_hub import snapshot_download
MODEL = 'Systran/faster-whisper-small'
REV = '536b0662742c02347bc0e980a01041f333bce120'
ENGINE = 'faster-whisper 1.1.1 / ctranslate2 4.6.0; CPU int8; nl; beam 5; VAD'
EVENT = int(os.environ['EVENT_ID'])
MEDIA = int(os.environ['MEDIA_ID'])
FILE = os.environ['MEDIA_FILE']
SOURCE = f'https://wowza1.notubiz.nl/nbvod/_definst_/Almere/bestanden/S_03.12.26_NC_Almere_{FILE}.mp4/playlist.m3u8'
RUN = int(os.environ['GITHUB_RUN_ID'])
ATTEMPT = int(os.environ['GITHUB_RUN_ATTEMPT'])
ENDPOINT='https://yfnxuhuxdagomklpgswh.supabase.co/functions/v1/notubiz-whisper-worker-v1'
AUDIENCE='almere-notubiz-whisper-v1'
token_cache=None
token_until=0
def send(p,binary=False):
    global token_cache,token_until
    for attempt in range(3):
        try:
            if token_cache is None or time.monotonic()>=token_until:
                oidc_url=os.environ['ACTIONS_ID_TOKEN_REQUEST_URL']+'&audience='+urllib.parse.quote(AUDIENCE,safe='')
                token_req=urllib.request.Request(oidc_url,headers={'Authorization':'Bearer '+os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']})
                with urllib.request.urlopen(token_req,timeout=30) as resp:
                    token_cache=json.load(resp)['value']
                token_until=time.monotonic()+120
            req=urllib.request.Request(ENDPOINT,data=json.dumps(p,ensure_ascii=False).encode(),headers={'Authorization':'Bearer '+token_cache,'Content-Type':'application/json'},method='POST')
            with urllib.request.urlopen(req,timeout=60) as resp:
                if binary:
                    data=resp.read(786433)
                    if resp.headers.get_content_type().lower()!='video/mp2t' or len(data)>786432 or not data or len(data)%188:
                        raise RuntimeError('Invalid relay segment')
                    return data, int(resp.headers['X-Source-Bytes'])
                result=json.load(resp)
            if result.get('ok') is True:
                return result
            raise RuntimeError('Worker response not OK')
        except urllib.error.HTTPError as exc:
            details=exc.read(300).decode(errors='replace')
            if exc.code==401:
                token_cache=None
            elif exc.code<500 or attempt==2:
                raise RuntimeError(f'Worker HTTP {exc.code}: {details}') from None
            if attempt==2:
                raise RuntimeError(f'Worker HTTP {exc.code}: {details}') from None
        except (urllib.error.URLError,TimeoutError):
            if attempt==2:
                raise RuntimeError('Worker connection failed') from None
        time.sleep(2**attempt)
    raise RuntimeError('Worker connection failed')
send(dict(action='preflight',event_id=EVENT))
print('Database preflight OK', flush=True)
with tempfile.TemporaryDirectory() as work:
    audio = Path(work)/'source.wav'
    folder=Path(work)
    manifest=send(dict(action='manifest',event_id=EVENT))
    listed=manifest['segments']
    if not listed or len(listed)>2500 or not 0<manifest['duration']<=21600:
        raise RuntimeError('Invalid manifest')
    print(f"Manifest {len(listed)} segments; duration {manifest['duration']:.3f}s",flush=True)
    playlist=['#EXTM3U','#EXT-X-VERSION:3','#EXT-X-TARGETDURATION:30','#EXT-X-MEDIA-SEQUENCE:0']
    total_bytes=0
    total_source=0
    for idx,s in enumerate(listed):
        data,orig=send(dict(action='segment',event_id=EVENT,name=s['name']),binary=True)
        total_bytes+=len(data)
        total_source+=orig
        if total_bytes>400000000 or len(data)>=orig:
            raise RuntimeError('Relay size cap or missing audio filtering')
        name=f'part{idx:05d}.ts'
        (folder/name).write_bytes(data)
        playlist.extend([f"#EXTINF:{s['duration']},",name])
        if (idx+1)%30==0 or idx+1==len(listed):
            print(f'Relay event {EVENT}: {idx+1}/{len(listed)} segments; audio bytes={total_bytes}; source bytes={total_source}',flush=True)
    playlist.append('#EXT-X-ENDLIST')
    (folder/'audio.m3u8').write_text('\n'.join(playlist)+'\n')
    subprocess.run(['ffmpeg','-nostdin','-hide_banner','-loglevel','error','-y','-i',str(folder/'audio.m3u8'),'-map','0:a:0','-vn','-ac','1','-ar','16000','-af','aresample=async=1:first_pts=0','-c:a','pcm_s16le',str(audio)],check=True,timeout=3600)
    for path in folder.glob('part*.ts'):
        path.unlink()
    with audio.open('rb') as f:
        audio_hash = hashlib.file_digest(f,'sha256').hexdigest()
    with wave.open(str(audio),'rb') as w:
        rate, nframes = w.getframerate(), w.getnframes()
        duration = nframes/rate
    if abs(duration-manifest['duration'])>max(2,manifest['duration']*0.001):
        raise RuntimeError(f'Audio coverage mismatch: {duration:.3f}s vs {manifest["duration"]:.3f}s')
    if not 0 < duration <= 21600:
        raise RuntimeError('Unexpected audio duration')
    print(f'Audio extraction completed; duration={duration:.1f}s',flush=True)
    model_path = snapshot_download(MODEL,revision=REV,allow_patterns=['config.json','model.bin','tokenizer.json','vocabulary.*','preprocessor_config.json'])
    model = WhisperModel(model_path,device='cpu',compute_type='int8',cpu_threads=min(os.cpu_count() or 2,4))
    end = math.ceil(duration)
    for start in range(0,end,600):
        stop = min(start+600,end)
        a,b = max(0,start-5),min(duration,stop+5)
        with wave.open(str(audio),'rb') as src:
            if src.getnchannels()!=1 or src.getsampwidth()!=2 or rate!=16000:
                raise RuntimeError('Unexpected PCM format')
            first=int(a*rate)
            src.setpos(first)
            raw=src.readframes(min(nframes-first,int(b*rate)-first))
        samples=np.frombuffer(raw,dtype='<i2').astype(np.float32)/32768.0
        if not len(samples) or not np.isfinite(samples).all():
            raise RuntimeError('Invalid PCM array')
        segments,_=model.transcribe(samples,language='nl',beam_size=5,vad_filter=True,condition_on_previous_text=False)
        rows=[]
        for s in segments:
            left,right=max(0,a+s.start),min(duration,a+s.end)
            if not start <= (left+right)/2 < stop:
                continue
            rows.append(dict(start=round(left,3),end=round(right,3),text=s.text.strip(),avg_logprob=round(s.avg_logprob,4),no_speech_prob=round(s.no_speech_prob,4),compression_ratio=round(s.compression_ratio,4)))
        payload=json.dumps(rows,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
        if len(payload)>900000:
            raise RuntimeError('Transcript chunk exceeds storage bound')
        send(dict(action='store',event_id=EVENT,start=start,stop=stop,duration=duration,audio_sha=audio_hash,segments_json=payload.decode('utf-8')))
        print(f'Committed event {EVENT}: {start}-{stop}s, {len(rows)} segments',flush=True)
    print(f'Complete event {EVENT}: {end}s',flush=True)
