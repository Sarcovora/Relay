"""Durable, private SQLite job queue. Offline; stored content is never executed."""

import os
import re
import secrets
import sqlite3
import stat
import threading
from contextlib import closing, contextmanager
from pathlib import Path

MAX_ATTEMPTS = 3
RETRY_DELAY = 10
MAX_NOTE_CHARS = 4000
MAX_LEASE = 86_400
MAX_TIME = 1e12
MAX_TOKEN_CHARS = 128
MAX_JOB_ID = 2**63 - 1
SCHEMA_VERSION = 3
SERVER_VERSION = 4  # Only queues enrolled by a new server pilot.
PILOT = "CREATE TABLE pilot_identity(id INTEGER PRIMARY KEY CHECK(id=1), pilot TEXT NOT NULL)"

# Why a job is waiting. Fixed codes only, so a reason can never carry private text.
# The database enforces this list too: changing it needs a new schema version.
REASONS = (
    "unspecified",  # none was given, or the job predates reasons
    "attempts-exhausted",
    "lease-expired",
    "link-unavailable",
    "capture-rejected",
    "missing-captions",
    "no-analysis",
    "analysis-failed",
    "sources-changed",
)

_MESSAGE_ID = re.compile(r"[0-9]{1,20}")
_URL = re.compile(
    r"https://www\.instagram\.com/(?:reel|share)/[A-Za-z0-9_-]{1,64}/?"
    r"|https://www\.youtube\.com/watch\?v=[A-Za-z0-9_-]{11}(?:&t=(?:0|[1-9][0-9]{0,7})s)?"
)
_OPEN_LOCK = threading.Lock()

_SCHEMA_V1 = """
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE,
    url TEXT NOT NULL,
    note TEXT NOT NULL,
    created_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'retry', 'prepared', 'waiting')),
    attempt INTEGER NOT NULL DEFAULT 0,
    available_at REAL,
    token TEXT,
    lease_expires REAL
)
"""

# New queues take this step too, so fresh and migrated files share one schema.
_MIGRATE_V2 = (
    "ALTER TABLE jobs ADD COLUMN reason TEXT CHECK (reason IN ({}))".format(
        ", ".join(f"'{reason}'" for reason in REASONS)
    ),
    "UPDATE jobs SET reason = 'unspecified' WHERE status = 'waiting'",
)


def identity(conn, schema='main'):
    found = conn.execute(f"SELECT sql FROM {schema}.sqlite_master WHERE name='pilot_identity'").fetchall()
    if not found:
        return None
    if len(found) != 1 or found[0][0] != PILOT:
        raise ValueError('invalid pilot schema')
    rows = conn.execute(f'SELECT id,pilot FROM {schema}.pilot_identity').fetchall()
    if len(rows) != 1 or rows[0][0] != 1 or not re.fullmatch('[0-9a-f]{32}', rows[0][1]):
        raise ValueError('invalid pilot identity')
    return rows[0][1]


def require_dm_folder(folder):
    """Any surviving enrollment rules out DM use, even if the queue was replaced."""
    for name in ('server.sqlite3', 'relay.sqlite3', 'queue.sqlite3'):
        path = folder / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('invalid inbox file')
        with closing(sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True)) as db:
            if identity(db) is not None:
                raise ValueError('submit through the server inbox')


def _is_queue(conn, version, schema='main'):
    """Only jobs (including both v2 reason lists), plus the mandatory v4 identity."""
    found = conn.execute(
        f"SELECT name, sql FROM {schema}.sqlite_master WHERE name NOT GLOB 'sqlite_*'"
    ).fetchall()
    if version == SERVER_VERSION:
        if not identity(conn, schema): return False
        found = [row for row in found if row[0] != 'pilot_identity']
    elif version not in (1, 2, SCHEMA_VERSION):
        return False
    if len(found) != 1 or found[0][0] != 'jobs':
        return False
    sql = re.sub(r'\s+,', ',', found[0][1]).split()
    if version == 1:
        return sql == _SCHEMA_V1.split()
    column = _MIGRATE_V2[0].split('ADD COLUMN ')[1]
    expected = _SCHEMA_V1.rstrip()[:-1].rstrip() + ', ' + column + ')'
    return sql == expected.split() or (version == 2 and
        sql == expected.replace("'missing-captions', ", '').split())


