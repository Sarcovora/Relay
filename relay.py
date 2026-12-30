"""Private, offline Relay intake. No URL fetching or command execution."""
import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import struct
import sys
import time
from urllib.parse import urlsplit

import youtube_intake

DEFAULT = Path.home() / '.hermes/relay/relay.sqlite3'
APP_ID = 0x524C4159  # 'RLAY', stored in the SQLite header
VERSION = 1
# captures.rev counts writes to a capture; it orders rows across the append-only tables.
SCHEMA = ['''CREATE TABLE captures(id INTEGER PRIMARY KEY, shortcode TEXT NOT NULL UNIQUE,
        url TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL, rev INTEGER NOT NULL)''',
    '''CREATE TABLE sources(id INTEGER PRIMARY KEY, capture INTEGER NOT NULL REFERENCES captures(id),
        rev INTEGER NOT NULL, at REAL NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('note','text')),
        body TEXT NOT NULL, UNIQUE(capture,kind,body))''',
    '''CREATE TABLE analyses(id INTEGER PRIMARY KEY, capture INTEGER NOT NULL REFERENCES captures(id),
        rev INTEGER NOT NULL, at REAL NOT NULL, producer TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('waiting','prepared')), title TEXT NOT NULL, tags TEXT NOT NULL,
        outcome TEXT NOT NULL, next_step TEXT NOT NULL, sources TEXT NOT NULL)''',
    # NULL in a decision means the owner did not state that field.
    '''CREATE TABLE decisions(id INTEGER PRIMARY KEY, capture INTEGER NOT NULL REFERENCES captures(id),
        rev INTEGER NOT NULL, at REAL NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('waiting','prepared','done','dismissed')),
        title TEXT, tags TEXT, outcome TEXT NOT NULL, next_step TEXT, evidence TEXT)''',
    *(f'''CREATE TRIGGER {table}_no_{verb} BEFORE {verb} ON {table}
        BEGIN SELECT RAISE(ABORT,'{table} is append-only'); END'''
      for table in ('sources','analyses','decisions') for verb in ('update','delete'))]
STATES = ('waiting', 'prepared', 'done', 'dismissed')
TOPICS = {
    'cue': r'cue', 'local-llm': r'local llms?|local inference|ollama|llama\.cpp|mlx',
    'benchmarking': r'benchmarks?|benchmarking|tokens per second|time to first token|latency',
    'career': r'careers?|resum[eé]|interviews?|recruiters?|job search|hiring',
    'portfolio': r'portfolio|case stud(?:y|ies)', 'photography': r'photography|photos?|portraiture',
    'cinematography': r'cinematography|filmmaking|color grading', 'lighting': r'lighting|key light|softbox',
    'ai-dev': r'ai dev|agents?|tool calling|claude code|rag|llms?',
}
# These are proposals, not claims about what a creator said or what the user has done.
PLANS = [
 ('benchmarking', 'Inference benchmark', 'Test: fix model, quantization, prompt and power mode. Warm up once, then run five trials per configuration. Log first-token delay, tokens/s and peak memory.', 'Compare medians with the baseline before changing defaults.'),
 ('local-llm','Local model evaluation','Compare candidates on the same offline task. Record model license, memory use, answer quality and latency.', 'Choose one representative prompt and define a pass condition.'),
 ('portfolio','Portfolio case study','Draft outline: problem → constraint → rejected option → measured result → what changed. Leave unknown metrics blank.', 'Pick one project and attach a reproducible before/after measurement.'),
 ('career','Career practice','Draft: “I faced [constraint], chose [approach] over [alternative] because [trade-off], and verified [result] with [evidence].”', 'Fill the brackets using one real decision and rehearse it in 60 seconds.'),
 ('lighting','Lighting study','Shot list: lock exposure, framing and white balance. Record a baseline, side key, then side key with negative fill.', 'Compare shadow detail and facial contrast side by side.'),
 ('cinematography','Cinematography study','Storyboard three shots: establish, isolate the action, then reveal a detail. Keep movement motivated.', 'Try one sequence twice, changing only camera movement.'),
 ('photography','Photography study','Contact sheet: shoot one subject from three distances at a fixed focal length.', 'Compare framing and background separation.'),
 ('ai-dev','Developer tool evaluation','Compare the same task with and without the tool. Track setup cost, errors and time saved.', 'Define a small repeatable task and a success criterion.'),
]


