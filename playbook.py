"""Private practice cards. Read-only access to Relay, one Markdown file per capture."""
import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import relay

BOOK = relay.DEFAULT.parent/'Personal Playbook'
FIELDS = ('title','category','trigger','principle','example','practice')


def save(folder, source, card):
    if source['state'] not in ('prepared','done') or source['new_context'] or not source['content']:
        raise ValueError('Review source and draft before adding this card')
    if not isinstance(card,dict) or set(card)!=set(FIELDS):
        raise ValueError('Required fields: '+', '.join(FIELDS))
    for value in card.values():
        if not isinstance(value,str) or not 1<=len(value.strip())<=500 or not value.isprintable() or re.search(r'[\[\]<>`]|://',value):
            raise ValueError('Use concise single-line plain text without links or embeds')
    key=int(source['id'])
    link=relay.canonical(source['url'])
    body=f"## {card['title']}\n\n{card['category']} · [Relay #{key}]({link})\n"
    for field in FIELDS[2:]:
        body+=f'\n**{field.title()}**: {card[field]}\n'
    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    if folder.is_symlink(): raise ValueError('Refusing linked playbook')
    path=folder/f'{key:06d}.md'
    try:
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    except FileExistsError:
        if path.is_symlink() or path.read_text()!=body:
            raise ValueError('Existing card protected; review it manually')
    else:
        with os.fdopen(fd,'w') as f: f.write(body)
    return path


def show(folder,query=''):
    if folder.is_symlink(): raise ValueError('Refusing linked playbook')
    cards=[]
    for path in sorted(folder.glob('*.md')):
        if not path.stem.isdecimal() or path.is_symlink(): continue
        body=path.read_text()
        if query.casefold() in body.casefold(): cards.append(body)
    return '\n'.join(cards) or 'No matching cards.'


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    action=parser.add_mutually_exclusive_group()
    action.add_argument('--add',type=int,help='Reviewed capture ID; supply JSON card on stdin')
    action.add_argument('--search',default='')
    action.add_argument('--record',type=int,help='Card ID; JSON stdin: result (helped/mixed/missed), note')
    action.add_argument('--history',type=int,help='Read private practice entries for one card')
    args=parser.parse_args()
    try:
        if args.record is not None or args.history is not None:
            import practice
            if args.history is not None:
                print(json.dumps(practice.history(BOOK,args.history),indent=2))
            else:
                raw=sys.stdin.read(8193)
                if len(raw)>8192: raise ValueError('Input too long')
                row=json.loads(raw)
                if not isinstance(row,dict) or set(row)!={'result','note'}:
                    raise ValueError('Expected result and note only')
                added=practice.record(BOOK,args.record,row['result'],row['note'])
                print('Recorded' if added else 'Already recorded')
        elif args.add is None:
            print(show(BOOK,args.search))
        else:
            db=sqlite3.connect(relay.DEFAULT.as_uri()+'?mode=ro',uri=True)
            db.row_factory=sqlite3.Row
            try: source=relay.view(db,args.add)
            finally: db.close()
            print(save(BOOK,source,json.loads(sys.stdin.read(8192))))
    except (ValueError,sqlite3.Error,OSError) as error:
        parser.exit(1,str(error)+'\n')
