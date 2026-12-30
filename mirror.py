import os, hashlib, tempfile, sqlite3, re, sys
from pathlib import Path
from youtube_intake import is_youtube, parse_url
HOME=Path.home()
def stamp(text):
    return '<!-- Relay auto '+hashlib.sha256(text.encode()).hexdigest()+' -->\n'+text

def publish(root,pages):
    if root.resolve()!=root.absolute(): raise ValueError('unsafe root')
    conflicts=[]
    for path,body in pages.items():
        f=root/path
        if not f.is_relative_to(root) or '..' in f.parts or f.resolve()!=f or f.is_symlink(): raise ValueError('unsafe path')
        old=f.read_text() if f.exists() else None
        new=stamp(body.rstrip()+'\n')
        if old==new: continue
        if old is not None and old!=stamp(old.partition('\n')[2]):
            conflicts.append(path);continue
        f.parent.mkdir(mode=0o700,exist_ok=True)
        with tempfile.NamedTemporaryFile('w',dir=f.parent,delete=False) as t:
            t.write(new)
        if old is None:
            os.link(t.name,f);os.unlink(t.name)
        elif f.read_text()==old: os.replace(t.name,f)
        else: os.unlink(t.name);conflicts.append(path)
    if conflicts: raise ValueError('Preserved edits: '+str(conflicts))

def plain(s):
    return ' '.join(str(s or '').split()).translate(str.maketrans('[]<>|`!','［］＜＞｜｀！'))

def render(rows,cards,matches,digest):
    nav='[[00 Home|Relay]] · [[01 Inbox|Needs context]] · [[02 Library|Library]] · [[03 Playbook|Playbook]] · [[04 Connections|Connections]] · [[05 Weekly preview|Week]]'
    pages={}; library=[]; waiting=[]; book=[]; related=[]; topics={}
    refs={r['id']:f"[[Captures/Capture {r['id']}|{r['id']} · {plain(r['title'])}]]" for r in rows}
    def page(path,title,parts):
        pages[path+'.md']='# '+title+'\n\n'+nav+'\n\n'+'\n\n'.join(parts)+'\n\n---\n*Local mirror · Add your own writing in Notes, Ideas or Experiments.*'
    for r in rows:
        n=r['id']; state=plain(r['state']); title=plain(r['title']); url=r['url']
        original='Original Reel'
        if is_youtube(url):
            original='Original video'; url=parse_url(url)['url']
            if r.get('timestamp') is not None: url+=f"&t={int(r['timestamp'])}s"
        elif not re.fullmatch(r'https://(?:www\.)?instagram\.com/(?:reel|p)/[\w-]+/?',url): raise ValueError('invalid permalink')
        link=refs[n]; library.append('- '+link+' · '+state)
        if state=='waiting': waiting.append('- '+link+' — '+plain(r['note'] or r['content'] or 'Screenshot or a short description needed.'))
        for tag in r['tags']: topics.setdefault(plain(tag),[]).append(link)
        parts=[f'**{state}** · [{original}]({url})', ' · '.join(plain(x) for x in r['tags'])]
        if r.get('new_context'):parts.append('**New context awaiting review.**')
        for k,label in [('note','Your note'),('content','Source context'),('outcome','Takeaway'),('next_step','Next step')]:
            if r[k]:parts.append('## '+label+'\n'+plain(r[k]))
        if n in cards:
            lines=cards[n].splitlines(); name=plain(lines[0].lstrip('# '));card=f'[[Playbook/Lesson {n}|{name}]]'
            parts.append(card);book.append('- '+card+' · '+link)
            page('Playbook/Lesson '+str(n),name,['From '+link]+[plain(line) for line in lines[1:] if line.startswith('**')])
        page('Captures/Capture '+str(n),f'{n} · {title}',parts)
    for m in matches:
        related.append('## '+plain(m['title'])+'\n'+' + '.join(refs[k] for k in m['evidence'])+'\n\n'+plain(m['next_step']))
    page('01 Inbox','Needs context',['Add the missing context to the original capture in Relay.',*waiting] if waiting else ['Nothing waiting.'])
    page('02 Library','All captures',['\n'.join(library),'## By topic']+['### '+t+'\n'+' · '.join(ls) for t,ls in sorted(topics.items())])
    page('03 Playbook','Personal Playbook',book)
    page('04 Connections','Opportunities to explore',related or ['No current matches.'])
    page('05 Weekly preview','Last seven days',['Local preview only. No delivery.',plain(digest) or 'No recent items.'])
    page('00 Home','Relay',[f'**{len(rows)} captures** · {len(waiting)} waiting · {len(book)} lessons · {len(matches)} connections','## Pick up here','\n'.join(waiting) or 'Nothing waiting.','## Recent captures','\n'.join(library[:6]),'## Try a lesson','\n'.join(book),'## Your space','[[Notes/My notebook]] · [[Ideas/Ideas to explore]] · [[Experiments/Experiment log]]','Send links to Master. This vault is a reading copy, not a command queue.'])
    return pages

if __name__=='__main__':
    os.umask(0o077)
    root=HOME/'Relay'; store=HOME/'.hermes/relay'; book=store/'Personal Playbook'
    if not (root/'.relay-vault').is_file() or root.is_symlink() or book.is_symlink(): raise ValueError('check paths')
    import relay
    db=sqlite3.connect((store/'relay.sqlite3').as_uri()+'?mode=ro',uri=True)
    db.row_factory=sqlite3.Row;db.execute('BEGIN')
    rows=relay.items(db); matches=relay.digest_for(db,7,True);digest=relay.digest_for(db,7,book=book);db.close()
    cards={int(p.stem):p.read_text() for p in book.glob('*.md') if re.fullmatch('[0-9]{6}',p.stem) and not p.is_symlink()}
    pages=render(rows,cards,matches,digest);publish(root,pages);print(len(pages),'pages')
