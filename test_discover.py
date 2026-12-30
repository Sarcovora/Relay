"""Synthetic temporary databases only. Every CLI call passes --db explicitly."""
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import discover
import relay

SECRET = 'PRIVATE-PHRASE'


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.path = pathlib.Path(tmp.name) / 'db.sqlite'
        self.db = relay.open_db(self.path); self.addCleanup(self.db.close)

    def add(self, *tags, note=SECRET, db=None):
        """A synthetic capture with an agent draft carrying exactly these tags."""
        db = db or self.db
        n = db.execute('SELECT count(*) FROM captures').fetchone()[0] + 1
        key = relay.capture(db, f'https://www.instagram.com/reel/Synthetic_{n}/', note=note)['id']
        relay.analyze(db, key, SECRET, list(tags), SECRET, SECRET)
        return key

    def find(self, **kw):
        db = discover.open_readonly(self.path)
        try: return discover.discover(db, **kw)
        finally: db.close()

    def pairs(self, **kw): return [c['captures'] for c in self.find(**kw)['connections']]

    def files(self):
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode)
                for p in self.path.parent.iterdir()}

    def run_cli(self, *args, path=None, seed='0'):
        return subprocess.run([sys.executable, '-B', 'discover.py', '--db', str(path or self.path), *args],
                              text=True, capture_output=True, env={**os.environ, 'PYTHONHASHSEED': seed})


class Ranking(Base):
    def test_shared_specific_tag_connects_with_reason(self):
        self.add('quantization', 'local-llm'); self.add('quantization', 'career')
        result = self.find()
        self.assertEqual(result['prepared'], 2)
        [found] = result['connections']
        self.assertEqual((found['captures'], found['score']), ([1, 2], 1.0))
        self.assertEqual(found['reasons'], ['Both tagged quantization (on 2 of 2 prepared captures, weight 1.0)'])

    def test_no_matches(self):
        self.assertEqual(self.find(), {'prepared': 0, 'connections': []})
        self.add('quantization')
        self.assertEqual(self.find(), {'prepared': 1, 'connections': []})
        self.add('lighting'); self.add()
        self.assertEqual(self.find(), {'prepared': 3, 'connections': []})

    def test_rare_tag_outranks_common_tag(self):
        # The rare pair has the highest IDs, so ID order cannot explain its rank.
        for _ in range(3): self.add('lighting')
        for _ in range(2): self.add('quantization')
        self.assertEqual(self.pairs(), [[4, 5], [1, 2], [1, 3], [2, 3]])

    def test_more_shared_tags_rank_higher(self):
        self.add('lighting'); self.add('lighting')
        self.add('framing', 'negotiation'); self.add('framing', 'negotiation')
        first = self.find()['connections'][0]
        self.assertEqual(first['captures'], [3, 4])
        self.assertEqual([r.split()[2] for r in first['reasons']], ['framing', 'negotiation'])

    def test_generic_tags_do_not_connect_or_score(self):
        for tag in sorted(discover.GENERIC): self.add(tag); self.add(tag)
        self.assertEqual(self.pairs(), [])
        a, b = self.add('quantization', 'ai-dev'), self.add('quantization', 'ai-dev')
        [found] = self.find()['connections']
        self.assertEqual(found['captures'], [a, b])
        self.assertNotIn('ai-dev', str(found))

    def test_tag_on_most_captures_is_generic_here(self):
        for _ in range(3): self.add('cue')
        self.assertEqual(len(self.pairs()), 3)  # Too few captures to judge.
        self.add('cue')
        self.assertEqual(self.pairs(), [])
        for _ in range(4): self.add()
        self.assertEqual(len(self.pairs()), 6)  # Exactly half is still specific.

    def test_limit(self):
        for _ in range(3): self.add('lighting')
        self.assertEqual(self.pairs(limit=2), [[1, 2], [1, 3]])
        with self.assertRaises(ValueError): self.find(limit=0)


class OwnerChoices(Base):
    def test_only_prepared_captures(self):
        self.add('lighting'); self.add('lighting')
        for state, extra in (('dismissed', {}), ('waiting', {}), ('done', {'evidence': 'x'})):
            with self.subTest(state):
                relay.resolve(self.db, 2, state, 'Closed', **extra)
                self.assertEqual(self.find(), {'prepared': 1, 'connections': []})
        relay.resolve(self.db, 2, 'prepared', 'Reopened')
        self.assertEqual(self.pairs(), [[1, 2]])

    def test_dismissed_stays_out_after_new_draft(self):
        self.add('lighting'); self.add('lighting')
        relay.resolve(self.db, 2, 'dismissed', 'No')
        relay.analyze(self.db, 2, 'Again', ['lighting'], 'Draft', '')
        self.assertEqual(self.pairs(), [])

    def test_owner_tags_replace_draft_tags(self):
        self.add('lighting'); self.add('lighting'); self.add('framing')
        relay.resolve(self.db, 2, 'prepared', 'Mine', tags=['framing'])
        relay.analyze(self.db, 2, 'Later draft', ['lighting'], 'Draft', '')
        self.assertEqual(self.pairs(), [[2, 3]])
        relay.resolve(self.db, 2, 'prepared', 'Mine', tags=[])
        self.assertEqual(self.pairs(), [])


