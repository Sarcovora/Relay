"""Rank explainable connections between prepared Relay captures. Read-only and offline.

Output holds capture IDs, source IDs, tag slugs and fixed wording only: never
titles, URLs, notes, captions or outcomes.
"""
import argparse
from itertools import combinations
import json
from math import log2
from pathlib import Path
import sqlite3
import sys

import insights
import relay

# Tags too general to explain a connection, on top of the digest's own list.
GENERIC = insights.BROAD | {
    'content', 'general', 'idea', 'ideas', 'inspiration', 'instagram', 'notes', 'other', 'post',
    'productivity', 'reel', 'reels', 'tip', 'tips', 'tool', 'tutorial', 'tutorials', 'work'}
# A tag on more than half of the prepared captures is also generic, once this many carry it.
COMMON_MIN = 4


def open_readonly(path):
    """Open an existing Relay database without creating or changing any file."""
    path = Path(path).expanduser().absolute()
    relay.check_file(path)  # Refuses symlinks and other formats, but allows missing and empty files.
    if not path.exists() or not path.stat().st_size:
        raise ValueError(f'{path} is not an existing Relay database')
    with open(path, 'rb') as f: head = f.read(20)
    if 2 in head[18:20]:  # Header read/write versions: 2 means WAL.
        raise ValueError(f'{path} uses WAL mode; reading it could create files beside it')
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=8)
    try:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
    except BaseException:
        db.close(); raise
    return db


def evidence(db, key):
    """Who set the capture's current tags, and the sources recorded by then. Mirrors relay.view."""
    owner = [d for d in relay.rows(db, 'decisions', key) if d['tags'] is not None]
    if owner:
        origin, record = 'owner', owner[-1]
    else:
        drafts = relay.rows(db, 'analyses', key)
        authored = [d for d in drafts if d['producer'] != 'template']
        origin, record = 'agent' if authored else 'template', (authored or drafts)[-1]
    return {'capture': key, 'tags_from': origin,
            'source_ids': [s['id'] for s in relay.rows(db, 'sources', key) if s['rev'] <= record['rev']]}


def discover(db, limit=10):
    """Return the prepared-capture count and the strongest connections, best first."""
    if limit < 1: raise ValueError('Limit must be at least 1')
    db.execute('BEGIN')  # One snapshot for every query below.
    try:
        current = [i for i in relay.items(db) if i['state'] == 'prepared']
        prepared = sorted(i['id'] for i in current)
        tags = {i['id']: {t for t in i['tags'] if insights.SLUG.fullmatch(t)} - GENERIC for i in current}
        holders = {}
        for key in prepared:
            for tag in tags[key]: holders.setdefault(tag, []).append(key)
        total = len(prepared); shared = {}
        for tag, keys in sorted(holders.items()):
            if len(keys) >= COMMON_MIN and len(keys) * 2 > total: continue
            for pair in combinations(keys, 2): shared.setdefault(pair, []).append(tag)

        weight = {tag: log2(total / len(keys)) + 1 for tag, keys in holders.items()}
        ranked = sorted((-round(sum(weight[t] for t in found), 3), pair) for pair, found in shared.items())
        connections = []
        for score, pair in ranked[:limit]:
            strongest = sorted(shared[pair], key=lambda t: (-weight[t], t))
            connections.append({
                'captures': list(pair), 'score': -score,
                'reasons': [f'Both tagged {t} (on {len(holders[t])} of {total} prepared captures, '
                            f'weight {round(weight[t], 3)})' for t in strongest],
                'evidence': [evidence(db, key) for key in pair]})
        return {'prepared': total, 'connections': connections}
    finally: db.rollback()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db', default=relay.DEFAULT, help='existing Relay database (default: %(default)s)')
    p.add_argument('--limit', type=int, default=10, help='most connections to show (default: %(default)s)')
    a = p.parse_args(); db = open_readonly(a.db)
    try: print(json.dumps(discover(db, a.limit), indent=2))
    finally: db.close()


if __name__ == '__main__':
    try: main()
    except (ValueError, TypeError, sqlite3.Error, OSError) as exc: sys.exit(str(exc))
