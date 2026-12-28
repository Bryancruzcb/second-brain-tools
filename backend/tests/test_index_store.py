"""The guards that keep two processes from corrupting the Chroma store.

These use real processes and a real store: the damage only happens across
processes, and Chroma raises nothing when it does.
"""
import datetime
import importlib.util
import os
import subprocess
import sys

import pytest

import index_store
from tests.fakes import BagOfWordsEmbedder

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE_VAULT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "vault")

HOLD_LOCK = (
    "import sys, time; sys.path.insert(0, sys.argv[1]); import index_store\n"
    "with index_store.index_writer_lock(sys.argv[2], timeout=0):\n"
    "    print('held', flush=True); time.sleep(60)\n"
)

# The indexer's own pattern: drop a file's chunks, then add them again.
CHURN = (
    "import sys, random; sys.path.insert(0, sys.argv[1]); import chromadb, index_store\n"
    "path, tag = sys.argv[2], int(sys.argv[3]); rnd = random.Random(tag)\n"
    "with index_store.index_writer_lock(path, timeout=90):\n"
    "    col = chromadb.PersistentClient(path=path).get_or_create_collection('second_brain')\n"
    "    for k in range(24):\n"
    "        ids = [f'id{((k * 7 + tag) % 6) * 100 + i}' for i in range(100)]\n"
    "        col.delete(ids=ids)\n"
    "        col.upsert(ids=ids, documents=ids, embeddings=[[rnd.random() for _ in range(8)] for _ in ids])\n"
)

# Every stored id must still be reachable through the graph and deletable.
VERIFY = (
    "import sys, chromadb\n"
    "col = chromadb.PersistentClient(path=sys.argv[1]).get_collection('second_brain')\n"
    "stored = col.get(include=['embeddings'])\n"
    "assert len(stored['ids']) == 600, len(stored['ids'])\n"
    "hits = col.query(query_embeddings=stored['embeddings'], n_results=1)['ids']\n"
    "assert [h[0] for h in hits] == stored['ids']\n"
    "col.delete(ids=stored['ids']); assert col.count() == 0\n"
)


def _start(code, *args):
    return subprocess.Popen([sys.executable, "-c", code, BACKEND, *args], stdout=subprocess.PIPE, text=True)


def test_second_writer_is_refused_and_a_killed_writer_frees_the_lock(tmp_path):
    db = str(tmp_path / "db")
    holder = _start(HOLD_LOCK, db)
    try:
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(index_store.IndexBusyError):
            with index_store.index_writer_lock(db, timeout=0):
                pass
    finally:
        index_store._kill_tree(holder)
        holder.wait()
    with index_store.index_writer_lock(db, timeout=10):
        pass


def test_overlapping_writers_leave_a_healthy_store(tmp_path):
    db = str(tmp_path / "db")
    writers = [_start(CHURN, db, str(tag)) for tag in (1, 2)]
    assert [w.wait(timeout=120) for w in writers] == [0, 0]
    assert index_store.store_responds(db, timeout=60, probe=VERIFY)


def test_a_frozen_store_is_reported_not_waited_on(tmp_path):
    (tmp_path / index_store.SQLITE_NAME).write_bytes(b"")
    assert index_store.store_responds(str(tmp_path), timeout=2, probe="import time; time.sleep(60)") is False
    assert index_store.store_responds(str(tmp_path), timeout=30, probe="raise SystemExit(3)") is False


def test_an_empty_folder_counts_as_responding(tmp_path):
    assert index_store.store_responds(str(tmp_path), timeout=1, probe="raise SystemExit(3)") is True


def test_set_aside_keeps_every_file(tmp_path):
    db = tmp_path / "chroma_db"
    (db / "segment").mkdir(parents=True)
    (db / "segment" / "data.bin").write_bytes(b"graph")
    (db / index_store.SQLITE_NAME).write_bytes(b"rows")
    (db / index_store.LOCK_NAME).write_bytes(b"")
    moved = index_store.set_aside_store(str(db), now=datetime.datetime(2026, 12, 28, 12, 0, 0))
    assert moved == str(tmp_path / "chroma_db.damaged-20261228-120000")
    assert sorted(os.listdir(moved)) == [index_store.SQLITE_NAME, "segment"]
    assert os.listdir(db) == [index_store.LOCK_NAME]
    assert index_store.set_aside_store(str(db)) is None


@pytest.fixture()
def cli(monkeypatch, tmp_path):
    path = os.path.join(BACKEND, "scripts", "rebuild_rag_index.py")
    spec = importlib.util.spec_from_file_location("rebuild_rag_index", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "SentenceTransformer", lambda name: BagOfWordsEmbedder())
    monkeypatch.setattr(module, "_notify_backend_lexical_refresh", lambda: None)
    monkeypatch.setenv("OBSIDIAN_VAULT_PATH", FIXTURE_VAULT)
    monkeypatch.setenv("CHROMA_DB_PATH", str(tmp_path / "chroma_db"))
    return lambda *args: (monkeypatch.setattr(sys, "argv", ["rebuild_rag_index.py", *args]), module.main())


def test_cli_stops_with_instructions_when_the_store_is_frozen(cli, monkeypatch, capsys):
    monkeypatch.setattr(index_store, "store_responds", lambda db_path: False)
    with pytest.raises(SystemExit) as stopped:
        cli()
    assert stopped.value.code == 1
    assert "--repair" in capsys.readouterr().out


def test_cli_repair_rebuilds_beside_the_old_store(cli, tmp_path, capsys):
    old = tmp_path / "chroma_db"
    old.mkdir()
    (old / index_store.SQLITE_NAME).write_bytes(b"damaged")
    cli("--repair")
    assert "RAG index updated successfully!" in capsys.readouterr().out
    kept = [p for p in tmp_path.iterdir() if ".damaged-" in p.name]
    assert (kept[0] / index_store.SQLITE_NAME).read_bytes() == b"damaged"
    assert index_store.store_responds(str(old), timeout=60)