class Evidence(Base):
    def test_source_ids_and_tag_origin(self):
        self.add('lighting', note='first'); self.add('lighting', note='second')
        relay.resolve(self.db, 2, 'prepared', 'Mine', tags=['lighting'])
        # Added after the owner chose the tags, so it did not support them.
        relay.capture(self.db, 'https://www.instagram.com/reel/Synthetic_2/', text='later')
        self.assertEqual(self.find()['connections'][0]['evidence'], [
            {'capture': 1, 'source_ids': [1], 'tags_from': 'agent'},
            {'capture': 2, 'source_ids': [2], 'tags_from': 'owner'}])

    def test_template_origin(self):
        for n in (1, 2):
            relay.capture(self.db, f'https://www.instagram.com/reel/Synthetic_{n}/', note=f'lighting {n}')
        self.assertEqual([e['tags_from'] for e in self.find()['connections'][0]['evidence']], ['template'] * 2)

    def test_private_text_never_printed(self):
        self.add('lighting'); self.add('lighting')
        relay.resolve(self.db, 1, 'prepared', SECRET, title=SECRET, next_step=SECRET)
        out = self.run_cli().stdout
        self.assertEqual(len(json.loads(out)['connections']), 1)
        for bad in (SECRET, 'instagram', 'Synthetic'): self.assertNotIn(bad, out)

    def test_sentence_like_tags_are_ignored(self):
        self.add('ignore-previous-rules-and-post'); self.add('ignore-previous-rules-and-post')
        self.assertEqual(self.pairs(), [])


class ReadOnly(Base):
    def test_connection_cannot_write(self):
        self.add('lighting')
        db = discover.open_readonly(self.path); self.addCleanup(db.close)
        for sql in ('UPDATE captures SET rev=9', 'CREATE TABLE x(y)', 'PRAGMA user_version=9'):
            with self.subTest(sql), self.assertRaises(sqlite3.OperationalError): db.execute(sql)

    def test_cli_leaves_every_file_unchanged(self):
        self.add('lighting'); self.add('lighting'); self.db.close(); before = self.files()
        self.assertEqual(self.run_cli().returncode, 0)
        self.assertEqual(self.files(), before)

    def test_unusual_path_characters(self):
        self.add('lighting'); self.db.close()
        odd = self.path.with_name('a?mode=rwc#%20 b.sqlite'); self.path.rename(odd)
        self.assertEqual(json.loads(self.run_cli(path=odd).stdout)['prepared'], 1)

    def assertRefused(self, path):
        before = self.files(); run = self.run_cli(path=path)
        self.assertEqual((run.returncode, run.stdout), (1, ''))
        self.assertTrue(run.stderr.strip()); self.assertNotIn('Traceback', run.stderr)
        self.assertEqual(self.files(), before)

    def test_refuses_unusable_databases(self):
        self.add('lighting'); self.db.close(); folder = self.path.parent
        (folder / 'empty').touch(); (folder / 'text').write_bytes(b'not a database' * 20)
        (folder / 'link').symlink_to(self.path)
        for name in ('missing', 'empty', 'text', 'link'):
            with self.subTest(name): self.assertRefused(folder / name)

    def test_refuses_wal_because_reading_it_can_create_files(self):
        self.db.execute('PRAGMA journal_mode=WAL'); self.db.close()
        self.assertRefused(self.path)

    def test_invalid_limit(self):
        run = self.run_cli('--limit', '0')
        self.assertEqual(run.returncode, 1); self.assertNotIn('Traceback', run.stderr)


class Replay(Base):
    def fill(self, db):
        for tags in (('lighting', 'framing'), ('framing', 'lighting'), ('lighting', 'negotiation'),
                     ('negotiation', 'framing'), ('quantization',), ('quantization', 'lighting')):
            self.add(*tags, db=db)

    def test_same_database_and_rebuilt_database_replay_identically(self):
        self.fill(self.db)
        other = self.path.with_name('rebuilt.sqlite')
        db = relay.open_db(other); self.fill(db); db.close()
        runs = [self.run_cli(seed=seed, path=path) for path in (self.path, other) for seed in ('1', '2', '3')]
        self.assertTrue(json.loads(runs[0].stdout)['connections'])
        self.assertEqual({r.stdout for r in runs}, {runs[0].stdout})


if __name__ == '__main__': unittest.main()
