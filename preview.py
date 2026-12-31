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

# Unavailable: signed-out playback does not offer this evidence. Recoverable: a later retry may.
NEXT={'unavailable':'Signed-out playback does not provide this evidence. Optional: add the caption or one sentence about the idea.',
      'recoverable':'Retry later. The link and any evidence already found are kept.'}
REFUSALS={'protected':'protected_media','duration':'over_limit','audio':'no_single_audio_track','login':'login_required'}  # Named by player.js.
LOGIN='''document.querySelector('input[type=password],form[action*="/accounts/login"]')'''
READY='document.querySelectorAll("video").length===1 && document.querySelector("video").readyState>=2 && !'+LOGIN
PROBE='(()=>({at:location.origin+location.pathname,http:performance.getEntriesByType("navigation")[0]?.responseStatus||0,videos:document.querySelectorAll("video").length,login:!!'+LOGIN+',loaded:document.readyState==="complete"}))()'

class Gap(RuntimeError):
    """Playback ended without evidence for a known reason."""
    def __init__(self,state,reason):
        super().__init__(reason);self.state=state;self.reason=reason

def missing(d):
    return [name for name,k in (('speech','speech_en'),('visual','frames')) if not d.get(k)]

def explain(d,state,reason):
    return dict(d,recovery=dict(state=state,reason=reason,missing=missing(d),next=NEXT[state]))

def same_post(at,u):
    return m.Metadata(u.split('/')[-2]).matches(at)

def blocked(page,u):
    """Say why no playable video was found. A login form is a refusal, never something to get past."""
    at=page['at']
    if not at.startswith(m.HOST+'/'):return Gap('recoverable','page_not_loaded')
    if page['http']==429 or page['http']>=500:return Gap('recoverable','temporarily_refused')
    if not same_post(at,u):return Gap('unavailable','redirected')
    if page['login']:return Gap('unavailable','login_required')
    if not page['videos']:return Gap('unavailable','no_public_video') if page['loaded'] else Gap('recoverable','page_not_loaded')
    if page['videos']>1:return Gap('unavailable','ambiguous_video')
    return Gap('recoverable','playback_not_ready')

def shortfall(out,r):
    """Why a playback that returned a result still left a channel empty."""
    if not out.get('speech_en') and r.get('audio_error'):return 'recoverable',r['audio_error']
    if not out.get('speech_en') and r.get('speech_error'):return 'recoverable','transcription_unavailable'
    if not out.get('frames'):return 'recoverable','frame_sheet_unavailable' if r.get('frames_error') else 'too_few_frames'
    if r.get('no_audio_track'):return 'unavailable','no_audio_track'
    if r.get('coverage'):return 'unavailable','no_english_speech_detected'
    return 'recoverable','incomplete_playback'

def route(d,fallback):
    u=d['url']
    if not re.fullmatch(r'https://www\.instagram\.com/(?:reel|p)/[A-Za-z0-9_-]{1,80}/',u):raise ValueError('Invalid permalink')
    if d.get('frames') and d.get('speech_en'):return d
    if d.get('frames') or d.get('speech_en') or d.get('ocr'):d=dict(d,status='partial')
    try:r=fallback(u)
    except Gap as gap:return explain(d,gap.state,gap.reason)
    except (OSError,RuntimeError,ValueError,TypeError,AttributeError,KeyError,subprocess.SubprocessError,wave.Error,EOFError):
        return explain(dict(d,warnings=[*d.get('warnings',[]),'Browser interrupted; original evidence retained']),'recoverable','browser_interrupted')
    if not r or r.get('url')!=u:return d
    kept=d.get('frames') or d.get('speech_en') or d.get('ocr')
    if not (kept or r.get('frames') or r.get('speech_en')):return explain(d,*shortfall(d,r))
    if kept and d.get('seconds') and r.get('seconds') and abs(d['seconds']-r['seconds'])>1:
        discard(r)
        return explain(dict(d,warnings=[*d.get('warnings',[]),'Browser duration conflicts; original evidence retained']),'recoverable','duration_conflict')
    out={**d,**r,'route':'browser'}
    for k in ('frames','speech_en','caption'):
        if d.get(k):out[k]=d[k]
    if missing(out):out=explain(out,*shortfall(out,r))
    if r.get('frames') and r['frames']!=out['frames']:discard({'frames':r['frames']})
    out['status']='media_available' if r.get('coverage') and r.get('frames') and r.get('speech_en') else 'partial'
    if r.get('frames') or r.get('speech_en'):
        out.pop('access_gap',None)
        if 'warnings' in out:out['warnings']=[w for w in out['warnings'] if not w.startswith('Video not recovered')]
    return out

def playback_samples(r,audio,result):
    """Only complete audio can establish coverage or be sent to ASR."""
    if r.get('noAudio') is True:
        if r['size']:raise Gap('recoverable','incomplete_playback')
        result['no_audio_track']=True
        return ()
    try:
        m.command(['ffmpeg','-v','error','-protocol_whitelist','pipe','-f','webm','-i','pipe:0','-t','181','-ar','16000','-ac','1',str(audio)],input=base64.b64decode(r['audio'],validate=True))
        with wave.open(str(audio)) as w:
            frames=w.getnframes()
            pcm=w.readframes(frames)
            if len(pcm)!=frames*w.getnchannels()*w.getsampwidth():
                raise wave.Error('truncated PCM')
            samples=array.array('h',pcm)
    except (OSError,RuntimeError,ValueError,subprocess.SubprocessError,wave.Error,EOFError):
        result['audio_error']='audio_decode_failed'
        return ()
    seconds=len(samples)/16000
    if not duration_ok(seconds,r['duration']):
        result['audio_error']='incomplete_playback'
        return ()
    result.update(seconds=round(seconds,2),coverage=True)
    return samples

def capture(url,js,cdp,goto,wait):
    def browser(u):
        goto(u);cdp('Page.bringToFront');wait();time.sleep(1)
        for _ in range(20):
            if js(READY):break
            time.sleep(.4)
        else:raise blocked(js(PROBE),u)
        if not same_post(js('location.origin+location.pathname'),u):raise Gap('unavailable','redirected')
        result=None;done=False
        try:
            js(Path(__file__).with_name('player.js').read_text())
            for _ in range(104):
                time.sleep(2)
                if js('!!window.relayDone'):break
            else:raise Gap('recoverable','playback_timeout')
            r=js('(()=>{const a=window.relayDone;return a.ok?{ok:true,duration:a.duration,noAudio:a.audio===null,size:a.audio===null?0:a.audio.length,count:a.images.length}:{ok:false,why:a.why}})()')
            if not r.get('ok') and r.get('why') in REFUSALS:raise Gap('unavailable',REFUSALS[r['why']])
            if not r.get('ok') or not same_post(js('location.origin+location.pathname'),u):raise Gap('recoverable','playback_interrupted')
            if r['size']>4700000 or r['count']>12:raise Gap('unavailable','over_limit')
            if not 0<r['duration']<=180:raise Gap('recoverable','incomplete_playback')
            r['audio']=''.join(js(f'window.relayDone.audio.slice({n},{n+131072})') for n in range(0,r['size'],131072))
            r['images']=[js(f'window.relayDone.images[{n}]') for n in range(r['count'])]
            with tempfile.TemporaryDirectory(dir=m.SCRATCH) as tmp:
                audio=Path(tmp)/'a.wav'; sheet=Path(tmp)/'sheet.jpg'
                result=dict(url=u,seconds=round(r['duration'],2),coverage=False)
                samples=playback_samples(r,audio,result)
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
