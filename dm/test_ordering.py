"""Offline tests of note order. Every database is synthetic and lives in a temporary directory.

The order of notes is the order their jobs entered the queue (job id), however late a job is
captured and whatever its message ID.
"""
import sqlite3
import unittest

import bridge
import relay
from relay_queue import Queue
from test_intent import DRAFT, OTHER, URL, Case, dump, make_v1

SHARE = 'https://www.instagram.com/share/xyz'

# Frozen copy of the v2 format. Do not derive it from relay.SCHEMA.
V2_SCHEMA = ['''CREATE TABLE captures(id INTEGER PRIMARY KEY, shortcode TEXT NOT NULL UNIQUE,
        url TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL, rev INTEGER NOT NULL)''',
    '''CREATE TABLE sources(id INTEGER PRIMARY KEY, capture INTEGER NOT NULL REFERENCES captures(id),
        rev INTEGER NOT NULL, at REAL NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('note','text')),
        body TEXT NOT NULL)''',
    "CREATE UNIQUE INDEX sources_text ON sources(capture,body) WHERE kind='text'",
    '''CREATE TABLE analyses(id INTEGER PRIMARY KEY, capture INTEGER NOT NULL REFERENCES captures(id),
        rev INTEGER NOT NULL, at REAL NOT NULL, producer TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('waiting','prepared')), title TEXT NOT NULL, tags TEXT NOT NULL,
        outcome TEXT NOT NULL, next_step TEXT NOT NULL, sources TEXT NOT NULL)''',
    '''CREATE TABLE decisions(id INTEGER PRIMARY KEY, capture INTEGER NOT NULL REFERENCES captures(id),
        rev INTEGER NOT NULL, at REAL NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('waiting','prepared','done','dismissed')),
        title TEXT, tags TEXT, outcome TEXT NOT NULL, next_step TEXT, evidence TEXT)''',
    '''CREATE TABLE messages(message_id TEXT PRIMARY KEY NOT NULL,
        capture INTEGER NOT NULL REFERENCES captures(id), at REAL NOT NULL)''',
    *(f'''CREATE TRIGGER {table}_no_{verb} BEFORE {verb} ON {table}
        BEGIN SELECT RAISE(ABORT,'{table} is append-only'); END'''
      for table in ('sources', 'analyses', 'decisions', 'messages') for verb in ('update', 'delete'))]


def make_v2(path):
    """A disposable v2 database whose capture went A, B, A."""
    db = sqlite3.connect(path)
    with db:
        for statement in V2_SCHEMA: db.execute(statement)
        db.execute('INSERT INTO captures VALUES(7,?,?,100,120,3)', ('abc', URL))
        for n, body in enumerate('ABA', 1):
            db.execute("INSERT INTO sources VALUES(?,7,?,100,'note',?)", (n, n, body))
            db.execute('INSERT INTO messages VALUES(?,7,100)', (str(n),))
        db.execute("INSERT INTO analyses VALUES(1,7,3,120,'template','waiting','Needs context','[]','None.','Share.','[1, 2, 3]')")
        db.execute(f'PRAGMA application_id={relay.APP_ID}')
        db.execute('PRAGMA user_version=2')
    db.close()


def schema(path):
    db = sqlite3.connect(path)
    try: return sorted(db.execute('SELECT type,name,tbl_name,sql FROM sqlite_master'), key=str)
    finally: db.close()


