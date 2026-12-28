"""Guards for the on-disk Chroma store: one writer at a time, and a freeze check.

Chroma's PersistentClient is not safe for two writing processes. Each one keeps
its own in-memory HNSW graph and hands out its own labels, so overlapping runs
persist duplicate and missing labels without raising. The next delete that
lands on a missing label then blocks forever inside native code, on every
open, including a plain count(). That froze this index from 2026-11-22 to
2026-12-28.
"""
import datetime
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager

from filelock import FileLock, Timeout

LOCK_NAME = ".index-writer.lock"
SQLITE_NAME = "chroma.sqlite3"

# Long enough for a normal incremental run to finish ahead of us.
WRITER_WAIT_S = 30 * 60
# count() on the real 17,700-chunk store takes under 2 s, imports included.
PROBE_TIMEOUT_S = 90

_PROBE = (
    "import sys, chromadb\n"
    "client = chromadb.PersistentClient(path=sys.argv[1])\n"
    "for collection in client.list_collections():\n"
    "    collection.count()\n"
)


class IndexBusyError(RuntimeError):
    """Another process holds the writer lock."""


@contextmanager
def index_writer_lock(db_path: str, timeout: float = WRITER_WAIT_S):
    """Hold the store's writer lock; raise IndexBusyError after `timeout` seconds.

    The operating system owns the lock, so a killed writer never leaves it stuck.
    """
    os.makedirs(db_path, exist_ok=True)
    lock = FileLock(os.path.join(db_path, LOCK_NAME))
    try:
        lock.acquire(timeout=timeout)
    except Timeout as exc:
        raise IndexBusyError(f"another process is writing the index at {db_path}") from exc
    try:
        yield
    finally:
        lock.release()


def _kill_tree(proc) -> None:
    # A Windows venv's python.exe is a launcher; killing only it leaves the
    # real interpreter (and its memory) behind.
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        proc.kill()


def store_responds(db_path: str, timeout: float = PROBE_TIMEOUT_S, probe: str = _PROBE) -> bool:
    """False when opening and counting the store hangs or crashes.

    Runs in a child process because the hang holds the interpreter lock, so no
    timeout inside this process could fire.
    """
    if not os.path.exists(os.path.join(db_path, SQLITE_NAME)):
        return True  # nothing stored yet
    proc = subprocess.Popen([sys.executable, "-c", probe, db_path],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        return proc.wait(timeout=timeout) == 0
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        proc.wait()
        return False


def set_aside_store(db_path: str, now: datetime.datetime | None = None) -> str | None:
    """Move the store's files next to it and return their folder, or None if empty.

    Nothing is deleted. The contents move rather than the folder, which can be
    a mounted volume and holds the lock file. SQLite goes first: if another
    program has it open, Windows refuses and nothing has moved yet.
    """
    names = [n for n in os.listdir(db_path) if n != LOCK_NAME] if os.path.isdir(db_path) else []
    if not names:
        return None
    stamp = (now or datetime.datetime.now()).strftime("%Y%m%d-%H%M%S")
    target = f"{os.path.normpath(db_path)}.damaged-{stamp}"
    os.makedirs(target)
    for name in sorted(names, key=lambda n: n != SQLITE_NAME):
        shutil.move(os.path.join(db_path, name), os.path.join(target, name))
    return target
