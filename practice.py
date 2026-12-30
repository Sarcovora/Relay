"""Private practice log for Markdown cards, stored in folder/practice.jsonl."""

import fcntl
import json
import os
import stat
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

LOG_NAME = "practice.jsonl"
RESULTS = ("helped", "mixed", "missed")
FIELDS = {"key", "result", "note", "timestamp"}
# O_NONBLOCK keeps a planted FIFO from hanging open().
SAFE_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def _check_key(key):
    if type(key) is not int or not 1 <= key <= 999999:
        raise ValueError("key must be an integer from 1 to 999999")


def _check_entry(result, note):
    if not isinstance(result, str) or result not in RESULTS:
        raise ValueError("result must be helped, mixed or missed")
    if (not isinstance(note, str) or not 1 <= len(note) <= 500
            or not note.isprintable() or not note.strip()):
        raise ValueError("note must be 1-500 printable characters and not blank")


def _check_regular(fd, name):
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{name} is not a regular file")
    return info


@contextmanager
def _open_folder(folder, key):
    """Yield a descriptor for folder after confirming the card exists."""
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | SAFE_FLAGS)
    try:
        name = f"{key:06d}.md"
        card = os.open(name, os.O_RDONLY | SAFE_FLAGS, dir_fd=fd)
        try:
            _check_regular(card, name)
        finally:
            os.close(card)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _open_log(folder_fd, flags, lock):
    fd = os.open(LOG_NAME, flags | SAFE_FLAGS, 0o600, dir_fd=folder_fd)
    with os.fdopen(fd, "r+b" if flags & os.O_RDWR else "rb", buffering=0) as log:
        if _check_regular(fd, LOG_NAME).st_nlink != 1:
            raise ValueError(f"{LOG_NAME} must not be hard linked")
        fcntl.flock(fd, lock)
        yield log


def _unique_fields(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("repeated field")
    return row


def _read(log):
    """Parse and validate every line, whichever card it belongs to."""
    data = log.readall()
    if not data:
        return []
    lines = data.split(b"\n")
    if lines.pop():
        raise ValueError("malformed history: incomplete last line")
    rows = []
    for number, line in enumerate(lines, 1):
        try:
            row = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_fields)
            if not isinstance(row, dict) or set(row) != FIELDS:
                raise ValueError("unexpected fields")
            _check_key(row["key"])
            _check_entry(row["result"], row["note"])
            if datetime.fromisoformat(row["timestamp"]).utcoffset() != timedelta(0):
                raise ValueError("timestamp is not UTC")
        except (ValueError, TypeError, RecursionError) as error:
            raise ValueError(f"malformed history: line {number}") from error
        rows.append(row)
    return rows


def record(folder: Path, key: int, result: str, note: str) -> bool:
    """Append an entry; return False if it repeats the card's latest one."""
    _check_key(key)
    _check_entry(result, note)
    with (_open_folder(folder, key) as folder_fd,
          _open_log(folder_fd, os.O_RDWR | os.O_APPEND | os.O_CREAT,
                    fcntl.LOCK_EX) as log):
        os.fchmod(log.fileno(), 0o600)
        previous = [row for row in _read(log) if row["key"] == key]
        if previous and (previous[-1]["result"], previous[-1]["note"]) == (result, note):
            return False
        row = {"key": key, "result": result, "note": note,
               "timestamp": datetime.now(timezone.utc).isoformat()}
        data = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
        size = os.fstat(log.fileno()).st_size
        try:
            if log.write(data) != len(data):
                raise OSError("incomplete write to practice history")
            os.fsync(log.fileno())
        except BaseException:
            os.ftruncate(log.fileno(), size)  # never leave a partial line
            raise
    return True


def history(folder: Path, key: int) -> list[dict]:
    """Return the card's entries, oldest first."""
    _check_key(key)
    with _open_folder(folder, key) as folder_fd:
        try:
            with _open_log(folder_fd, os.O_RDONLY, fcntl.LOCK_SH) as log:
                return [row for row in _read(log) if row["key"] == key]
        except FileNotFoundError:
            return []