class ThroughQueue(Case):
    def setUp(self):
        super().setUp()
        self.now, self.seen = 1000.0, []
        self.db = self.queue = None
        self.restart()

    def restart(self):
        """Close both files and open them again, as a new process would."""
        if self.db is not None: self.db.close(); self.queue.close()
        self.db, self.queue = self.open(), Queue(self.dir / 'queue.sqlite3')
        self.addCleanup(self.queue.close)

    def draft(self, request):
        self.seen.append([s['body'] for s in request['sources']])
        return dict(DRAFT)

    def run_one(self, resolver=None, analyzer=None):
        return bridge.process_one(self.queue, self.db, resolver=resolver, analyzer=analyzer or self.draft,
                                  clock=lambda: self.now)

    def strand(self, message_id, note):
        """Enqueue a job whose link cannot be resolved yet."""
        self.queue.enqueue(message_id, SHARE, note, self.now)
        self.assertEqual(self.run_one()['reason'], 'link-unavailable')

    def send(self, message_id, note):
        self.queue.enqueue(message_id, URL, note, self.now)
        result = self.run_one()
        self.assertEqual(result['status'], 'prepared')
        return result['capture']

    def test_late_first_capture_is_history_not_current(self):
        self.strand('1', 'A')
        key = self.send('2', 'B')
        self.now += 11
        result = self.run_one(resolver=lambda url: URL)
        self.assertEqual((result['job_id'], result['capture'], result['status']), (1, key, 'prepared'))
        self.assertEqual(self.seen[-1], ['A', 'B'])  # The analyzer's last note is the current one.
        self.assertEqual(relay.view(self.db, key)['note'], 'B')
        self.assertCountEqual(self.notes(self.db, key), ['A', 'B'])
        self.assertIn('A', [e.get('body') for e in relay.events(self.db, key)])
        self.assertEqual(set(relay.rows(self.db, 'analyses', key)[-1]['sources']),
                         {s['id'] for s in relay.rows(self.db, 'sources', key)})

    def test_order_is_job_id_not_message_id(self):
        self.strand('900', 'A')
        key = self.send('5', 'B')
        self.now += 11
        self.run_one(resolver=lambda url: URL)
        self.assertEqual((relay.view(self.db, key)['note'], self.seen[-1]), ('B', ['A', 'B']))

    def test_order_survives_restarts_at_every_step(self):
        def broken(request): raise RuntimeError('synthetic')
        self.strand('1', 'A')
        self.restart()
        key = self.send('2', 'B')
        self.restart()
        self.now += 11
        result = self.run_one(resolver=lambda url: URL, analyzer=broken)  # Captured, not analyzed.
        self.assertEqual(result['reason'], 'analysis-failed')
        self.restart()
        self.assertEqual(relay.view(self.db, key)['note'], 'B')
        self.now += 11
        self.assertEqual(self.run_one(resolver=lambda url: URL)['status'], 'prepared')
        self.assertEqual(self.seen[-1], ['A', 'B'])
        self.restart()
        self.assertEqual(relay.view(self.db, key)['note'], 'B')

    def test_late_note_between_identical_notes(self):
        key = self.send('1', 'A')
        self.strand('2', 'B')
        self.send('3', 'A')  # Adds no source, but still says A is newer than job 2.
        self.now += 11
        self.assertEqual(self.run_one(resolver=lambda url: URL)['job_id'], 2)
        self.assertEqual((relay.view(self.db, key)['note'], self.seen[-1]), ('A', ['B', 'A']))

    def test_newer_job_still_becomes_current(self):
        self.strand('1', 'A')
        key = self.send('2', 'B')
        self.now += 11
        self.run_one(resolver=lambda url: URL)
        self.send('3', 'C')
        self.assertEqual((relay.view(self.db, key)['note'], self.seen[-1]), ('C', ['A', 'B', 'C']))


