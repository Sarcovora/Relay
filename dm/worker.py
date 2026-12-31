"""Single consumer for an isolated Relay inbox (macOS/Linux)."""
import argparse
from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import time

import bridge
import pilot_store
import relay
import relay_queue
from relay_queue import Queue
from youtube_intake import is_youtube


def adapter(script, timeout):
    """Operator-selected trusted script. Content travels only on stdin."""
    if script is None:
        return None
    path = script.resolve(strict=True)
    if not path.is_file():
        raise ValueError('not a script')

    def invoke(request):
        result = subprocess.run([sys.executable, '-I', '-B', str(path)],
                                env={}, input=json.dumps(request).encode(), stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=timeout, check=True,
                                start_new_session=True)
        return json.loads(result.stdout)
    return invoke


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--public-captions', action='store_true',
                        help='Fetch public YouTube captions. Analyzer returns one allowed topic as JSON.')
    parser.add_argument('--analyzer', type=Path)
    parser.add_argument('--resolver', type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--submit', action='store_true', help='read one JSON share on stdin')
    mode.add_argument('--waiting', action='store_true')
    mode.add_argument('--retry', type=int, metavar='JOB')
    mode.add_argument('--drain', action='store_true', help='stop when no work is due')
    parser.add_argument('--timeout', type=int, default=30, help='seconds per adapter (1-90)')
    args = parser.parse_args()
    if not 1 <= args.timeout <= 90:
        parser.error('invalid timeout')
    root = args.folder
    if root.is_symlink() or not root.is_dir() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        parser.error('use an existing private directory (0700)')
    if args.submit:
        # Opening Queue can create, chmod or migrate it before intake checks run.
        relay_queue.require_dm_folder(root)
    server = root / 'server.sqlite3'
    if server.exists():
        with closing(sqlite3.connect(server.absolute().as_uri() + '?mode=ro', uri=True)) as db:
            if relay_queue.identity(db):
                for name in ('queue.sqlite3', 'relay.sqlite3'):
                    path = root / name
                    if path.is_symlink() or not path.is_file() or not path.stat().st_size:
                        raise ValueError('missing pilot store')
    if args.submit or args.waiting or args.retry is not None:
        with closing(Queue(root / 'queue.sqlite3')) as queue:
            with queue.reader() as conn:
                bound = relay_queue.identity(conn)
            if bound or server.exists() and (root / 'relay.sqlite3').exists():
                uri = (root / 'relay.sqlite3').absolute().as_uri() + '?mode=ro'
                with closing(sqlite3.connect(uri, uri=True)) as library:
                    pilot_store.worker_pair(queue, library)
            if bound and args.submit:
                raise ValueError('submit through the server inbox')
            if args.submit:
                raw = sys.stdin.buffer.read(16385)
                if len(raw) > 16384:
                    raise ValueError('share too long')
                share = json.loads(raw)
                if not isinstance(share, dict) or set(share) != {'message_id', 'url', 'note'}:
                    raise ValueError('invalid share')
                if not isinstance(share['note'], str) or len(share['note']) > 500:
                    raise ValueError('invalid note')
                if is_youtube(share['url']):
                    share['url'] = relay.with_timestamp(share['url'])
                job = queue.enqueue(**share, now=time.time())
                print(f'Queued #{job}')
            elif args.waiting:
                print(json.dumps(queue.list_waiting()))
            elif not queue.requeue(args.retry, time.time()):
                raise ValueError('not waiting')
        return
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    provider = None
    if args.public_captions:
        provider = bridge.caption_module().public_captions
    analyze = adapter(args.analyzer, args.timeout)
    resolve = adapter(args.resolver, args.timeout)
    # Lock the directory, not a SQLite descriptor: closing one can release database locks.
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(Queue(root / 'queue.sqlite3')) as queue, closing(relay.open_db(root / 'relay.sqlite3')) as db:
            while not stopping:
                result = bridge.process_one(queue, db, resolver=resolve, analyzer=analyze, caption_provider=provider)
                if result is None:
                    if args.drain:
                        break
                    time.sleep(.25)
    finally:
        os.close(fd)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        sys.exit('Inbox stopped: ' + type(error).__name__)
