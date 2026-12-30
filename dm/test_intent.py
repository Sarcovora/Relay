"""Offline tests. Every database is synthetic and lives in a temporary directory."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

import bridge
import relay
from relay_queue import Queue

URL = 'https://www.instagram.com/reel/abc/'
OTHER = 'https://www.instagram.com/reel/other/'
DRAFT = {'title': 'Draft', 'tags': ['cue'], 'outcome': 'Try it.', 'next_step': 'Start.'}

# Frozen copy of the v1 format. Do not derive it from relay.SCHEMA.
V1_SCHEMA = ['''CREATE TABLE captures(id INTEGER PRIMARY KEY, shortcode TEXT NOT NULL UNIQUE,
        url TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL, rev INTEGER NOT NULL)''',
    '''CREATE TABLE sources(id INTEGER PRIMARY KEY, capture INTEGER NOT NULL REFERENCES captures(id),
        rev INTEGER NOT NULL, at REAL NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('note','text')),
        body TEXT NOT NULL, UNIQUE(capture,kind,body))''',
    '''CREATE TABLE analyses(id INTEGER PRIMARY KEY, capture INTEGER NOT NULL REFERENCES captures(id),
        rev INTEGER NOT NULL, at REAL NOT NULL, producer TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('waiting','prepared')), title TEXT NOT NULL, tags TEXT NOT NULL,
        outcome TEXT NOT NULL, next_step TEXT NOT NULL, sources TEXT NOT NULL)''',
    '''CREATE TABLE decisions(id INTEGER PRIMARY KEY, capture INTEGER NOT NULL REFERENCES captures(id),
        rev INTEGER NOT NULL, at REAL NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('waiting','prepared','done','dismissed')),
        title TEXT, tags TEXT, outcome TEXT NOT NULL, next_step TEXT, evidence TEXT)''',
    *(f'''CREATE TRIGGER {table}_no_{verb} BEFORE {verb} ON {table}
        BEGIN SELECT RAISE(ABORT,'{table} is append-only'); END'''
      for table in ('sources', 'analyses', 'decisions') for verb in ('update', 'delete'))]
TABLES = ('captures', 'sources', 'analyses', 'decisions')


def make_v1(path):
    """A disposable v1 database with gaps in its IDs, a decision and a multi-step history."""
    db = sqlite3.connect(path)
    with db:
        for statement in V1_SCHEMA: db.execute(statement)
        db.execute('INSERT INTO captures VALUES(7,?,?,100,130,4)', ('abc', URL))
        db.execute('INSERT INTO captures VALUES(9,?,?,105,105,1)', ('other', OTHER))
        db.executemany('INSERT INTO sources VALUES(?,?,?,?,?,?)', [
            (3, 7, 1, 100, 'note', 'A'), (8, 7, 2, 110, 'note', 'B'),
            (11, 7, 2, 110, 'text', 'caption'), (20, 9, 1, 105, 'note', 'A')])
        db.executemany('INSERT INTO analyses VALUES(?,?,?,?,?,?,?,?,?,?,?)', [
            (2, 7, 1, 100, 'template', 'waiting', 'Needs context', '[]', 'None.', 'Share.', '[3]'),
            (5, 7, 3, 120, 'bridge', 'prepared', 'Draft', '["cue"]', 'Try.', 'Start.', '[3, 8, 11]'),
            (6, 9, 1, 105, 'template', 'waiting', 'Needs context', '[]', 'None.', 'Share.', '[20]')])
        db.execute("INSERT INTO decisions VALUES(4,7,4,130,'done','Mine',NULL,'Did it',NULL,'link')")
        db.execute(f'PRAGMA application_id={relay.APP_ID}')
        db.execute('PRAGMA user_version=1')
    db.close()


def dump(path):
    """Header version plus the logical content of every object in the file."""
    db = sqlite3.connect(path)
    try: return db.execute('PRAGMA user_version').fetchone()[0], list(db.iterdump())
    finally: db.close()


def contents(path):
    db = sqlite3.connect(path)
    try: return {t: db.execute(f'SELECT * FROM {t} ORDER BY id').fetchall() for t in TABLES}
    finally: db.close()


class BeforeTransaction:
    """A connection that runs a hook once, immediately before the next BEGIN IMMEDIATE."""
    def __init__(self, db): self.db, self.hook = db, None
    def execute(self, sql, *args):
        if sql == 'BEGIN IMMEDIATE' and self.hook:
            hook, self.hook = self.hook, None
            hook()
        return self.db.execute(sql, *args)
    def __enter__(self): return self.db.__enter__()
    def __exit__(self, *exc): return self.db.__exit__(*exc)


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.path = self.dir / 'relay.sqlite3'

    def open(self, path=None):
        db = relay.open_db(path or self.path)
        self.addCleanup(db.close)
        return db

    def notes(self, db, key):
        return [s['body'] for s in relay.rows(db, 'sources', key) if s['kind'] == 'note']


class ExpectedSources(Case):
    def setUp(self):
        super().setUp()
        self.db = self.open()
        self.key = relay.capture(self.db, URL, note='A')['id']
        self.ids = [s['id'] for s in relay.rows(self.db, 'sources', self.key)]

    def test_match_records_draft_with_those_sources(self):
        relay.analyze(self.db, self.key, **DRAFT, expected_sources=self.ids)
        self.assertEqual(relay.rows(self.db, 'analyses', self.key)[-1]['sources'], self.ids)

    def test_omitted_keeps_old_behavior(self):
        relay.capture(self.db, URL, note='B')
        self.assertEqual(relay.analyze(self.db, self.key, **DRAFT)['state'], 'prepared')

    def test_empty_expectation_is_still_checked(self):
        with self.assertRaises(relay.SourcesChanged):
            relay.analyze(self.db, self.key, **DRAFT, expected_sources=[])

    def test_malformed_expectation_is_rejected(self):
        for bad in ('1', 1, {'1': 1}, ['1'], [None], [True]):
            with self.subTest(bad), self.assertRaises(ValueError) as caught:
                relay.analyze(self.db, self.key, **DRAFT, expected_sources=bad)
            self.assertNotIsInstance(caught.exception, relay.SourcesChanged)

    def test_note_just_before_transaction_changes_nothing(self):
        other, racing, after = self.open(), BeforeTransaction(self.db), []
        def arrive():
            relay.capture(other, URL, note='B')
            after.append(list(other.iterdump()))
        racing.hook = arrive
        with self.assertRaises(relay.SourcesChanged):
            relay.analyze(racing, self.key, **DRAFT, expected_sources=self.ids)
        self.assertFalse(self.db.in_transaction)
        # No bump, no draft: exactly what the arriving note left behind.
        self.assertEqual(list(self.db.iterdump()), after[0])


class Bridge(Case):
    def setUp(self):
        super().setUp()
        self.db = self.open()
        self.queue = Queue(self.dir / 'queue.sqlite3')
        self.addCleanup(self.queue.close)
        self.now = 1000.0

    def send(self, message_id, note, url=URL):
        return self.queue.enqueue(message_id, url, note, self.now)

    def run_one(self, db=None, analyzer=lambda request: dict(DRAFT)):
        return bridge.process_one(self.queue, db or self.db, analyzer=analyzer, clock=lambda: self.now)

    def test_note_just_before_transaction_retries_then_covers_it(self):
        other, racing, seen = self.open(), BeforeTransaction(self.db), []
        def analyzer(request):
            seen.append([s['body'] for s in request['sources']])
            if len(seen) == 1:
                racing.hook = lambda: relay.capture(other, URL, note='B')
            return dict(DRAFT)
        self.send('1', 'A')
        result = self.run_one(racing, analyzer)
        self.assertIsNone(racing.hook, 'the race never happened')
        self.assertEqual((result['status'], result['reason']), ('retry', 'sources-changed'))
        key = result['capture']
        self.assertNotIn('bridge', [a['producer'] for a in relay.rows(self.db, 'analyses', key)])

        self.now += 11
        self.assertEqual(self.run_one(racing, analyzer)['status'], 'prepared')
        self.assertEqual(seen, [['A'], ['A', 'B']])
        self.assertEqual(relay.rows(self.db, 'analyses', key)[-1]['sources'],
                         [s['id'] for s in relay.rows(self.db, 'sources', key)])
        self.assertEqual(relay.view(self.db, key)['note'], 'B')

    def test_a_b_a_through_queue(self):
        for message_id, note in (('1', 'A'), ('2', 'B'), ('3', 'A')):
            self.send(message_id, note)
            result = self.run_one()
            self.assertEqual(result['status'], 'prepared')
        self.assertEqual(self.notes(self.db, result['capture']), ['A', 'B', 'A'])
        self.assertEqual(relay.view(self.db, result['capture'])['note'], 'A')

    def test_retried_job_does_not_restore_its_old_note(self):
        def broken(request): raise RuntimeError('synthetic')
        self.send('1', 'A')
        self.assertEqual(self.run_one(analyzer=broken)['status'], 'retry')
        for message_id, note in (('2', 'B'), ('3', 'A'), ('4', 'B')):
            self.send(message_id, note)
            key = self.run_one()['capture']
        self.now += 11
        result = self.run_one()  # Message 1 again.
        self.assertEqual((result['job_id'], result['status']), (1, 'prepared'))
        self.assertEqual(self.notes(self.db, key), ['A', 'B', 'A', 'B'])
        self.assertEqual(relay.view(self.db, key)['note'], 'B')


    def test_known_gap_late_first_capture_becomes_current(self):
        """Message 1 could not be resolved until after message 2, so it has no receipt to replay."""
        self.send('1', 'A', 'https://www.instagram.com/share/xyz')
        self.assertEqual(self.run_one()['reason'], 'link-unavailable')
        self.send('2', 'B')
        key = self.run_one()['capture']
        self.now += 11
        result = bridge.process_one(self.queue, self.db, resolver=lambda url: URL, clock=lambda: self.now)
        if result['capture'] != key: raise RuntimeError('test setup is wrong')
        self.assertEqual(relay.view(self.db, key)['note'], 'B')


class Messages(Case):
    def setUp(self):
        super().setUp()
        self.db = self.open()

    def send(self, message_id, note, url=URL, **extra):
        return relay.capture(self.db, url, note=note, message_id=message_id, **extra)

    def test_every_replay_is_a_complete_no_op(self):
        for message_id, note in (('1', 'A'), ('2', 'B'), ('3', 'A'), ('4', 'B')):
            item = self.send(message_id, note)
        self.assertEqual(self.notes(self.db, item['id']), ['A', 'B', 'A', 'B'])
        before = list(self.db.iterdump())
        for message_id, note in (('1', 'A'), ('2', 'B'), ('3', 'A'), ('4', 'B'), ('1', 'changed')):
            with self.subTest(message_id=message_id, note=note):
                self.assertEqual(self.send(message_id, note), item)
                self.assertEqual(list(self.db.iterdump()), before)

    def test_adjacent_identical_notes_dedup_but_are_remembered(self):
        self.send('1', 'A')
        item = self.send('2', ' A ')
        self.assertEqual(self.notes(self.db, item['id']), ['A'])
        self.send('3', 'B')
        self.assertEqual(self.send('2', 'A')['note'], 'B')
        self.assertEqual(self.notes(self.db, item['id']), ['A', 'B'])

    def test_empty_note_is_no_transition(self):
        for message_id, note in (('1', 'A'), ('2', ''), ('3', 'A')):
            item = self.send(message_id, note)
        self.assertEqual((self.notes(self.db, item['id']), item['note']), (['A'], 'A'))

    def test_text_between_notes_is_no_transition(self):
        self.send('1', 'A')
        relay.capture(self.db, URL, text='caption')
        item = self.send('2', 'A', text='caption')
        self.assertEqual(self.notes(self.db, item['id']), ['A'])
        self.assertEqual(len(relay.rows(self.db, 'sources', item['id'])), 2)

    def test_legacy_capture_without_message_id(self):
        for note in ('A', 'B', 'A'):
            item = relay.capture(self.db, URL, note)
        self.assertEqual((self.notes(self.db, item['id']), item['note']), (['A', 'B'], 'B'))
        self.assertEqual(self.send('1', 'A')['note'], 'A')

    def test_message_cannot_move_to_another_capture(self):
        self.send('1', 'A')
        before = list(self.db.iterdump())
        with self.assertRaises(ValueError): self.send('1', 'A', url=OTHER)
        self.assertEqual(list(self.db.iterdump()), before)

    def test_invalid_message_ids(self):
        for bad in ('', 'x', '1' * 21, '1\n', 1, True):
            with self.subTest(bad), self.assertRaises(ValueError): self.send(bad, 'A')
        self.assertEqual(relay.items(self.db), [])

    def test_failed_capture_leaves_no_receipt(self):
        self.db.execute("CREATE TEMP TRIGGER fail BEFORE INSERT ON analyses BEGIN SELECT RAISE(ABORT,'synthetic'); END")
        with self.assertRaises(sqlite3.Error): self.send('1', 'A')
        self.db.execute('DROP TRIGGER fail')
        self.assertEqual(self.send('1', 'A')['note'], 'A')

    def test_receipts_are_append_only(self):
        self.send('1', 'A')
        for sql in ("UPDATE messages SET message_id='2'", 'DELETE FROM messages'):
            with self.subTest(sql), self.assertRaises(sqlite3.Error), self.db: self.db.execute(sql)


class Upgrade(Case):
    def setUp(self):
        super().setUp()
        make_v1(self.path)

    def test_open_refuses_v1_without_touching_it(self):
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, 'upgrade'): relay.open_db(self.path)
        self.assertEqual(self.path.read_bytes(), before)

    def test_preserves_every_row_and_id(self):
        before = contents(self.path)
        relay.upgrade(self.path)
        self.assertEqual(contents(self.path), before)
        db = self.open()
        self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])

        item = relay.view(db, 7)
        self.assertEqual((item['state'], item['title'], item['outcome'], item['evidence'], item['note'], item['content']),
                         ('done', 'Mine', 'Did it', 'link', 'B', 'caption'))
        self.assertEqual([(e['type'], e['id']) for e in relay.events(db, 7)],
                         [('source', 3), ('analysis', 2), ('source', 8), ('source', 11), ('analysis', 5), ('decision', 4)])
        self.assertTrue(bridge.covered(db, 7, relay.rows(db, 'sources', 7)))

    def test_schema_equals_a_new_database(self):
        relay.upgrade(self.path)
        self.open(self.dir / 'new.sqlite3')
        def schema(path):
            db = sqlite3.connect(path)
            try: return sorted(db.execute('SELECT type,name,tbl_name,sql FROM sqlite_master'), key=str)
            finally: db.close()
        self.assertEqual(schema(self.path), schema(self.dir / 'new.sqlite3'))

    def test_transitions_work_after_upgrade_and_keep_the_decision(self):
        relay.upgrade(self.path)
        db = self.open()
        item = relay.capture(db, URL, note='A', message_id='1')
        self.assertEqual((item['note'], item['state'], item['title'], item['new_context']), ('A', 'done', 'Mine', True))
        self.assertEqual([s['id'] for s in relay.rows(db, 'sources', 7)], [3, 8, 11, 21])
        for sql in ("UPDATE sources SET body='x'", 'DELETE FROM sources'):
            with self.subTest(sql), self.assertRaises(sqlite3.Error), db: db.execute(sql)

    @unittest.expectedFailure
    def test_known_gap_job_captured_under_v1_and_replayed_under_v2(self):
        """v1 kept no message IDs. Finish the queue's retry and running jobs before upgrading."""
        relay.upgrade(self.path)
        self.assertEqual(relay.capture(self.open(), URL, note='A', message_id='1')['note'], 'B')

    def test_failure_at_the_last_step_rolls_everything_back(self):
        db = sqlite3.connect(self.path)
        # Takes the name of the last object the upgrade creates.
        db.execute('CREATE TRIGGER messages_no_delete AFTER INSERT ON captures BEGIN SELECT 1; END')
        db.commit(); db.close()
        before = dump(self.path)
        with self.assertRaises(sqlite3.Error): relay.upgrade(self.path)
        self.assertEqual(dump(self.path), before)
        self.assertEqual(before[0], 1)

    def test_refuses_anything_but_v1(self):
        with self.assertRaises(TypeError): relay.upgrade()  # There is no default path.
        missing, empty, v2 = (self.dir / n for n in ('missing', 'empty', 'v2'))
        empty.touch(); self.open(v2)
        link = self.dir / 'link'; link.symlink_to(self.path)
        before = {p: p.read_bytes() for p in (empty, v2, self.path)}
        for path in (missing, empty, v2, link):
            with self.subTest(path.name), self.assertRaises((ValueError, OSError)): relay.upgrade(path)
        self.assertFalse(missing.exists())
        self.assertEqual({p: p.read_bytes() for p in before}, before)


if __name__ == '__main__':
    unittest.main()
