import reel_media as m
import re,base64,time,tempfile,subprocess,wave,math,array
from pathlib import Path

def audible(samples):
    return bool(samples) and sum(x*x for x in samples)/len(samples)>100

def duration_ok(seconds,expected):
    return 0<seconds<=181 and 0<expected<=180 and abs(seconds-expected)<=min(1,.05*expected)

def discard(record):
    for k in ('frames','still','cover'):
        if record and record.get(k):Path(record[k]).unlink(missing_ok=True)

def route(d,fallback):
    u=d['url']
    if not re.fullmatch(r'https://www\.instagram\.com/reel/[A-Za-z0-9_-]{1,80}/',u):raise ValueError('Invalid permalink')
    if d.get('frames') and d.get('speech_en'):return d
    if d.get('frames') or d.get('speech_en') or d.get('ocr'):d=dict(d,status='partial')
    try:r=fallback(u)
    except (OSError,RuntimeError,ValueError,TypeError,AttributeError,KeyError,subprocess.SubprocessError,wave.Error,EOFError):
        return dict(d,warnings=[*d.get('warnings',[]),'Browser interrupted; original evidence retained'])
    if not r or r.get('url')!=u:return d
    kept=d.get('frames') or d.get('speech_en') or d.get('ocr')
    if kept and d.get('seconds') and r.get('seconds') and abs(d['seconds']-r['seconds'])>1:
        discard(r)
        return dict(d,warnings=[*d.get('warnings',[]),'Browser duration conflicts; original evidence retained'])
    out={**d,**r,'route':'browser'}
    for k in ('frames','speech_en'):
        if d.get(k):out[k]=d[k]
    if r.get('frames') and r['frames']!=out['frames']:discard({'frames':r['frames']})
    out['status']='media_available' if r.get('coverage') and r.get('frames') and r.get('speech_en') else 'partial'
    if out['status']=='media_available':
        out.pop('access_gap',None)
        if 'warnings' in out:out['warnings']=[w for w in out['warnings'] if not w.startswith('Video not recovered')]
    return out

def capture(url,js,cdp,goto,wait):
    def browser(u):
        goto(u);cdp('Page.bringToFront');wait();time.sleep(1)
        js("document.querySelector('[aria-label=Close]')?.closest('[role=button],button')?.click()")
        for _ in range(20):
            if js('document.querySelectorAll("video").length===1 && document.querySelector("video").readyState>=2'):break
            time.sleep(.4)
        else:return None
        if js('location.origin+location.pathname')!=u:return None
        result=None;done=False
        try:
            js(Path(__file__).with_name('player.js').read_text())
            for _ in range(104):
                time.sleep(2)
                if js('!!window.relayDone'):break
            else:return None
            r=js('(()=>{const a=window.relayDone;return a.ok?{ok:true,duration:a.duration,size:a.audio.length,count:a.images.length}:{ok:false}})()')
            if not r.get('ok') or js('location.origin+location.pathname')!=u:return None
            if r['size']>4700000 or r['count']>12:return None
            r['audio']=''.join(js(f'window.relayDone.audio.slice({n},{n+131072})') for n in range(0,r['size'],131072))
            r['images']=[js(f'window.relayDone.images[{n}]') for n in range(r['count'])]
            with tempfile.TemporaryDirectory(dir=m.SCRATCH) as tmp:
                audio=Path(tmp)/'a.wav'; sheet=Path(tmp)/'sheet.jpg'
                m.command(['ffmpeg','-v','error','-protocol_whitelist','pipe','-f','webm','-i','pipe:0','-t','181','-ar','16000','-ac','1',str(audio)],input=base64.b64decode(r['audio'],validate=True))
                with wave.open(str(audio)) as w: samples=array.array('h',w.readframes(w.getnframes()))
                seconds=len(samples)/16000
                if not duration_ok(seconds,r['duration']):return None
                result=dict(url=u,seconds=round(seconds,2),coverage=True)
                if audible(samples):
                    try:speech=m.command([str(m.CUE/'.venv/bin/python'),'-B','-m','cue.tools','bench-asr',str(audio)],cwd=m.CUE).decode().partition('text:')[2].strip()
                    except (OSError,RuntimeError,subprocess.SubprocessError,UnicodeError):
                        speech='';result.update(coverage=False,speech_error='transcription unavailable')
                    if speech:result['speech_en']=speech[:12000]
                if len(r['images'])>=6:
                    try:
                        images=[]
                        for i,b in enumerate(r['images'][:12]):
                            p=Path(tmp)/f'{i}.jpg';p.write_bytes(base64.b64decode(b,validate=True));images.append(str(p))
                        m.command(['magick','montage',*images,'-tile','4x','-geometry','175x310+1+1',str(sheet)])
                        data=sheet.read_bytes()
                        if not data:raise ValueError('No frames')
                        with tempfile.NamedTemporaryFile(dir=m.SCRATCH,suffix='.jpg',delete=False) as f:
                            result['frames']=f.name;f.write(data)
                    except (OSError,RuntimeError,ValueError,TypeError,subprocess.SubprocessError):
                        if not result.get('speech_en'):raise  # nothing recovered; let route report it
                        discard(result);result.pop('frames',None)
                        result.update(coverage=False,frames_error='frame sheet unavailable')
                done=True
                return result
        finally:
            # A failed reset must not replace an interrupt or lose verified evidence.
            try:
                try:goto('about:blank')
                except (OSError,RuntimeError,ValueError):pass
            except BaseException:
                done=False;raise
            finally:
                if not done:discard(result)
    return browser(url)
