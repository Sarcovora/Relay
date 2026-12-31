"""Explicit single-message Discord pilot. No polling or background login."""
import argparse
import http.client
import json
import os
from pathlib import Path
import sys
import sqlite3
from contextlib import closing

from inbox import is_id, allowed, LINK
from outbound import send_text
from pilot import Pilot, private_dm
from relay_queue import Queue, require_dm_folder


class Session:
    def __init__(self, folder, owner, channel, api):
        if not is_id(owner) or not is_id(channel):
            raise ValueError('configuration')
        if (folder.is_symlink() or not folder.is_dir() or folder.stat().st_mode & 0o077
                or folder.stat().st_uid != os.getuid()):
            raise ValueError('private directory required')
        self.owner, self.destination, self.api = owner, channel, api
        self.base = '/channels/' + channel
        path = folder / 'delivery.sqlite3'
        if path.is_symlink():
            raise ValueError('delivery file')
        require_dm_folder(folder)  # Queue can create, chmod or migrate its file.
        self.queue = Queue(folder / 'queue.sqlite3')
        self.db = None
        try:
            self.queue.require_unbound()
            self.db = sqlite3.connect(path)
            with self.db:
                self.db.execute('BEGIN IMMEDIATE')
                self.db.execute('CREATE TABLE IF NOT EXISTS binding(id INTEGER PRIMARY KEY, owner TEXT, channel TEXT)')
                self.db.execute('INSERT OR IGNORE INTO binding VALUES(1,?,?)', (owner, channel))
                if self.db.execute('SELECT owner,channel FROM binding WHERE id=1').fetchone() != (owner, channel):
                    raise ValueError('wrong inbox')
                self.db.execute('CREATE TABLE IF NOT EXISTS sent(source TEXT, stage TEXT, remote TEXT UNIQUE, PRIMARY KEY(source,stage))')
        except BaseException:
            self.queue.close()
            if self.db is not None: self.db.close()
            raise

    def close(self):
        self.queue.close()
        self.db.close()

    def channel(self, channel_id):
        self.queue.require_unbound()
        if channel_id != self.destination:
            raise ValueError('destination')
        meta = self.api('GET', self.base)
        if not private_dm(meta, self.owner, channel_id):
            raise ValueError('private DM required')
        return meta

    def deliver(self, channel_id, payload):
        self._post(channel_id, payload, 'ack')

    def _post(self, channel_id, payload, stage):
        source = payload['message_reference']['message_id']
        self.channel(channel_id)
        self.queue.require_unbound()
        response = self.api('POST', self.base + '/messages',
                            dict(payload, nonce=stage + source, enforce_nonce=True))
        if response.get('channel_id') != channel_id or not is_id(response.get('id')):
            raise ValueError('delivery')
        self.db.execute('INSERT INTO sent VALUES(?,?,?)', (source, stage, response['id']))

    def accept(self, source):
        if not is_id(source):
            raise ValueError('message')
        self.channel(self.destination)
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            if self.db.execute('SELECT 1 FROM sent WHERE source=? AND stage=?', (source, 'ack')).fetchone():
                return 'replay'
            event = self.api('GET', self.base + '/messages/' + source)
            if event.get('id') != source:
                raise ValueError('message mismatch')
            if event.get('type') == 19:
                event = self._context(event)
                if event is None:
                    return 'ignored'
            result = Pilot(self, self.queue, self.owner, self.destination).handle(event)
            if result == 'unacknowledged':
                raise RuntimeError('delivery uncertain')
            return result

    def _context(self, event):
        ref = event.get('message_reference')
        note = event.get('content')
        if (not isinstance(ref, dict) or ref.get('channel_id') != self.destination
                or ref.get('guild_id') is not None or ref.get('type', 0) != 0
                or not is_id(ref.get('message_id')) or not isinstance(note, str)
                or not note.strip() or LINK.search(note) or type(event['type']) is not int
                or not allowed(dict(event, channel_type=1), self.owner)):
            return None
        row = self.db.execute('SELECT source FROM sent WHERE remote=?', (ref['message_id'],)).fetchone()
        job = self.queue.original_id(row[0]) if row else None
        if not job:
            return None
        url = self.queue.get(job)['url']
        # Never reinterpret a mutable share URL as a stable capture binding.
        if '/share/' in url:
            return None
        return dict(event, type=0, content=url + ' ' + note)

    def result(self, source):
        self.queue.require_unbound()
        if not is_id(source):
            raise ValueError('message')
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            stages = {row[0] for row in self.db.execute('SELECT stage FROM sent WHERE source=?', (source,))}
            job = self.queue.original_id(source)
            if not job or 'ack' not in stages:
                return 'ignored'
            item = self.queue.get(job)
            state = item['status']
            if state not in ('prepared', 'waiting'):
                return 'pending'
            stage = 'ready' if state == 'prepared' else 'wait'
            if stage in stages:
                return 'replay'
            if state == 'prepared':
                detail = 'Draft ready for private review.'
            elif '/share/' in item['url']:
                detail = 'Send the direct Reel link as a new message with your note.'
            else:
                detail = 'Reply to this message with the missing detail or your goal.'

            def deliver(payload):
                payload['message_reference'] = {'message_id': source}
                self._post(self.destination, payload, stage)

            send_text(f'#{job}: {detail}', deliver)
            return state


def request(method, path, payload=None, *, credential):
    headers = {'Authorization': 'Bot ' + credential, 'Content-Type': 'application/json',
               'User-Agent': 'DiscordBot (https://github.com/Sarcovora/Relay, 0.1)'}
    body = None if payload is None else json.dumps(payload).encode()
    with closing(http.client.HTTPSConnection('discord.com', timeout=10)) as client:
        client.request(method, '/api/v10' + path, body=body, headers=headers)
        response = client.getresponse()
        if response.status != 200:
            raise RuntimeError('Discord request failed')
        data = response.read(1048577)
        if len(data) > 1048576:
            raise RuntimeError('oversize response')
        return json.loads(data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('action', choices=['check', 'accept', 'result'])
    parser.add_argument('message', nargs='?')
    parser.add_argument('--live', action='store_true', required=True)
    args = parser.parse_args()
    if (args.action == 'check') != (args.message is None):
        parser.error('accept and result require one message ID')
    owner, channel = os.environ['RELAY_OWNER_ID'], os.environ['RELAY_DM_ID']
    credential = os.environ['RELAY_BOT_TOKEN']
    if not credential:
        raise ValueError('missing credentials')

    def api(method, path, payload=None):
        return request(method, path, payload, credential=credential)

    if args.action == 'check':
        if not is_id(owner) or not is_id(channel) or not private_dm(api('GET', '/channels/' + channel), owner, channel):
            raise ValueError('not private')
        print('Private DM verified')
        return
    with closing(Session(args.folder, owner, channel, api)) as session:
        print(session.accept(args.message) if args.action == 'accept' else session.result(args.message))


if __name__ == '__main__':
    try:
        main()
    except Exception:
        sys.exit('Pilot paused. Verify configuration, delivery and service availability before retrying.')