class Arrivals(Case):
    def setUp(self):
        super().setUp()
        self.db = self.open()

    def send(self, arrival, note, url=URL, **extra):
        # Message IDs run backwards here, so using them for order would fail.
        return relay.capture(self.db, url, note=note, message_id=str(1000 - arrival), arrival=arrival, **extra)

    def test_several_late_notes_in_any_order(self):
        for arrival, note in ((4, 'D'), (2, 'B'), (3, 'C'), (1, 'A')):
            item = self.send(arrival, note)
            self.assertEqual(item['note'], 'D')
        self.assertEqual([s['body'] for s in relay.ordered_sources(self.db, item['id'])], ['A', 'B', 'C', 'D'])
        self.assertEqual(self.notes(self.db, item['id']), ['D', 'B', 'C', 'A'])  # History is as recorded.

    def test_late_repeat_of_a_neighbour_adds_no_source(self):
        self.send(1, 'A'); self.send(4, 'B')
        self.send(2, 'A')
        item = self.send(3, 'B')
        self.assertEqual((self.notes(self.db, item['id']), item['note']), (['A', 'B'], 'B'))

    def test_late_repeat_of_a_distant_note_is_kept(self):
        self.send(1, 'A'); self.send(2, 'B'); self.send(4, 'C')
        item = self.send(3, 'A')
        self.assertEqual((self.notes(self.db, item['id']), item['note']), (['A', 'B', 'C', 'A'], 'C'))

    def test_replay_changes_nothing(self):
        for arrival, note in ((2, 'B'), (1, 'A'), (3, '')): item = self.send(arrival, note)
        before = list(self.db.iterdump())
        for arrival, note in ((1, 'A'), (2, 'B'), (3, 'changed')):
            self.assertEqual(self.send(arrival, note), item)
        self.assertEqual(list(self.db.iterdump()), before)

    def test_direct_note_follows_every_job_captured_before_it(self):
        self.send(1, 'A'); self.send(3, '', url=OTHER)  # Even one for another capture, without a note.
        self.assertEqual(relay.capture(self.db, URL, note='direct')['note'], 'direct')
        self.assertEqual(self.send(2, 'late')['note'], 'direct')
        self.assertEqual(self.send(4, 'newer')['note'], 'newer')

    def test_text_keeps_its_place(self):
        self.send(2, 'B', text='caption')
        item = self.send(1, 'A')
        self.assertEqual((item['note'], item['content']), ('B', 'caption'))
        self.assertEqual([s['body'] for s in relay.ordered_sources(self.db, item['id'])], ['A', 'caption', 'B'])

    def test_late_note_is_new_context_and_keeps_the_decision(self):
        key = self.send(2, 'B')['id']
        relay.resolve(self.db, key, 'done', 'Did it', evidence='link')
        item = self.send(1, 'A')
        self.assertEqual((item['note'], item['state'], item['new_context']), ('B', 'done', True))

    def test_invalid_arrivals(self):
        for bad in (0, -1, 2**63, True, '1', 1.0):
            with self.subTest(bad), self.assertRaises(ValueError):
                relay.capture(self.db, URL, note='A', message_id='1', arrival=bad)
        with self.assertRaises(ValueError): relay.capture(self.db, URL, note='A', arrival=1)
        self.assertEqual(relay.items(self.db), [])

    def test_arrivals_are_append_only(self):
        self.send(1, 'A')
        for sql in ('UPDATE arrivals SET arrival=9', 'DELETE FROM arrivals'):
            with self.subTest(sql), self.assertRaisesRegex(sqlite3.Error, 'append-only'), self.db: self.db.execute(sql)


class UpgradeFromV2(Case):
    def setUp(self):
        super().setUp()
        make_v2(self.path)

    def test_open_refuses_v2_without_touching_it(self):
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, 'upgrade'): relay.open_db(self.path)
        self.assertEqual(self.path.read_bytes(), before)

    def test_keeps_every_row_and_the_current_note(self):
        def inserts(path): return [s for s in dump(path)[1] if s.startswith('INSERT')]
        before = inserts(self.path)
        relay.upgrade(self.path)
        self.assertEqual(inserts(self.path), before)
        db = self.open()
        self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
        self.assertEqual((relay.view(db, 7)['note'], self.notes(db, 7)), ('A', ['A', 'B', 'A']))

    def test_every_route_gives_the_schema_of_a_new_database(self):
        relay.upgrade(self.path)
        v1 = self.dir / 'v1.sqlite3'; make_v1(v1); relay.upgrade(v1)
        new = self.dir / 'new.sqlite3'; self.open(new)
        self.assertEqual(schema(self.path), schema(new))
        self.assertEqual(schema(v1), schema(new))

    def test_order_works_after_upgrade(self):
        relay.upgrade(self.path)
        db = self.open()
        self.assertEqual(relay.capture(db, URL, note='D', message_id='20', arrival=6)['note'], 'D')
        self.assertEqual(relay.capture(db, URL, note='C', message_id='21', arrival=5)['note'], 'D')

    def test_failure_rolls_everything_back(self):
        db = sqlite3.connect(self.path)
        # Takes the name of the last object this upgrade creates.
        db.execute('CREATE TRIGGER arrivals_no_delete AFTER INSERT ON captures BEGIN SELECT 1; END')
        db.commit(); db.close()
        before = dump(self.path)
        with self.assertRaises(sqlite3.Error): relay.upgrade(self.path)
        self.assertEqual(dump(self.path), before)
        self.assertEqual(before[0], 2)


if __name__ == '__main__':
    unittest.main()
