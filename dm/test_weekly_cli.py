"""Exercise the operator command against only synthetic pilot files and Discord."""
from contextlib import closing, redirect_stderr, redirect_stdout
from hashlib import sha256
import io
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from unittest.mock import patch

import bridge
import discord_dm
import discord_server as server
import relay
import relay_queue
import worker
import weekly_server
from test_weekly_server import Base, BOT, OWNER, CHANNEL, GUILD, START, END, NOW


class WeeklyCommand(Base):
    def setUp(self):
        super().setUp()
        self.env = dict(RELAY_OWNER_ID=OWNER, RELAY_GUILD_ID=GUILD, RELAY_CHANNEL_ID='2002',
                        RELAY_BOT_ID=BOT, RELAY_WEEKLY_CHANNEL_ID=CHANNEL,
                        RELAY_DISCORD_TOKEN='synthetic')

    def add(self, updated, *, folder=None, code=None, note='synthetic note', tag='lighting'):
        folder = folder or self.folder
        with closing(relay.open_db(folder / 'relay.sqlite3')) as db:
            n = db.execute('SELECT count(*) FROM messages').fetchone()[0] + 1
            source = str(100 + n)
            url = f'https://www.instagram.com/reel/{code or "Synthetic_" + str(n)}/'
            event = dict(id=source, type=0, author={'id': OWNER}, channel_id='2002',
                         content=f'{url} {note}')

            def inbox(method, path, payload=None):
                if method == 'POST':
                    return dict(payload, id=str(800 + n), channel_id='2002',
                                author={'id': BOT, 'bot': True})
                return {'/users/@me': self.discord.me, '/channels/2002': dict(id='2002', type=0, guild_id=GUILD),
                        f'/guilds/{GUILD}': self.discord.guild,
                        f'/guilds/{GUILD}/members?limit=3': self.discord.members}[path]

            with closing(server.Session(folder, owner=OWNER, guild=GUILD, channel='2002',
                                        bot=BOT, api=inbox, clock=lambda: updated)) as session:
                self.assertEqual(session._take(event), 'queued')
                draft = dict(title='Draft', tags=[tag], outcome='Example', next_step='Try it')
                result = bridge.process_one(session.queue, db, analyzer=lambda _: draft, clock=lambda: updated)
                self.assertEqual(result['status'], 'prepared')
                with db:
                    db.execute('UPDATE captures SET updated=? WHERE id=?', (updated, result['capture']))
                return result['capture']

    def session(self, folder):
        return server.Session(folder, owner=OWNER, guild=GUILD, channel='2002', bot=BOT,
                              api=self.discord.api)

    def test_enrolled_queue_refuses_dm_before_delivery_setup(self):
        with self.assertRaises(ValueError), closing(discord_dm.Session(
                self.folder, OWNER, '6006', self.discord.api)):
            pass
        self.assertFalse((self.folder / 'delivery.sqlite3').exists())
        self.assertFalse(self.discord.calls)

    def test_open_dm_rechecks_after_enrollment(self):
        calls = []
        def api(method, path, payload=None):
            calls.append(method)
            if method == 'POST': return dict(id='900', channel_id='6006')
            if path.endswith('/6006'): return dict(id='6006', type=1, recipients=[dict(id=OWNER)])
            return dict(id='55', type=0, channel_id='6006', author=dict(id=OWNER),
                        content='https://www.instagram.com/reel/Test/')
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            with closing(discord_dm.Session(folder, OWNER, '6006', api)) as dm:
                with closing(self.session(folder)): pass
                with self.assertRaises(ValueError): dm.accept('55')
                with self.assertRaises(ValueError): dm.result('55')
                self.assertFalse(calls)
                self.assertIsNone(dm.queue.get(1))
                self.assertFalse(dm.db.execute('SELECT 1 FROM sent').fetchall())

    def submit(self, folder):
        return subprocess.run([sys.executable, '-B', worker.__file__, folder, '--submit'],
                              input=b'{"message_id":"55","url":"https://www.instagram.com/reel/Test/","note":""}',
                              capture_output=True, timeout=10)

    def test_manual_submit_refuses_before_queue_setup(self):
        for case in ('library only', 'substituted legacy queue'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                folder = Path(temp)
                with closing(self.session(folder)):
                    pass
                queue = folder / 'queue.sqlite3'
                queue.unlink()
                if case == 'library only':
                    (folder / 'server.sqlite3').unlink()
                    (folder / 'server.lock').unlink(missing_ok=True)
                else:
                    with closing(sqlite3.connect(queue)) as db, db:
                        db.execute(relay_queue._SCHEMA_V1)
                        db.execute('PRAGMA user_version = 1')
                    queue.chmod(0o640)

                def snapshot():
                    return {p.name: (oct(p.stat().st_mode & 0o777), sha256(p.read_bytes()).hexdigest())
                            for p in folder.iterdir()}

                before = snapshot()
                result = self.submit(folder)
                self.assertEqual(snapshot(), before, result.stdout)
                self.assertEqual((result.returncode, result.stdout, result.stderr),
                                 (1, b'', b'Inbox stopped: ValueError\n'))

    def test_manual_submit_unbound(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            with closing(relay.open_db(folder / 'relay.sqlite3')):
                pass
            result = self.submit(folder)
            self.assertEqual((result.returncode, result.stdout), (0, b'Queued #1\n'), result.stderr)
            with closing(server.Queue(folder / 'queue.sqlite3')) as queue:
                self.assertEqual(queue.original_id('55'), 1)

    def test_manual_submit_enrolled_while_reading_stdin(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            with patch('sys.argv', ['worker.py', temp, '--submit']), patch('sys.stdin') as stdin, \
                    redirect_stdout(io.StringIO()) as output:
                def read(limit):
                    with closing(self.session(folder)): pass
                    return b'{"message_id":"55","url":"https://www.instagram.com/reel/Test/","note":""}'
                stdin.buffer.read.side_effect = read
                with self.assertRaises(ValueError): worker.main()
                stdin.buffer.read.assert_called_once()
                self.assertEqual(output.getvalue(), '')
            with closing(server.Queue(folder / 'queue.sqlite3')) as queue:
                with self.assertRaises(ValueError):
                    queue.enqueue('56', 'https://www.instagram.com/reel/Test/', '', START)
                self.assertIsNone(queue.get(1))

    def test_fresh_setup_and_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            with closing(self.session(folder)):
                self.assertTrue((folder / 'relay.sqlite3').is_file())
            self.add(START, folder=folder)
            with closing(self.session(folder)) as restarted:
                self.assertEqual(restarted.queue.get(1)['status'], 'prepared')

    def test_swapped_queue_same_job_refused_before_claim(self):
        self.add(START)
        with tempfile.TemporaryDirectory() as temp:
            other = Path(temp)
            self.add(START, folder=other)
            with closing(self.session(other)) as session:
                session.queue.enqueue('999', 'https://www.instagram.com/reel/Test/', '', START)
            (other / 'queue.sqlite3').replace(self.folder / 'queue.sqlite3')
            with closing(server.Queue(self.folder / 'queue.sqlite3')) as queue:
                with self.assertRaises(ValueError):
                    bridge.process_one(queue, self.db)
                self.assertEqual(queue.get(2)['status'], 'queued')
            with self.assertRaises(ValueError), closing(self.session(self.folder)):
                pass
            self.assertEqual(self.invoke('--live'), (1, ''))
            self.assertFalse(self.discord.calls)

    def test_unlinked_older_capture_blocks_weekly(self):
        self.add(START)
        key = relay.capture(self.db, 'https://www.instagram.com/reel/Other/', note='other')['id']
        self.touch(key, START - 1)
        self.assertEqual(self.invoke('--live'), (1, ''))
        self.assertFalse(self.discord.calls)

    def test_queue_note_must_match_receipt(self):
        self.add(START)
        with closing(server.sqlite3.connect(self.folder / 'queue.sqlite3')) as db, db:
            db.execute("UPDATE jobs SET note='changed'")
        self.assertEqual(self.invoke('--live'), (1, ''))
        self.assertFalse(self.discord.calls)

    def test_unlinked_source_cannot_ride_a_real_capture(self):
        self.add(START)
        relay.capture(self.db, 'https://www.instagram.com/reel/Synthetic_1/', note='foreign context')
        self.touch(1, START)
        self.assertEqual(self.invoke('--live'), (1, ''))
        self.assertFalse(self.discord.calls)

    def test_missing_job_blocks_reuse_of_library_before_claim(self):
        self.add(START)
        with closing(server.sqlite3.connect(self.folder / 'queue.sqlite3')) as db, db:
            db.execute('DELETE FROM jobs')
        with closing(self.session(self.folder)) as session:
            queue = session.queue
            queue.enqueue('102', 'https://www.instagram.com/reel/Test/', '', START)
            with self.assertRaises(ValueError):
                bridge.process_one(queue, self.db)
            self.assertEqual(queue.get(2)['status'], 'queued')
        self.assertEqual(self.invoke('--live'), (1, ''))
        self.assertFalse(self.discord.calls)

    def test_swapped_valid_library_refused(self):
        self.check_swap(code='Unrelated')

    def test_nonempty_legacy_library_never_enrolled(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            with closing(relay.open_db(folder / 'relay.sqlite3')) as db:
                relay.capture(db, 'https://www.instagram.com/reel/Private/', message_id='101', arrival=1)
                with self.assertRaises(ValueError), closing(weekly_server.Weekly(
                        folder, OWNER, GUILD, CHANNEL, self.discord.api, bot=BOT)):
                    pass
                with self.assertRaises(ValueError), closing(self.session(folder)):
                    pass
                self.assertIsNone(server.relay_queue.identity(db))
                self.assertEqual(len(relay.items(db)), 1)

    def test_oversized_ack_remote_blocks_before_api(self):
        self.add(START)
        with closing(server.sqlite3.connect(self.folder / 'server.sqlite3')) as db, db:
            db.execute("UPDATE sent SET remote='99999999999999999999'")
        result = self.invoke('--live')
        self.assertFalse(self.discord.calls)
        self.assertEqual(result, (1, ''))

    def test_missing_ack_blocks_even_direct_weekly(self):
        self.add(START)
        with closing(server.sqlite3.connect(self.folder / 'server.sqlite3')) as db, db:
            db.execute('DELETE FROM sent')
        self.assertEqual(self.invoke('--live'), (1, ''))
        with self.assertRaises(ValueError):
            self.run_once()
        self.assertFalse(self.discord.calls)

    def test_swap_after_validation_never_changes_composed_snapshot(self):
        self.add(START)
        self.db.close()
        with tempfile.TemporaryDirectory() as temp:
            other = Path(temp)
            self.add(START, folder=other, tag='foreign')
            compose = weekly_server.compose
            def swap(*args):
                (other / 'relay.sqlite3').replace(self.folder / 'relay.sqlite3')
                return compose(*args)
            with patch.object(weekly_server, 'compose', swap):
                self.assertEqual(self.invoke('--live'), (0, 'sent\n'))
            self.assertEqual(self.discord.contents, ['Weekly digest\nPrepared: #1 lighting'])

    def test_swap_same_message_and_url_different_note_refused(self):
        self.check_swap(note='other context')

    def test_swap_identical_intake_different_analysis_refused(self):
        self.check_swap(tag='other-library')

    def check_swap(self, **changes):
        self.add(START)
        self.db.close()
        with tempfile.TemporaryDirectory() as temp:
            other = Path(temp)
            self.add(START, folder=other, **changes)
            (other / 'relay.sqlite3').replace(self.folder / 'relay.sqlite3')
            self.assertEqual(self.invoke('--live'), (1, ''))
            self.assertFalse(self.discord.calls)
            self.assertFalse((self.folder / 'weekly.sqlite3').exists())

    def invoke(self, *flags):
        out, err = io.StringIO(), io.StringIO()
        def transport(method, path, payload, *, credential):
            self.assertEqual(credential, 'synthetic')
            return self.discord.api(method, path, payload)
        with patch.dict(os.environ, self.env, clear=True), patch.object(server, 'request', transport), \
                patch.object(server.time, 'time', return_value=NOW), redirect_stdout(out), redirect_stderr(err):
            try: status = server.cli([str(self.folder), 'weekly', *flags])
            except SystemExit as exc: status = exc.code
        self.assertNotIn('synthetic', out.getvalue() + err.getvalue())
        return status, out.getvalue()

    def test_completed_week_empty_then_duplicate(self):
        self.add(END)
        self.assertEqual(self.invoke('--live'), (0, ''))
        self.assertFalse(self.discord.calls)
        self.add(START)
        self.assertEqual(self.invoke('--live'), (0, 'sent\n'))
        self.assertEqual(self.discord.contents, ['Weekly digest\nPrepared: #2 lighting'])
        self.discord.calls.clear()
        self.assertEqual(self.invoke('--live'), (0, ''))
        self.assertFalse(self.discord.calls)

    def test_no_implicit_authority_or_destination(self):
        self.add(START)
        for flags in ([], ['--li']):
            self.assertEqual(self.invoke(*flags)[0], 2)
        for channel in ('', '2002'):
            self.env['RELAY_WEEKLY_CHANNEL_ID'] = channel
            self.assertEqual(self.invoke('--live')[0], 1)
        self.assertFalse(self.discord.calls)
        self.assertFalse((self.folder / 'weekly.sqlite3').exists())

    def test_private_bound_pilot_only(self):
        self.add(START)
        self.env['RELAY_CHANNEL_ID'] = '999'
        self.assertEqual(self.invoke('--live')[0], 1)
        self.env['RELAY_CHANNEL_ID'] = '2002'
        for name in ('queue.sqlite3', 'server.sqlite3', 'relay.sqlite3'):
            path = self.folder / name
            path.chmod(0o644)
            self.assertEqual(self.invoke('--live')[0], 1)
            path.chmod(0o600)
            saved = path.rename(self.folder / 'saved')
            path.symlink_to(saved)
            self.assertEqual(self.invoke('--live')[0], 1)
            path.unlink()
            saved.rename(path)
        self.assertFalse((self.folder / 'weekly.sqlite3').exists())
        self.assertFalse(self.discord.calls)

    def test_partial_rechecks_membership_and_resumes(self):
        self.add(START)
        self.long_digest()
        def expand(n):
            if n == 1: self.discord.members.append({'user': {'id': '999'}})
        self.discord.after_post = expand
        self.assertEqual(self.invoke('--live')[0], 1)
        self.assertEqual(self.discord.attempts, 1)
        self.discord.members.pop()
        self.assertEqual(self.invoke('--live'), (0, 'sent\n'))
        self.assertEqual([msg['nonce'] for msg in self.discord.messages],
                         [f'weekly-2026-12-27-{i}' for i in (1, 2, 3)])

    def test_lost_confirmation_blocks_replay(self):
        self.add(START)
        self.long_digest()
        def lose(n):
            if n == 2: raise TimeoutError('synthetic')
        self.discord.after_post = lose
        self.assertEqual(self.invoke('--live')[0], 1)
        self.assertEqual(self.discord.attempts, 2)
        self.discord.calls.clear()
        self.assertEqual(self.invoke('--live')[0], 1)
        self.assertFalse(self.discord.calls)

    def test_system_member_refused(self):
        self.add(START)
        self.discord.members[0]['user']['system'] = True
        self.assertEqual(self.invoke('--live')[0], 1)
        self.assertEqual(self.discord.attempts, 0)

    def test_unrelated_queue_refused(self):
        self.add(START)
        (self.folder / 'queue.sqlite3').write_bytes(b'unrelated')
        self.assertEqual(self.invoke('--live')[0], 1)
        self.assertFalse(self.discord.calls)

    def test_unrelated_ledger_not_adopted(self):
        self.add(START)
        ledger = self.folder / 'weekly.sqlite3'
        original = (self.folder / 'queue.sqlite3').read_bytes()
        ledger.touch(mode=0o600)
        ledger.write_bytes(original)
        self.assertEqual(self.invoke('--live')[0], 1)
        self.assertEqual(ledger.read_bytes(), original)
        self.assertFalse(self.discord.calls)
