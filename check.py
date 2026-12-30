import preview as p, subprocess as sp, sys, os,json,time,shutil,signal,tempfile,threading
from contextlib import contextmanager
from pathlib import Path

LIMIT=25  # Seconds per browser reply or shutdown; local.mjs gives up on a call after 18.
MAX_REPLY=1_000_000
BUDGET=260
STOPS=set()  # Kills each live browser group, so cleanup after SIGTERM never waits on it.

def terminate(signum,frame):
    signal.signal(signum,lambda *_:None)  # A repeat must not interrupt cleanup.
    for stop in list(STOPS):stop()
    raise SystemExit(128+signum)

@contextmanager
def terminable():
    """Unwind on SIGTERM so temporary media is removed. A caller's own handler is left alone."""
    if threading.current_thread() is not threading.main_thread() or signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL:
        yield;return
    try:
        signal.signal(signal.SIGTERM,terminate)
        yield
    finally:signal.signal(signal.SIGTERM,signal.SIG_DFL)

def direct(url,ocr):
    """Direct evidence, or a record that still holds the link when a share cannot be resolved."""
    try:return p.m.inspect(url,ocr=True) if ocr else p.m.inspect(url)
    except (OSError,sp.SubprocessError):state='recoverable'
    except ValueError:
        p.m.resolve(url,lambda share:p.m.HOST+'/reel/x/')  # Re-raises when the input itself is unsupported.
        state='unavailable'
    url = url.split('#', 1)[0].split('?', 1)[0]
    return p.explain(dict(url=url,caption='',warnings=[],status='waiting',access_gap='link_unresolved'),state,'link_unresolved')

@terminable()
def check(url,*,read_text=False,ocr=False):
    """Extract evidence; play the public page signed out once if speech or visuals are missing."""
    import quality
    result=direct(url,ocr)
    try:
        if 'recovery' not in result:result=p.route(result,browser)
        if p.missing(result) and 'recovery' not in result:result=p.explain(result,'recoverable','no_result')
        if read_text and result.get('frames') and not result.get('ocr'):
            try:
                raw=sp.check_output(['tesseract',result['frames'],'stdout','--psm','11'],timeout=10,stderr=sp.DEVNULL)
                text=raw[:12000].decode('utf8','ignore').strip()
                if text:result['ocr']=[{'text':text,'source':'sampled_sheet'}]
            except (OSError,sp.SubprocessError):result['ocr_error']='unavailable'
        channels=result.copy()
        if isinstance(channels.get('frames'),str):channels['frames']=[channels['frames']]
        review=quality.assess(channels)
        review['needs_human_review']=bool(result.get('status')=='partial' or review['malformed_channels'] or review['number_conflicts'] or {'frames','speech_en'}.intersection(review['missing_channels']))
        if read_text:
            review['ocr_scope']='sampled_sheet' if result.get('ocr') else 'unavailable'
            review['needs_human_review']=True  # sheet recognition is not verified text
        result['review']=review
        return result
    except BaseException:
        p.discard(result);raise

@terminable()
def browser(url):
    p.m.SCRATCH.mkdir(parents=True,exist_ok=True)
    tmp=tempfile.mkdtemp(prefix='relay-',dir=p.m.SCRATCH)
    try:return session(url,tmp)
    finally:
        try:shutil.rmtree(tmp,ignore_errors=True)
        except BaseException:
            shutil.rmtree(tmp,ignore_errors=True);raise

def session(url,tmp):
    deadline=time.monotonic()+BUDGET
    # Own session: Ctrl-C reaches only Python, and a stuck node and Chrome can be killed together.
    with sp.Popen(['node',str(Path(__file__).with_name('local.mjs'))],env=dict(os.environ,TMPDIR=tmp),stdin=sp.PIPE,stdout=sp.PIPE,text=True,start_new_session=True) as child:
        def stop():
            try:os.killpg(child.pid,signal.SIGKILL)
            except OSError:pass
        def finish():
            try:child.stdin.close()
            except OSError:pass
            try:child.wait(max(0,min(LIMIT,deadline-time.monotonic())))
            except sp.TimeoutExpired:stop()
            except BaseException:
                stop();raise
        def call(method,**params):
            remaining=deadline-time.monotonic()
            if remaining<=0:raise RuntimeError('browser budget exceeded')
            timer=threading.Timer(min(remaining,LIMIT),stop);timer.daemon=True;timer.start()
            try:
                child.stdin.write(json.dumps([method,params])+'\n');child.stdin.flush();line=child.stdout.readline(MAX_REPLY+1)
            finally:timer.cancel()
            if not line:raise RuntimeError('browser unavailable')
            if not line.endswith('\n'):raise RuntimeError('reply over limit')
            return json.loads(line)
        def js(expression):return call('Runtime.evaluate',expression=expression,returnByValue=True)
        def wait():
            for _ in range(40):
                time.sleep(.3)
                if js('location.href!="about:blank" && document.readyState==="complete"'):break
        result=None
        STOPS.add(stop)
        try:
            try:result=p.capture(url,js,call,lambda u:call('Page.navigate',url=u),wait)
            finally:finish()
        except BaseException:
            p.discard(result);raise
        finally:STOPS.discard(stop)
        return result
if __name__=='__main__':
    with terminable():
        for u in sys.argv[1:]:
            if u=='--ocr':continue
            r=check(u,read_text='--ocr' in sys.argv[1:])
            try:print(json.dumps({k:r.get(k) for k in ['route','status','seconds','recovery','review']}|{'speech_words':len(r.get('speech_en','').split()),'frames':bool(r.get('frames'))}),flush=True)
            finally:p.discard(r)