def _check_match(name, value, pattern):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(f"invalid {name}")


def _check_seconds(name, value, maximum):
    # The range comparison also rejects NaN and infinity.
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0 <= value <= maximum
    ):
        raise ValueError(f"invalid {name}")


def _check_job_id(value):
    if type(value) is not int or not 1 <= value <= MAX_JOB_ID:
        raise ValueError("invalid job_id")


def _check_note(value):
    if not isinstance(value, str) or len(value) > MAX_NOTE_CHARS:
        raise ValueError("invalid note")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("invalid note") from None


def _secure_file(path):
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    except FileExistsError:
        # Do not open an existing database here: closing that descriptor would
        # release POSIX locks held by this process's other SQLite connections.
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("queue path must be a regular file") from None
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.chmod(path, 0o600)
    else:
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)


class Queue:
    """Invalid input raises ValueError; storage failures raise sqlite3.Error."""

    def __init__(self, path):
        # An absolute path keeps ":memory:" and "" from selecting volatile storage.
        path = os.path.abspath(os.fsdecode(path))
        self._lock = threading.Lock()
        self._intake_pilot = None
        with _OPEN_LOCK:
            _secure_file(path)
            self._conn = sqlite3.connect(
                path, timeout=30, isolation_level=None, check_same_thread=False
            )
        try:
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA synchronous = EXTRA")
            self._conn.execute("PRAGMA fullfsync = ON")
            self._initialize()
        except BaseException:
            self._conn.close()
            raise

    def _initialize(self):
        with self._transaction() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version in (SCHEMA_VERSION, SERVER_VERSION) and _is_queue(conn, version):
                return
            if version == 0 and not conn.execute(
                "SELECT 1 FROM sqlite_master"
            ).fetchone():
                conn.execute(_SCHEMA_V1)
            elif version == 2 and _is_queue(conn, version):
                # Replace the CHECK atomically; retain leases and sqlite_sequence.
                conn.execute('ALTER TABLE jobs RENAME COLUMN reason TO old_reason')
                conn.execute(_MIGRATE_V2[0])
                conn.execute('UPDATE jobs SET reason=old_reason')
                conn.execute('ALTER TABLE jobs DROP COLUMN old_reason')
            elif version != 1 or not _is_queue(conn, version):
                raise ValueError("not a compatible queue database")
            if version != 2:
                for statement in _MIGRATE_V2:
                    conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @contextmanager
    def _transaction(self):
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    @contextmanager
    def reader(self):
        """Inspect the same connection used to claim jobs, never a reopened path."""
        with self._lock:
            yield self._conn

    def bind_server_intake(self, pilot):
        """Pin this server session's handle after its stores have been paired."""
        with self.reader() as conn:
            if identity(conn) != pilot:
                raise ValueError('wrong server queue')
            self._intake_pilot = pilot

    def require_unbound(self):
        with self.reader() as conn:
            if identity(conn) is not None:
                raise ValueError('submit through the server inbox')
            folder = Path(conn.execute('PRAGMA database_list').fetchone()[2]).parent
        require_dm_folder(folder)

    def enqueue(self, message_id, url, note, now):
        """Return the durable job id; a replayed message_id keeps the original."""
        _check_match("message_id", message_id, _MESSAGE_ID)
        _check_match("url", url, _URL)
        _check_note(note)
        _check_seconds("now", now, MAX_TIME)
        with self._transaction() as conn:
            # Enrollment can occur while a DM is fetched or stdin is blocked.
            if identity(conn) != self._intake_pilot:
                raise ValueError('wrong intake for queue')
            row = conn.execute(
                "SELECT id FROM jobs WHERE message_id = ?", (message_id,)
            ).fetchone()
            if row:
                job_id = row["id"]
            else:
                job_id = conn.execute(
                    "INSERT INTO jobs (message_id, url, note, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (message_id, url, note, now),
                ).lastrowid
        return job_id

    def original_id(self, message_id):
        with self._lock:
            row=self._conn.execute('SELECT id FROM jobs WHERE message_id=?',(message_id,)).fetchone()
            return row['id'] if row else None

    def claim(self, now, lease=30):
        """Lease the oldest available job, or return None."""
        _check_seconds("now", now, MAX_TIME)
        _check_seconds("lease", lease, MAX_LEASE)
        if lease == 0:
            raise ValueError("invalid lease")
        with self._transaction() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'waiting', reason = 'lease-expired', "
                "token = NULL, lease_expires = NULL WHERE status = 'running' "
                "AND lease_expires <= ? AND attempt >= ?",
                (now, MAX_ATTEMPTS),
            )
            row = conn.execute(
                "SELECT id, message_id, url, note, attempt FROM jobs "
                "WHERE status = 'queued' "
                "OR (status = 'retry' AND available_at <= ?) "
                "OR (status = 'running' AND lease_expires <= ?) "
                "ORDER BY id LIMIT 1",
                (now, now),
            ).fetchone()
            job = None
            if row:
                job = dict(row)
                job["attempt"] += 1
                job["token"] = secrets.token_hex(16)
                conn.execute(
                    "UPDATE jobs SET status = 'running', attempt = ?, token = ?, "
                    "lease_expires = ?, available_at = NULL WHERE id = ?",
                    (job["attempt"], job["token"], now + lease, job["id"]),
                )
        return job

    def finish(self, job_id, token, status, now, reason=None):
        """Record an outcome; return False if the caller has no live lease.

        reason is one of REASONS. It is stored only if the job ends up waiting.
        """
        _check_job_id(job_id)
        if not isinstance(token, str) or not 1 <= len(token) <= MAX_TOKEN_CHARS:
            raise ValueError("invalid token")
        if status not in ("prepared", "waiting", "retry"):
            raise ValueError("invalid status")
        _check_seconds("now", now, MAX_TIME)
        if reason is None:
            reason = "attempts-exhausted" if status == "retry" else "unspecified"
        elif reason not in REASONS:
            raise ValueError("invalid reason")
        with self._transaction() as conn:
            changed = conn.execute(
                "UPDATE jobs SET "
                "status = CASE WHEN :status = 'retry' AND attempt >= :limit "
                "THEN 'waiting' ELSE :status END, "
                "available_at = CASE WHEN :status = 'retry' AND attempt < :limit "
                "THEN :available END, "
                "reason = CASE WHEN :status = 'waiting' "
                "OR (:status = 'retry' AND attempt >= :limit) THEN :reason END, "
                "token = NULL, lease_expires = NULL "
                "WHERE id = :id AND status = 'running' AND token = :token "
                "AND lease_expires > :now",
                {
                    "status": status,
                    "limit": MAX_ATTEMPTS,
                    "available": now + RETRY_DELAY,
                    "id": job_id,
                    "token": token,
                    "now": now,
                    "reason": reason,
                },
            ).rowcount
        return changed == 1

    def list_waiting(self):
        """Return waiting jobs, oldest first, without message ids, links or notes.

        A final attempt that expired is listed once a later claim() notices it.
        """
        with self._lock:
            rows = self._conn.execute(
                # An older process that still has the file open stores no reason.
                "SELECT id, COALESCE(reason, 'unspecified') AS reason, attempt, "
                "created_at FROM jobs WHERE status = 'waiting' ORDER BY id"
            ).fetchall()
        return [dict(row) for row in rows]

    def requeue(self, job_id, now):
        """Give a waiting job a full set of new attempts; return False if not waiting.

        The message and note are untouched. available_at records when this happened.
        """
        _check_job_id(job_id)
        _check_seconds("now", now, MAX_TIME)
        with self._transaction() as conn:
            changed = conn.execute(
                "UPDATE jobs SET status = 'queued', attempt = 0, reason = NULL, "
                "available_at = ?, token = NULL, lease_expires = NULL "
                "WHERE id = ? AND status = 'waiting'",
                (now, job_id),
            ).rowcount
        return changed == 1

    def get(self, job_id):
        """Return stored job state without its lease token, or None if unknown."""
        _check_job_id(job_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT id, message_id, url, note, status, attempt "
                "FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
        return dict(row) if row else None

    def close(self):
        with self._lock:
            self._conn.close()
