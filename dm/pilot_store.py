"""Server-only enrollment and validation. Ordinary DM stores remain unbound."""
from contextlib import closing
from pathlib import Path
import secrets
import sqlite3

import relay
import relay_queue as rq
from inbox import is_id


def check_library(db, bound, schema='main'):
    expected = set(relay.SCHEMA)
    if bound:
        expected.update((rq.PILOT, relay.PILOT_RECEIPTS))
    actual = {row[0] for row in db.execute(
        f"SELECT sql FROM {schema}.sqlite_master WHERE name NOT GLOB 'sqlite_*'")}
    if (actual != expected or db.execute(f'PRAGMA {schema}.application_id').fetchone()[0] != relay.APP_ID
            or db.execute(f'PRAGMA {schema}.user_version').fetchone()[0] != relay.VERSION):
        raise ValueError('wrong pilot library')


def enroll(server):
    """Called inside initial server creation with both other stores attached and locked."""
    for schema in ('main', 'inbox', 'library'):
        if server.execute(f'PRAGMA {schema}.journal_mode').fetchone()[0] != 'delete':
            raise ValueError('enrollment requires rollback journals')
    check_library(server, False, 'library')
    version = server.execute('PRAGMA inbox.user_version').fetchone()[0]
    if version != rq.SCHEMA_VERSION or not rq._is_queue(server, version, 'inbox'):
        raise ValueError('wrong initial queue')
    for table in ('inbox.jobs', 'inbox.sqlite_sequence', 'library.captures', 'library.sources',
                  'library.arrivals', 'library.messages', 'library.analyses', 'library.decisions'):
        if server.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone():
            raise ValueError('use an empty pilot')
    pilot = secrets.token_hex(16)
    for schema in ('main', 'inbox', 'library'):
        server.execute(rq.PILOT.replace('TABLE ', f'TABLE {schema}.'))
        server.execute(f'INSERT INTO {schema}.pilot_identity VALUES(1,?)', (pilot,))
    server.execute(relay.PILOT_RECEIPTS.replace('TABLE ', 'TABLE library.'))
    server.execute(f'PRAGMA inbox.user_version={rq.SERVER_VERSION}')


def check_pair(queue, library, pilot):
    if rq.identity(queue) != pilot or rq.identity(library) != pilot:
        raise ValueError('pilot mismatch')
    if pilot:
        version = queue.execute('PRAGMA user_version').fetchone()[0]
        if version != rq.SERVER_VERSION or not rq._is_queue(queue, version):
            raise ValueError('wrong server queue')
        check_library(library, True)


def check_receipts(queue, library, server=None):
    """Require a real job for every message and every capture, including older matches.

    The worker can finish before Discord confirms the ack. Weekly must wait for it.
    """
    if library.execute('PRAGMA foreign_key_check').fetchone():
        raise ValueError('orphan record')
    if library.execute('SELECT id FROM captures EXCEPT SELECT capture FROM messages').fetchone():
        raise ValueError('unlinked capture')
    if library.execute('SELECT id FROM sources EXCEPT SELECT source FROM arrivals').fetchone():
        raise ValueError('unlinked source')
    arrivals = {}
    for job, key, kind, body in library.execute('''SELECT a.arrival,s.capture,s.kind,s.body
            FROM arrivals a LEFT JOIN sources s ON s.id=a.source'''):
        if job in arrivals or kind not in (None, 'note'):
            raise ValueError('invalid arrival')
        arrivals[job] = (key, body)
    rows = library.execute('''SELECT m.message_id,c.id,c.shortcode,c.url,r.job,r.original,r.resolved,r.note
        FROM messages m JOIN captures c ON m.capture=c.id
        LEFT JOIN pilot_receipts r ON r.message=m.message_id''')
    for message, key, code, url, job, original, resolved, note in rows:
        found = queue.execute('SELECT message_id,url,note FROM jobs WHERE id=?', (job,)).fetchone()
        if (not found or tuple(found) != (message, original, note) or resolved != code
                or relay.identify(url)[:2] != (url, code)
                or ('/share/' not in original and relay.identify(original)[1] != code)):
            raise ValueError('unverified receipt')
        expected = relay.clean(note, 500)
        if relay.youtube_intake.is_youtube(original):
            expected = relay.youtube_intake.mark(expected, relay.identify(original)[2])
        if arrivals.pop(job, None) != ((key, expected) if expected else (None, None)):
            raise ValueError('wrong note provenance')
        if server is not None:
            ack = server.execute("SELECT remote FROM sent WHERE source=? AND stage='ack'",
                                 (message,)).fetchone()
            if not ack or not is_id(ack[0]) or not is_id(message) or int(ack[0]) <= int(message):
                raise ValueError('missing or invalid server receipt')
    if arrivals:
        raise ValueError('unlinked arrival')


def worker_pair(queue, library, job=None):
    """Validate the worker's open handles, including queues opened before enrollment."""
    with queue.reader() as conn:
        pilot = rq.identity(conn)
        check_pair(conn, library, pilot)
        path = Path(conn.execute('PRAGMA database_list').fetchone()[2])
        server = path.with_name('server.sqlite3')
        if pilot or (path.name == 'queue.sqlite3' and server.exists()):
            with closing(sqlite3.connect(server.as_uri() + '?mode=ro', uri=True)) as db:
                if rq.identity(db) != pilot:
                    raise ValueError('wrong server')
        if pilot and job is None and conn.execute(
                "SELECT 1 FROM jobs WHERE status IN ('queued','retry','running') LIMIT 1").fetchone():
            check_receipts(conn, library)
        if pilot and job is not None:
            row = conn.execute("SELECT message_id,url,note,token FROM jobs WHERE id=? AND status='running'",
                               (job['id'],)).fetchone()
            if not row or tuple(row) != tuple(job[k] for k in ('message_id','url','note','token')):
                raise ValueError('wrong job')
            check_receipts(conn, library)
        return pilot