def check_file(path):
    """Refuse anything but a new file or this exact format, before SQLite can touch it."""
    try: fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError: return
    with os.fdopen(fd, 'rb') as f: head = f.read(100)
    if not head:
        ok = not os.path.lexists(f'{path}-wal')
    else:  # SQLite header: user_version at byte 60, application_id at byte 68.
        ok = (len(head) == 100 and head.startswith(b'SQLite format 3\0')
              and struct.unpack('>i', head[60:64])[0] == VERSION
              and struct.unpack('>i', head[68:72])[0] == APP_ID)
    if not ok:
        raise ValueError(f'{path} is not a Relay v{VERSION} database; it was not modified. Use another --db path.')


def open_db(path):
    path = Path(path).expanduser()
    if str(path) == ":memory:":
        db = sqlite3.connect(":memory:")
    else:
        check_file(path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        db = sqlite3.connect(path, timeout=8)
    try:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        if not db.execute('PRAGMA user_version').fetchone()[0]:
            with db:
                db.execute('BEGIN IMMEDIATE')
                # Another process may have created the schema while we waited.
                if not db.execute('PRAGMA user_version').fetchone()[0]:
                    for statement in SCHEMA: db.execute(statement)
                    db.execute(f'PRAGMA application_id={APP_ID}')
                    db.execute(f'PRAGMA user_version={VERSION}')
    except BaseException:
        db.close(); raise
    return db


def identify(url):
    """(canonical URL, deduplication key, timestamp or None). The key is stored as the shortcode."""
    if youtube_intake.is_youtube(url):
        link=youtube_intake.parse_url(url)
        return link['url'],link['key'],link['timestamp']  # Its ':' cannot occur in an Instagram shortcode.
    url=instagram(url)
    return url,url.split('/')[-2],None


def canonical(url):
    return identify(url)[0]


def with_timestamp(url):
    """The canonical URL, still carrying the timestamp of a YouTube link. capture accepts it."""
    return youtube_intake.parse_url(url)['timestamp_url'] if youtube_intake.is_youtube(url) else instagram(url)


def instagram(url):
    if not isinstance(url,str) or len(url)>4096 or any(ord(c)<33 for c in url):
        raise ValueError('Expected a single Instagram permalink or YouTube link')
    u = urlsplit(url)
    m = re.fullmatch(r'/(?:reels?|p)/([A-Za-z0-9_-]{1,80})/?', u.path)
    if u.scheme!='https' or u.netloc.lower() not in ('instagram.com','www.instagram.com','m.instagram.com') or not m:
        raise ValueError('Use a direct HTTPS Instagram reel or post permalink, or a YouTube video link')
    return 'https://www.instagram.com/' + ('p/' if u.path.startswith('/p/') else 'reel/') + m[1] + '/'


def clean(value, limit):
    if not isinstance(value,str) or len(value)>limit: raise ValueError('Invalid or oversized field')
    return ' '.join(''.join(c for c in value if c.isprintable() or c.isspace()).split())


def rows(db,table,key):
    """Rows of one append-only table for a capture, oldest first."""
    found=[dict(r) for r in db.execute(f'SELECT * FROM {table} WHERE capture=? ORDER BY id',(key,))]
    for row in found:
        for field in ('tags','sources'):
            if row.get(field) is not None: row[field]=json.loads(row[field])
    return found


def view(db,key):
    """The current item: owner decisions over the best draft. Nothing here is stored."""
    item=db.execute('SELECT id,url,created,updated FROM captures WHERE id=?',(key,)).fetchone()
    if not item: raise ValueError('Unknown item')
    item=dict(item); sources,drafts,decisions=(rows(db,t,key) for t in ('sources','analyses','decisions'))
    for field,kind in (('note','note'),('content','text')):
        item[field]=next((s['body'] for s in reversed(sources) if s['kind']==kind),'')
    if youtube_intake.is_youtube(item['url']):
        item.update(youtube_intake.recall([s['body'] for s in sources if s['kind']=='note']))
    # Keyword templates never displace an agent's draft.
    authored=[d for d in drafts if d['producer'] not in ('template', 'caption-template')]
    prepared=[d for d in drafts if d['state']=='prepared']
    draft=(authored or prepared or drafts)[-1]
    for field in ('title','tags','outcome','next_step'):
        item[field]=next((d[field] for d in reversed(decisions) if d[field] is not None),draft[field])
    last=decisions[-1] if decisions else None
    state=last['state'] if last else 'waiting'
    if state=='waiting' and draft['state']=='prepared' and (not last or draft['rev']>last['rev']):
        state='prepared'
    item['state']=state
    item['evidence']=next((d['evidence'] for d in reversed(decisions) if d['evidence']),None) if state=='done' else None
    reviewed=last or (authored[-1] if authored else None)
    item['new_context']=bool(reviewed and any(s['rev']>reviewed['rev'] for s in sources))
    return item


def items(db):
    return [view(db,r[0]) for r in db.execute('SELECT id FROM captures ORDER BY updated DESC,id DESC').fetchall()]


def events(db,key):
    """Everything recorded for a capture, in order, with its author implied by type and producer."""
    log=[{'type':name,**row} for name,table in (('source','sources'),('analysis','analyses'),('decision','decisions'))
         for row in rows(db,table,key)]
    return sorted(log,key=lambda e:e['rev'])  # Stable: sources precede the draft made from them.


def template(sources):
    """Placeholder analyzer: choose a canned plan by keyword from everything supplied so far."""
    def topics(text): return [t for t,pattern in TOPICS.items() if re.search(r'\b(?:'+pattern+r')\b',text,re.I)]
    tags=topics('\n'.join(s['body'] for s in sources))
    direct=topics('\n'.join(s['body'] for s in sources if s['kind']=='note'))
    for topic,title,plan,step in sorted(PLANS,key=lambda p:p[0] not in direct):
        if topic=='benchmarking' and not {'local-llm','ai-dev'}.intersection(tags): continue
        if topic in tags: return 'prepared',title,tags,plan,step
    return 'waiting','Needs context',tags,'No reliable topic identified.','Share a caption, screenshot or one sentence about the idea.'


def bump(db,key,now,touch):
    """Start the next revision. Only touched captures count as fresh in the digest."""
    db.execute('UPDATE captures SET rev=rev+1,updated=CASE WHEN ? THEN ? ELSE updated END WHERE id=?',(touch,now,key))
    return db.execute('SELECT rev FROM captures WHERE id=?',(key,)).fetchone()[0]


def add_analysis(db,key,rev,now,producer,state,title,tags,outcome,next_step):
    db.execute('''INSERT INTO analyses(capture,rev,at,producer,state,title,tags,outcome,next_step,sources)
      VALUES(?,?,?,?,?,?,?,?,?,?)''',(key,rev,now,producer,state,title,json.dumps(tags),outcome,next_step,
      json.dumps([s['id'] for s in rows(db,'sources',key)])))


def capture(db,url,note='',text=''):
    url,code,timestamp=identify(url); note=clean(note,500); text=clean(text,24000)
    if youtube_intake.is_youtube(url):
        note=youtube_intake.mark(note,timestamp)
    with db:
        db.execute('BEGIN IMMEDIATE')
        now=time.time(); old=db.execute('SELECT id FROM captures WHERE shortcode=?',(code,)).fetchone()
        if old:
            key=old[0]; known={(s['kind'],s['body']) for s in rows(db,'sources',key)}
        else:
            key=db.execute('INSERT INTO captures(shortcode,url,created,updated,rev) VALUES(?,?,?,?,0)',(code,url,now,now)).lastrowid
            known=set()
        new=[s for s in (('note',note),('text',text)) if s[1] and s not in known]
        if new or not old:
            closed=bool(old) and view(db,key)['state'] in ('done','dismissed')
            rev=bump(db,key,now,not closed)
            for kind,body in new:
                db.execute('INSERT INTO sources(capture,rev,at,kind,body) VALUES(?,?,?,?,?)',(key,rev,now,kind,body))
            add_analysis(db,key,rev,now,'template',*template(rows(db,'sources',key)))
        return view(db,key)


def valid_tags(tags):
    if not isinstance(tags,list) or len(tags)>15 or not all(isinstance(t,str) and re.fullmatch('[a-z0-9-]{1,40}',t) for t in tags):
        raise ValueError('Use short lowercase tags')
    return sorted(set(tags))


def analyze(db,key,title,tags,outcome,next_step,producer='agent'):
    """Record a complete agent draft. It is shown only where the owner has not decided."""
    title,outcome,next_step=clean(title,100),clean(outcome,2000),clean(next_step,500); tags=valid_tags(tags)
    if not title or not outcome: raise ValueError('Provide title and outcome')
    if not isinstance(producer,str) or not re.fullmatch('[a-z0-9-]{1,40}',producer) or producer=='template':
        raise ValueError('Use a short lowercase producer name other than template')
    with db:
        db.execute('BEGIN IMMEDIATE')
        now=time.time(); closed=view(db,key)['state'] in ('done','dismissed')
        rev=bump(db,key,now,not closed)
        add_analysis(db,key,rev,now,producer,'prepared',title,tags,outcome,next_step)
        return view(db,key)


def resolve(db,key,state,outcome,tags=None,title=None,next_step=None,evidence=None):
    """Record an owner decision. Omitted fields keep their current value."""
    outcome=clean(outcome,2000)
    if state not in STATES or not outcome: raise ValueError('Provide state and outcome')
    if tags is not None: tags=json.dumps(valid_tags(tags))
    title=clean(title,100) if title else None
    if next_step is not None: next_step=clean(next_step,500)
    if evidence is not None:
        evidence=clean(evidence,2000)
        if state!='done' or not evidence: raise ValueError('Provide evidence only, and never empty, for done')
    with db:
        db.execute('BEGIN IMMEDIATE')
        current=view(db,key)  # Also rejects an unknown ID.
        if state=='done' and not evidence and current['state']!='done':
            raise ValueError('Done needs evidence: a link, file, measurement or one sentence')
        now=time.time(); rev=bump(db,key,now,True)
        db.execute('''INSERT INTO decisions(capture,rev,at,state,title,tags,outcome,next_step,evidence)
          VALUES(?,?,?,?,?,?,?,?,?)''',(key,rev,now,state,title,tags,outcome,next_step,evidence))
        return view(db,key)


def digest_for(db,days,opportunities=False,book=None):
    import insights
    current=items(db); cutoff=time.time()-days*86400
    fresh={i['id'] for i in current if i['updated']>=cutoff}
    if opportunities: return insights.match(current,fresh)
    summary=insights.digest(current,fresh)
    if summary and book is not None and not book.is_symlink():
        from revisit import suggest
        # Only use card presence. Never read private Markdown or practice logs.
        cards={int(p.stem) for p in book.glob('*.md') if re.fullmatch('[0-9]{6}',p.stem)
               and not p.is_symlink() and p.is_file()}
        hint=suggest(current,fresh,cards)
        if hint and len(summary.split())+len(hint.split())<=160:
            summary+='\n'+hint
    return summary


def video_evidence(db, key, *, provider):
    from youtube_evidence import gather

    item = view(db, key)
    video = youtube_intake.parse_url(item['url'])
    return gather(video['id'], item['timestamp'], context=item['note'], provider=provider)


def caption_draft(db, key, provider):
    result = video_evidence(db, key, provider=provider)
    if not result['evidence']:
        return {'status': 'missing', 'reason': result['reason'], 'capture': view(db,key)}
    sources = rows(db,'sources',key)
    chapters = result['evidence']['chapters']
    state,title,tags,outcome,step = template(sources + [
        {'kind':'caption','body':chapter['text']} for chapter in chapters])
    if state == 'waiting':
        return {'status':'needs-context','capture':view(db,key)}
    return analyze(db,key,title,tags,outcome,step,producer='caption-template')


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--db',default=DEFAULT)
    sub=p.add_subparsers(dest='command',required=True)
    sub.add_parser('add',help='optional stdin JSON: note, text').add_argument('url')
    sub.add_parser('list');sub.add_parser('history').add_argument('id',type=int)
    sub.add_parser('analyze',help='agent draft; stdin JSON: title, tags, outcome, next_step, optional producer').add_argument('id',type=int)
    captions = sub.add_parser('caption-analysis')
    captions.add_argument('id',type=int)
    captions.add_argument('--public-captions',action='store_true',required=True)
    sub.add_parser('resolve',help='owner decision; stdin JSON: state, outcome, evidence if done, optional tags/title/next_step').add_argument('id',type=int)
    for name in ('digest','match'):sub.add_parser(name).add_argument('--days',type=int,default=7)
    a=p.parse_args(); db=open_db(a.db)
    try:
        if a.command in ('add','analyze','resolve'):
            raw='' if sys.stdin.isatty() else sys.stdin.read(100001)
            if len(raw)>100000:raise ValueError('Input too long')
            payload=json.loads(raw or '{}')
            if not isinstance(payload,dict):raise ValueError('Expected JSON object')
            if a.command=='add': result=capture(db,a.url,**payload)
            else: result=(analyze if a.command=='analyze' else resolve)(db,a.id,**payload)
        elif a.command=='caption-analysis':
            from youtube_evidence import public_captions
            result = caption_draft(db,a.id,public_captions)
        elif a.command=='list': result=items(db)
        elif a.command=='history': result=events(db,a.id)
        else:
            book=DEFAULT.parent/'Personal Playbook' if Path(a.db).expanduser()==DEFAULT else None
            result=digest_for(db,a.days,a.command=='match',book)
        if a.command=='digest':
            if result:print(result)
        else:print(json.dumps(result,indent=2,ensure_ascii=True))
    finally:db.close()

if __name__=='__main__':
    try:main()
    except (ValueError,TypeError,sqlite3.Error,OSError) as exc:sys.exit(str(exc))
