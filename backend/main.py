import hashlib
import os
import re
import subprocess
import json
import logging
import time
import random
import sqlite3
import threading
from pathlib import Path
from contextlib import asynccontextmanager
import asyncio
from typing import List, Dict, Any, Iterator, Optional
import numpy as np
from sklearn.cluster import KMeans
from fastapi import FastAPI, HTTPException, BackgroundTasks, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from dotenv import load_dotenv
import chromadb
from chromadb.api.shared_system_client import SharedSystemClient
from chromadb.errors import InternalError as ChromaInternalError
from sentence_transformers import SentenceTransformer
import httpx
from prometheus_fastapi_instrumentator import Instrumentator
from prometheus_fastapi_instrumentator import metrics as http_metrics

import ask_cache
import config
import index_store
import indexer
import logging_setup
import metrics
import health_hygiene
import lexical
import retrieval
import ask_history

# Configure logging
logging_setup.configure()
logger = logging.getLogger("second-brain-backend")

load_dotenv()



# Global variables to load models/database on startup
model = None
chroma_collection = None
lexical_index = None
cross_encoder = None
# The client that owns chroma_collection, kept so a reopen can close it first.
chroma_client = None
# Write stamp of the on-disk store when this process (re)opened it. None until a
# real store is opened, so tests that inject fake collections never reopen.
_chroma_stamp_seen = None
_chroma_generation = 0  # bumps on every reopen; lets a retry tell "already healed"
_chroma_last_reopen = float("-inf")  # time.monotonic() of the last reopen
_chroma_lock = threading.Lock()
_ingesting = False  # this process is writing the store itself; its view is current
# The metrics path keeps its own copy of the write stamp. Advancing
# _chroma_stamp_seen from here would tell ensure_chroma_fresh that this
# process had already seen an external write, and the stale view PR #25
# fixed would come back — for a gauge.
_index_stamp_metric = None
_index_changed_at = time.time()
_collection_chunks_last = 0.0
REOPEN_COOLDOWN_S = 15.0

# Cache configuration
CACHE_FILE = "health_cache.json"
health_cache = {
    "total_notes": 0,
    "total_links": 0,
    "avg_links_per_note": 0.0,
    "broken_links": [],
    "orphaned_notes": [],
    "tagless_notes": [],
    "nodes": [],
    "edges": []
}
is_scanning = False
last_scan_time = 0.0
_scan_lock = threading.Lock()
# index_freshness() result, keyed by the Chroma write stamp it was read under.
_freshness_cache: Dict[str, Any] = {"stamp": None, "value": None}

def _load_fast_sync():
    """Load ChromaDB and Cache on startup."""
    global chroma_client, chroma_collection, _chroma_stamp_seen, health_cache, last_scan_time

    # 1. Load cache if it exists on disk
    if os.path.exists(CACHE_FILE):
        try:
            logger.info("Loading health cache from disk...")
            with open(CACHE_FILE, "r") as f:
                health_cache = json.load(f)
            last_scan_time = os.path.getmtime(CACHE_FILE)
            logger.info("Health cache loaded successfully.")
        except Exception as e:
            logger.error(f"Failed to load health cache from disk: {e}")

    # 2. Initialize ChromaDB client
    db_path = config.get_chroma_path()
    logger.info(f"Connecting to ChromaDB at {db_path}...")
    try:
        chroma_client, chroma_collection = _open_chroma(db_path)
        _chroma_stamp_seen = _chroma_write_stamp(db_path)
        logger.info("ChromaDB collection 'second_brain' loaded successfully.")
        # Provenance check: stored vectors only mean anything against the model
        # that produced them. Loud on mismatch, but keep serving — the operator
        # decides whether degraded search beats no backend at all.
        stamped_model = (chroma_collection.metadata or {}).get("embedding_model")
        configured_model = config.get_embedding_model()
        if stamped_model and stamped_model != configured_model:
            logger.error(
                "Embedding model mismatch: index stamped %r but EMBEDDING_MODEL is %r — "
                "vector search will return garbage until scripts/rebuild_rag_index.py --full is run.",
                stamped_model, configured_model,
            )
        elif not stamped_model:
            logger.warning(
                "Index has no embedding-model stamp; run scripts/rebuild_rag_index.py --full to stamp it."
            )
    except Exception as e:
        logger.error(f"Failed to load ChromaDB collection: {e}")

def _chroma_write_stamp(db_path=None):
    """Fingerprint of the on-disk store that moves whenever ANY process writes it.

    Chroma keeps a per-segment high-water mark in sqlite (table max_seq_id).
    The metadata segment's value advances on every add/upsert/delete and stays
    put across a plain open — unlike the file's mtime, which a bare open bumps.
    None when the store (or the table) isn't there yet.
    """
    sqlite_path = Path(db_path or config.get_chroma_path()) / "chroma.sqlite3"
    if not sqlite_path.exists():
        return None
    try:
        # Short timeout: while an external writer holds the file exclusively,
        # skip the check (the retry path still covers a stale view) instead
        # of parking the request thread.
        con = sqlite3.connect(f"{sqlite_path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.5)
        try:
            rows = con.execute(
                "SELECT segment_id, seq_id FROM max_seq_id ORDER BY segment_id"
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error as e:
        logger.warning("Could not read the Chroma write stamp: %s", e)
        return None
    return tuple(rows)


def _open_chroma(db_path):
    """A client plus the collection, read from disk right now."""
    client = chromadb.PersistentClient(path=db_path)
    # get_or_create so a fresh machine (no collection yet) doesn't leave
    # chroma_collection stuck at None forever.
    return client, client.get_or_create_collection("second_brain")


def _close_chroma(client):
    """Stop the client's process-local System so the next open really reads disk.

    chromadb caches one System per path; unless that entry is stopped and
    dropped, a new PersistentClient() hands back the same stale in-memory HNSW
    index (verified: get_collection() and a second PersistentClient() both
    stayed stale, only close + reopen recovered).
    """
    try:
        client.close()
    except Exception as e:  # already stopped, or a chromadb without close()
        logger.warning("Chroma client close failed (%s); dropping the system cache instead.", e)
    SharedSystemClient.clear_system_cache()


def reopen_chroma(reason, expected_stamp=None, expected_generation=None):
    """Swap this process's Chroma view for what is on disk, then rebuild BM25.

    PersistentClient is process-local: the HNSW index lives in memory and never
    hears about writes from another process (the nightly indexer, a manual
    scripts/rebuild_rag_index.py). After such a write, where-filtered queries
    die with "Error finding id" (sqlite holds rows the old index can't map)
    while unfiltered ones silently serve deleted chunks and miss new notes.
    Reproduced 2026-09-10 against a copy of the live index.

    expected_stamp / expected_generation make the call idempotent under
    concurrency: both are compared under the lock, so a second thread that
    saw the same stale view skips instead of stopping the store the first
    thread just opened. Declined while this process is ingesting (its own
    client is current, and stopping the System under index_vault would fail
    every remaining batch). Returns True when the store was reopened.
    """
    global chroma_client, chroma_collection, _chroma_stamp_seen, _chroma_generation, _chroma_last_reopen
    with _chroma_lock:
        if expected_stamp is not None and _chroma_stamp_seen != expected_stamp:
            return False
        if expected_generation is not None and _chroma_generation != expected_generation:
            return False
        if _ingesting:
            logger.warning("Not reopening Chroma store (%s): ingestion in progress.", reason)
            return False
        db_path = config.get_chroma_path()
        logger.warning("Reopening Chroma store at %s: %s", db_path, reason)
        old_client = chroma_client
        chroma_client = None
        if old_client is not None:
            _close_chroma(old_client)
        _chroma_last_reopen = time.monotonic()
        try:
            chroma_client, chroma_collection = _open_chroma(db_path)
        except Exception as e:
            # No usable handle: serve 503s until the next request or refresh
            # retries the open (ensure_chroma_fresh does, after the cooldown).
            # The stamp stays so the store still counts as tracked.
            chroma_collection = None
            logger.error("Failed to reopen ChromaDB collection: %s", e)
            return False
        _chroma_stamp_seen = _chroma_write_stamp(db_path)
        _chroma_generation += 1
    _build_lexical_index()
    return True


def ensure_chroma_fresh():
    """Reopen the store if another process wrote to it since we last opened it.

    One read-only sqlite SELECT per call. Skipped while this process is
    ingesting (its own client sees its own writes), when no real store was
    opened (tests inject fake collections), and within REOPEN_COOLDOWN_S of
    the last reopen so a long external index run doesn't reload the index on
    every request. Also retries the open after a failed reopen. Returns True
    when it reopened.
    """
    seen = _chroma_stamp_seen
    if seen is None or _ingesting:
        return False
    if time.monotonic() - _chroma_last_reopen < REOPEN_COOLDOWN_S:
        return False
    if chroma_client is None:
        return reopen_chroma("recovering from a failed reopen")
    stamp = _chroma_write_stamp()
    if stamp is None or stamp == seen:
        return False
    return reopen_chroma(f"write stamp moved {seen} -> {stamp}", expected_stamp=seen)


def _index_age_seconds():
    """Seconds since this process last saw the store change on disk.

    Reads the same sqlite write stamp as ensure_chroma_fresh, into
    _index_stamp_metric, so the nightly CronJob's rebuild shows up here on
    the next scrape whether or not a query arrived to notice it.

    Seeded at process start: a pod that has just come up reports a young
    index until it observes a write. A restart is visible on its own, and
    the alternative — the sqlite file's mtime — moves on a plain open, so
    it would report a fresh index for a store nobody has written in days.
    """
    global _index_stamp_metric, _index_changed_at
    stamp = _chroma_write_stamp()
    if stamp is not None and stamp != _index_stamp_metric:
        if _index_stamp_metric is not None:
            _index_changed_at = time.time()
        _index_stamp_metric = stamp
    return time.time() - _index_changed_at


def _collection_chunk_count():
    """Chunks in the live collection, or the last good reading.

    count() goes to sqlite, and a scrape can land while another thread is
    swapping the client out underneath it. A stale number for one scrape
    interval beats a 500 on /metrics, which would read as the whole pod
    being down.
    """
    global _collection_chunks_last
    try:
        if chroma_collection is not None:
            _collection_chunks_last = float(chroma_collection.count())
    except Exception as e:
        logger.warning("Could not read the collection count for /metrics: %s", e)
    return _collection_chunks_last


def _is_stale_store_error(error):
    """Errors that mean 'this process's view of the store is unusable'.

    The Chroma signature for an in-memory index that no longer matches sqlite,
    plus what a query in flight sees when another thread reopened underneath
    it: RustBindingsAPI.stop() is `del self.bindings`, so it dies with an
    AttributeError, not a Chroma error.
    """
    if isinstance(error, ChromaInternalError) or "Error finding id" in str(error):
        return True
    return isinstance(error, AttributeError) and "bindings" in str(error)


@metrics.RETRIEVAL_SECONDS.time()
def retrieve_for_request(query_text, *, scope, **kwargs):
    """retrieval.retrieve_hybrid on the live collection, healing a stale store once.

    Callers run ensure_chroma_fresh() first. If the query still dies with a
    stale-store error (a write landed between the check and the query, the
    cooldown deferred the reopen, or another thread is swapping right now),
    reopen — unless another request already did — wait out any swap in
    progress, and retry exactly once.
    """
    generation = _chroma_generation

    def attempt():
        return retrieval.retrieve_hybrid(
            query_text, model=model, collection=chroma_collection,
            lexical=lexical_index, cross_encoder=cross_encoder, scope=scope, **kwargs,
        )

    try:
        return attempt()
    except Exception as e:
        if not _is_stale_store_error(e):
            raise
        if not reopen_chroma(f"query failed with: {e}", expected_generation=generation):
            logger.warning("Retrying after a concurrent Chroma reopen: %s", e)
        with _chroma_lock:  # a swap another thread started finishes before we retry
            pass
        return attempt()


def _load_model_background():
    """Load sentence transformer in background thread."""
    global model
    name = config.get_embedding_model()
    logger.info("Loading Sentence Transformer model (%s) in background...", name)
    try:
        model = SentenceTransformer(name)
        logger.info("Sentence Transformer model loaded successfully in background.")
    except Exception as e:
        logger.error(f"Failed to load Sentence Transformer model: {e}")

def _build_lexical_index():
    """(Re)build the BM25 index; called from a startup thread and again
    synchronously after each ingestion. On failure the previous index (or
    vector-only, if none was ever built) keeps serving."""
    global lexical_index
    if chroma_collection is None:
        logger.warning("Skipping BM25 build: Chroma collection not initialized.")
        return
    try:
        lexical_index = lexical.LexicalIndex.build(chroma_collection)
        logger.info("BM25 lexical index built over %d chunks.", len(lexical_index))
    except Exception as e:
        logger.error(f"Failed to build BM25 index (hybrid degrades to vector-only): {e}")
    finally:
        # Every reopen and every ingestion ends here, so this is the one
        # place the index is known to have changed.
        invalidate_ask_caches()

def _load_reranker_background():
    """Load the cross-encoder reranker; failure or RERANKER_MODEL=off
    serves the fused order instead."""
    global cross_encoder
    name = config.get_reranker_model()
    if config.reranker_disabled(name):
        logger.info("Reranker disabled via RERANKER_MODEL.")
        return
    onnx_file = config.get_reranker_onnx_file()
    logger.info("Loading cross-encoder reranker (%s%s) in background...",
                name, f", ONNX {onnx_file}" if onnx_file else "")
    try:
        cross_encoder = retrieval.load_reranker(name)
        logger.info("Cross-encoder reranker loaded.")
    except Exception as e:
        logger.error(f"Failed to load reranker (serving fused order): {e}")

@asynccontextmanager
async def lifespan(app: FastAPI):
    # uvicorn configures logging while it starts, after this module was
    # imported, so take the uvicorn.access handler away once more.
    logging_setup.configure()
    _load_fast_sync()
    # The indexer usually runs while the backend is down (nightly job), so the
    # refresh call that would rescan never arrives; catch up on startup.
    rescan_health_if_stale("health cache older than the index at startup")
    asyncio.create_task(asyncio.to_thread(_load_model_background))
    asyncio.create_task(asyncio.to_thread(_build_lexical_index))
    asyncio.create_task(asyncio.to_thread(_load_reranker_background))
    yield

app = FastAPI(title="Second Brain Tools API", version="1.0.0", lifespan=lifespan)

# Enable CORS for Next.js frontend on port 3000
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# /metrics for Prometheus. should_group_untemplated keeps a request for an
# unmatched path out of the handler label: without it a 404 for
# /api/note/Some%20Private%20Note would name that note in the scrape output
# and in every alert quoting it. The endpoint is excluded from its own
# histogram, and the two gauges below read their values at scrape time.
Instrumentator(
    should_group_untemplated=True,
    excluded_handlers=["/metrics"],
).add(
    http_metrics.latency(buckets=metrics.LATENCY_BUCKETS),
    http_metrics.requests(),
).instrument(app).expose(app, endpoint="/metrics", include_in_schema=False)

metrics.INDEX_AGE_SECONDS.set_function(_index_age_seconds)
metrics.COLLECTION_CHUNKS.set_function(_collection_chunk_count)


def deny_when_read_only() -> None:
    """Refuse a write route while READ_ONLY is set.

    Guards the routes that change something on disk: the two note writes,
    the clipper, the indexer trigger, and the health scan that rewrites the
    graph cache. Reads stay open, and so do /api/query and /api/cowrite:
    they send text to the answer model and return it without touching the
    vault.

    The check reads the environment per request rather than at import, so a
    test can flip the flag without reloading the module.
    """
    if config.read_only():
        raise HTTPException(
            status_code=403, detail="Read-only deployment: writes are disabled."
        )


def get_vault_path() -> str:
    """Resolve the Obsidian vault consistently across every endpoint."""
    return config.get_vault_path()


def resolve_vault_file(relative_path: str) -> str:
    """Resolve a relative note path without allowing traversal outside the vault."""
    vault_path = get_vault_path()
    full_path = os.path.abspath(os.path.join(vault_path, relative_path))
    if os.path.commonpath([vault_path, full_path]) != vault_path:
        raise HTTPException(status_code=403, detail="Path traversal detected")
    return full_path


def get_indexed_note_text(source: str) -> str:
    """Return locally indexed note text when a cloud file is unavailable."""
    global chroma_collection
    if chroma_collection is None:
        return ""
    try:
        result = chroma_collection.get(
            where={"source": source},
            include=["documents"],
        )
        documents = result.get("documents") or []
        # Preserve chunk order while removing any exact duplicates.
        return "\n\n".join(dict.fromkeys(document for document in documents if document))
    except Exception as error:
        logger.warning("Could not read indexed fallback for %s: %s", source, error)
        return ""


# is_dataless_file now lives in indexer.py (the single shared implementation
# used by both the API endpoints below and the vault indexer).
is_dataless_file = indexer.is_dataless_file


def build_graph_from_chroma() -> Dict[str, Any]:
    """Derive graph nodes and edges from the local ChromaDB index.

    This is the primary graph source — it never touches OneDrive, so it
    always works regardless of cloud-sync timeouts.
    """
    global chroma_collection
    if chroma_collection is None:
        return {'nodes': [], 'edges': [], 'broken_links': [], 'orphaned_notes': [], 'tagless_notes': []}

    try:
        # Fetch all chunks (no query — just get everything)
        results = chroma_collection.get(include=["metadatas", "documents", "embeddings"])
        metadatas = results.get("metadatas") or []
        documents = results.get("documents") or []
        # Newer chromadb returns embeddings as a numpy array, whose truth
        # value is ambiguous — never use `or` / bare `if` on it.
        embeddings = results.get("embeddings")
        if embeddings is None:
            embeddings = []
        elif hasattr(embeddings, "tolist"):
            embeddings = embeddings.tolist()

        # Build unique node map: source_path -> {id, label, tags}
        node_map: Dict[str, Dict] = {}
        # Map title -> source for edge resolution
        title_to_source: Dict[str, str] = {}

        for meta in metadatas:
            source = meta.get("source", "")
            title = meta.get("title", source)
            tags_raw = meta.get("tags", "")
            tags = [t.strip() for t in tags_raw.split(",") if t.strip()] if tags_raw else []

            if source and source not in node_map:
                node_map[source] = {"id": source, "label": title, "tags": tags}
                title_to_source[title.lower()] = source

        # Build edges by scanning chunk text for [[wikilinks]]
        wikilink_pattern = re.compile(r"\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]")
        edge_set: set = set()

        for meta, doc in zip(metadatas, documents):
            source = meta.get("source", "")
            if not source:
                continue
            for match in wikilink_pattern.finditer(doc):
                target_title = match.group(1).strip().lower()
                target_source = title_to_source.get(target_title)
                if target_source and target_source != source:
                    edge = tuple(sorted([source, target_source]))
                    edge_set.add(edge)

        nodes = list(node_map.values())
        
        if embeddings:
            try:
                n_clusters = min(8, len(nodes))
                if n_clusters > 1:
                    emb_array = np.array(embeddings)
                    kmeans = KMeans(n_clusters=n_clusters, random_state=42)
                    labels = kmeans.fit_predict(emb_array)
                    
                    source_to_cluster = {}
                    for idx, meta in enumerate(metadatas):
                        source = meta.get("source", "")
                        if source:
                            source_to_cluster[source] = int(labels[idx])
                            
                    for node in nodes:
                        node["cluster_id"] = source_to_cluster.get(node["id"], 0)
                logger.info(f"Assigned nodes to {n_clusters} clusters.")
            except Exception as e:
                logger.error(f"KMeans clustering failed: {e}")

        explicit_edges = [{"source": e[0], "target": e[1]} for e in edge_set]
        
        ghost_edges = []
        if embeddings:
            try:
                # Query nearest neighbors for all embeddings to find semantic Ghost Links
                nn_results = chroma_collection.query(
                    query_embeddings=embeddings,
                    n_results=4
                )
                
                ghost_edge_set = set()
                for idx, meta in enumerate(metadatas):
                    source = meta.get("source", "")
                    if not source: continue
                    
                    neighbors_meta = nn_results.get('metadatas', [])[idx]
                    distances = nn_results.get('distances', [])[idx]
                    
                    for neighbor_idx, neighbor_meta in enumerate(neighbors_meta):
                        # Filter out matches that aren't semantically close enough
                        dist = distances[neighbor_idx]
                        if dist > 1.2:  # Threshold for semantic similarity
                            continue
                            
                        target_source = neighbor_meta.get("source", "")
                        if target_source and target_source != source:
                            edge = tuple(sorted([source, target_source]))
                            if edge not in edge_set and edge not in ghost_edge_set:
                                ghost_edge_set.add(edge)
                                
                ghost_edges = [{"source": e[0], "target": e[1], "is_ghost": True} for e in ghost_edge_set]
                logger.info(f"Generated {len(ghost_edges)} semantic Ghost Links.")
            except Exception as e:
                logger.error(f"Failed to compute ghost links: {e}")
                
        edges = explicit_edges + ghost_edges

        hygiene = health_hygiene.derive_hygiene_from_chunks(nodes, metadatas, documents)
        logger.info(
            f"ChromaDB graph: {len(nodes)} nodes, {len(edges)} edges; "
            f"broken={len(hygiene['broken_links'])}, "
            f"orphans={len(hygiene['orphaned_notes'])}, "
            f"tagless={len(hygiene['tagless_notes'])}."
        )
        return {"nodes": nodes, "edges": edges, **hygiene}

    except Exception as e:
        logger.error(f"Failed to build graph from ChromaDB: {e}")
        return {'nodes': [], 'edges': [], 'broken_links': [], 'orphaned_notes': [], 'tagless_notes': []}


import shutil

def run_health_scan_sync():
    global health_cache, is_scanning, last_scan_time
    is_scanning = True
    try:
        binary_path = health_hygiene.find_vault_core_binary()

        rust_data = None
        if binary_path:
            logger.info("Running background vault-core health checker (%s)...", binary_path)
            try:
                result = subprocess.run(
                    [binary_path, "--json"],
                    capture_output=True, text=True, timeout=120
                )
                if result.returncode == 0 and result.stdout.strip():
                    rust_data = json.loads(result.stdout)
                    # Only trust Rust output if it actually found notes
                    if rust_data.get("total_notes", 0) == 0:
                        logger.warning("vault-core returned 0 notes — likely OneDrive timeout. Falling back to ChromaDB.")
                        rust_data = None
            except subprocess.TimeoutExpired:
                logger.warning("vault-core timed out. Falling back to ChromaDB.")
            except Exception as e:
                logger.warning(f"vault-core failed: {e}. Falling back to ChromaDB.")
        else:
            logger.warning("vault-core binary not found. Falling back to ChromaDB.")

        # Always build graph from ChromaDB (fast, local, reliable).
        # Chroma path also derives broken/orphan/tagless when vault-core is down.
        graph = build_graph_from_chroma()

        if rust_data:
            # Prefer Rust hygiene lists; always use the ChromaDB graph for viz.
            data = {
                **rust_data,
                **graph,
                "broken_links": rust_data.get("broken_links", graph.get("broken_links", [])),
                "orphaned_notes": rust_data.get("orphaned_notes", graph.get("orphaned_notes", [])),
                "tagless_notes": rust_data.get("tagless_notes", graph.get("tagless_notes", [])),
            }
        else:
            # Full ChromaDB fallback for stats + hygiene (no more hard-coded [])
            chroma_note_count = len(graph["nodes"])
            chroma_edge_count = sum(1 for e in graph["edges"] if not e.get("is_ghost"))
            data = {
                "total_notes": chroma_note_count,
                "total_links": chroma_edge_count,
                "avg_links_per_note": round(chroma_edge_count / chroma_note_count, 2) if chroma_note_count else 0.0,
                "broken_links": graph.get("broken_links", []),
                "orphaned_notes": graph.get("orphaned_notes", []),
                "tagless_notes": graph.get("tagless_notes", []),
                "nodes": graph.get("nodes", []),
                "edges": graph.get("edges", []),
            }

        health_cache = data
        last_scan_time = time.time()

        with open(CACHE_FILE, "w") as f:
            json.dump(data, f)
        logger.info("Health scan complete and cache updated.")

    except Exception as e:
        logger.error(f"Failed during background health scan: {e}")
    finally:
        is_scanning = False

def index_freshness() -> Dict[str, Any]:
    """How current the vector index is, read from the store's own metadata.

    indexed_notes counts distinct sources; newest_note_mtime is the newest
    file mtime among them (what the indexer stamped on each chunk). Cached per
    Chroma write stamp, so polling costs one sqlite SELECT between index runs.
    Never raises: a store that can't be read reports None for both.
    """
    stamp = _chroma_write_stamp() if _chroma_stamp_seen is not None else None
    if stamp is not None and _freshness_cache["stamp"] == stamp and _freshness_cache["value"] is not None:
        return _freshness_cache["value"]
    value: Dict[str, Any] = {"indexed_notes": None, "newest_note_mtime": None}
    collection = chroma_collection
    if collection is not None:
        try:
            metadatas = collection.get(include=["metadatas"]).get("metadatas") or []
            sources, newest = set(), None
            for meta in metadatas:
                if not isinstance(meta, dict):
                    continue
                if meta.get("source"):
                    sources.add(meta["source"])
                mtime = meta.get("mtime")
                if isinstance(mtime, (int, float)) and (newest is None or mtime > newest):
                    newest = float(mtime)
            value = {"indexed_notes": len(sources), "newest_note_mtime": newest}
        except Exception as e:
            logger.warning("Could not read index freshness: %s", e)
    if stamp is not None:
        _freshness_cache["stamp"], _freshness_cache["value"] = stamp, value
    return value


def health_cache_stale(fresh: Optional[Dict[str, Any]] = None) -> bool:
    """Whether the health cache (Map, Recent, Repair) lags the vector index.

    The cache is only rebuilt by a health scan, while the index is rebuilt by
    an out-of-process job, so the two drift apart: in Sept/Oct 2026 the cache
    sat a month behind (320 notes against 900 indexed) and Recent showed
    nothing newer than its last scan. Stale when the note counts differ or the
    index holds a note newer than the last scan.
    """
    fresh = fresh or index_freshness()
    indexed = fresh.get("indexed_notes")
    if not indexed:
        return False
    if len(health_cache.get("nodes") or []) != indexed:
        return True
    newest = fresh.get("newest_note_mtime")
    return newest is not None and newest > (last_scan_time or 0.0)


def freshness_report() -> Dict[str, Any]:
    """The freshness block /api/ready and /api/health expose. Times are epoch seconds."""
    fresh = index_freshness()
    return {
        "indexed_notes": fresh.get("indexed_notes"),
        "newest_indexed_note_mtime": fresh.get("newest_note_mtime"),
        "health_scanned_at": last_scan_time or None,
        "health_notes": len(health_cache.get("nodes") or []),
        "health_stale": health_cache_stale(fresh),
        "is_scanning": is_scanning,
    }


def start_health_scan(reason: str) -> bool:
    """Run run_health_scan_sync on a background thread unless one is running."""
    global is_scanning
    with _scan_lock:
        if is_scanning:
            return False
        is_scanning = True
    logger.info("Starting background health scan: %s", reason)
    threading.Thread(target=run_health_scan_sync, name="health-scan", daemon=True).start()
    return True


def rescan_health_if_stale(reason: str) -> bool:
    """Start a health scan when the cache lags the index. Never raises."""
    try:
        if health_cache_stale():
            return start_health_scan(reason)
    except Exception as e:
        logger.warning("Health staleness check failed: %s", e)
    return False


class QueryRequest(BaseModel):
    query: str
    context_nodes: Optional[List[str]] = None
    scope: Optional[str] = "notes"  # "notes", "chats", "all"
    history: Optional[List[Dict[str, str]]] = None  # prior turns: {role, content}


# History budget: ~12K chars ≈ 3K tokens, which fits the 8K default context
# window alongside 4 retrieved chunks (~2.7K tokens), the system prompt, and
# a 1K-token answer.
MAX_HISTORY_MESSAGES = 6
MAX_HISTORY_MESSAGE_CHARS = 3000
MAX_HISTORY_TOTAL_CHARS = 12000

OLLAMA_CHAT_TIMEOUT_SECONDS = 300
ASK_MAX_TOKENS = 1024

# Ask-path caches; see ask_cache.py. Retrieval results are keyed by query
# and retrieval settings, answers by the exact Ollama request.
retrieval_cache = ask_cache.TTLCache(maxsize=256)
answer_cache = ask_cache.TTLCache(maxsize=128)


def invalidate_ask_caches():
    retrieval_cache.clear()
    answer_cache.clear()


def clean_history(raw) -> List[Dict[str, str]]:
    """Sanitize client-supplied conversation history.

    Keeps only well-formed user/assistant turns, newest-first within the
    char budget, so a hostile or bloated payload can't blow the context
    window or smuggle in system-role messages.
    """
    if not raw:
        return []
    cleaned = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        content = (item.get("content") or "").strip()
        if role not in ("user", "assistant") or not content:
            continue
        cleaned.append({"role": role, "content": content[:MAX_HISTORY_MESSAGE_CHARS]})

    cleaned = cleaned[-MAX_HISTORY_MESSAGES:]

    kept, total = [], 0
    for msg in reversed(cleaned):
        total += len(msg["content"])
        if total > MAX_HISTORY_TOTAL_CHARS:
            break
        kept.append(msg)
    return list(reversed(kept))


def _ollama_chat_body(messages: List[Dict[str, str]], max_tokens: int, stream: bool) -> Dict[str, Any]:
    """Request body for Ollama's native chat API.

    The OpenAI-compatible endpoint cannot set num_ctx, so long prompts were
    silently truncated from the top at Ollama's small default window.
    """
    return {
        "model": config.get_ollama_model(),
        "messages": messages,
        "stream": stream,
        "options": {
            "num_ctx": config.get_ollama_num_ctx(),
            "num_predict": max_tokens,
        },
    }


def ollama_chat(messages: List[Dict[str, str]], max_tokens: int) -> str:
    """One chat completion from Ollama, returned whole."""
    response = httpx.post(
        f"{config.get_ollama_url()}/api/chat",
        json=_ollama_chat_body(messages, max_tokens, stream=False),
        timeout=OLLAMA_CHAT_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return (response.json().get("message") or {}).get("content") or ""


def ollama_chat_stream(messages: List[Dict[str, str]], max_tokens: int) -> Iterator[str]:
    """The same completion as ollama_chat, yielded piece by piece as Ollama emits it."""
    with httpx.stream(
        "POST",
        f"{config.get_ollama_url()}/api/chat",
        json=_ollama_chat_body(messages, max_tokens, stream=True),
        timeout=OLLAMA_CHAT_TIMEOUT_SECONDS,
    ) as response:
        response.raise_for_status()
        for line in response.iter_lines():
            if not line:
                continue
            chunk = json.loads(line)
            if chunk.get("error"):
                raise RuntimeError(chunk["error"])
            text = (chunk.get("message") or {}).get("content") or ""
            if text:
                yield text
            if chunk.get("done"):
                return


def _answer_cache_key(messages: List[Dict[str, str]]) -> str:
    """Digest of the exact non-streamed Ollama request: model, options and prompt."""
    body = _ollama_chat_body(messages, ASK_MAX_TOKENS, stream=False)
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode("utf-8")).hexdigest()


def cached_retrieve(query_text, *, scope, **kwargs):
    """retrieve_for_request behind the retrieval cache.

    The key holds every setting retrieve_hybrid reads per call. The entry
    holds the components that produced it, so a reloaded model or reranker,
    a rebuilt BM25 index or a reopened store is a miss even before
    invalidate_ask_caches runs. Hits stay out of RETRIEVAL_SECONDS.

    The recency boost makes ranking depend on the clock, so the key also
    carries the recency settings and the current UTC day: a cached ranking
    never outlives the day it was computed on (the TTL bounds it further).
    """
    key = (
        query_text, scope, tuple(sorted(kwargs.items())),
        config.get_max_chunks_per_note(), config.query_rewrite_enabled(),
        config.notes_chat_guard_enabled(), config.sibling_disambig_enabled(),
        config.get_query_prefix(),
        config.get_recency_weight(), config.get_recency_half_life_days(),
        config.get_recency_intent_weight(), config.get_recency_intent_half_life_days(),
        config.get_recency_intent_pool(), int(time.time() // 86400),
    )
    hit = retrieval_cache.get(key)
    if hit is not None:
        components, candidates = hit
        if all(a is b for a, b in zip(components, (model, chroma_collection, lexical_index, cross_encoder))):
            return list(candidates)
    candidates = retrieve_for_request(query_text, scope=scope, **kwargs)
    # Read after the call: a stale-store retry inside it may have reopened.
    retrieval_cache.put(key, ((model, chroma_collection, lexical_index, cross_encoder), candidates))
    return list(candidates)


class QueryResponse(BaseModel):
    answer: str
    sources: List[Dict[str, Any]]
    api_configured: bool

@app.get("/api/health")
def get_health():
    global health_cache, is_scanning, last_scan_time
    return {
        "data": health_cache,
        "is_scanning": is_scanning,
        "last_scan_time": last_scan_time,
        "freshness": freshness_report(),
    }

@app.get("/api/ready")
def get_ready(strict: bool = False):
    """Which retrieval components have finished loading.

    /api/health answers 200 from a cached blob the instant the process starts,
    so it cannot tell a warm backend from one still loading models. That gap
    matters because retrieval degrades *silently*: retrieve_hybrid falls back
    to vector-only with no rerank when lexical_index or cross_encoder is still
    None, which is the configuration that measured 70% hit-rate, not 80%. A
    caller sees plausible results at the wrong quality and no error.

    The frontend polls /api/health and is unaffected. Anything that is not the
    frontend -- the MCP server, a container smoke test, a load balancer --
    should gate on this instead.
    """
    global model, chroma_collection, lexical_index, cross_encoder
    components = {
        "embedding_model": model is not None,
        "chroma_collection": chroma_collection is not None,
        "lexical_index": lexical_index is not None,
        # A disabled reranker is a deliberate configuration, not a cold start.
        "reranker": cross_encoder is not None
        or config.reranker_disabled(config.get_reranker_model()),
    }
    ready = all(components.values())
    # Loaded is not the same as able to serve. A pod on a fresh volume opens
    # an empty collection, loads every model, and then answers each query with
    # nothing and no error; staging did exactly that before its first index
    # build. Only the probe refuses it: the frontend and the MCP server treat
    # ready=false as "still loading", which an empty vault is not.
    populated = _index_populated()
    if strict and not populated:
        # This handle can stay blind to another process's writes (the stale
        # view PR #25 fixed for queries), and nothing else would reopen it on
        # a fresh node: a pod that isn't Ready has no Service endpoints, so the
        # indexer's refresh call at the end of its run can't reach it. So the
        # probe reopens the store itself while the index looks empty.
        ensure_chroma_fresh()
        populated = _index_populated()
    if strict and not (ready and populated):
        # The probe contract. Kubernetes reads the status line and ignores
        # the body, so a readiness probe on the default 200 would route
        # traffic to a pod that is still loading and would answer it with
        # vector-only results at the 70% hit-rate this endpoint exists to
        # warn about. Only ?strict=1 gets the 503: the frontend and the MCP
        # server read the component map out of a 200 and say which part is
        # still cold, which is a better message than an HTTP error.
        raise HTTPException(
            status_code=503,
            detail={"ready": False, "index_populated": populated, "components": components},
        )
    return {
        "ready": ready,
        "index_populated": populated,
        "components": components,
        "freshness": freshness_report(),
    }


def _index_populated() -> bool:
    """Whether the open collection holds any chunks at all.

    count() is a single SQL count in Chroma, cheap enough for a probe every
    15 seconds. A store being rewritten by the indexer can make it raise;
    that reads as not populated for one probe, which only delays readiness.
    """
    if chroma_collection is None:
        return False
    try:
        return chroma_collection.count() > 0
    except Exception:
        return False

@app.post("/api/health/scan", dependencies=[Depends(deny_when_read_only)])
def trigger_scan(background_tasks: BackgroundTasks):
    global is_scanning
    if is_scanning:
        return {"status": "scanning", "message": "A scan is already in progress."}
    
    background_tasks.add_task(run_health_scan_sync)
    return {"status": "started", "message": "Scan started in background."}

def run_ingestion_sync():
    if not chroma_collection or not model:
        logger.error("Cannot ingest: db or model not loaded yet.")
        return

    try:
        with index_store.index_writer_lock(config.get_chroma_path(), timeout=0):
            _ingest_holding_lock()
    except index_store.IndexBusyError as e:
        logger.warning("Vector ingestion skipped: %s", e)


def _ingest_holding_lock():
    global _ingesting, _chroma_stamp_seen
    # Writing from a view older than the store would persist our old HNSW
    # graph over the other process's work, so catch up first.
    seen = _chroma_stamp_seen
    if seen is not None and _chroma_write_stamp() != seen:
        reopen_chroma("catching up before ingestion", expected_stamp=seen)
        if chroma_collection is None or _chroma_stamp_seen == seen:
            logger.error("Vector ingestion skipped: could not reload the index first.")
            return

    logger.info("Starting vector ingestion (incremental)...")
    _ingesting = True
    try:
        summary = indexer.index_vault(chroma_collection, model, incremental=True, log=logger.info)
    finally:
        _ingesting = False
        # Our own client saw these writes; move the stamp so the next query
        # doesn't reopen a view that is already current.
        if _chroma_stamp_seen is not None:
            _chroma_stamp_seen = _chroma_write_stamp()
    if summary.get("aborted"):
        # Nothing was written, so the BM25 snapshot is still current; the only
        # thing left to do is make the refusal impossible to miss in the log.
        logger.error("Vector ingestion aborted: %s", summary["aborted"])
        return
    if summary.get("batches_failed"):
        logger.error(
            "%d embedding batch(es) FAILED during ingestion — the index is incomplete; "
            "those chunks are missing from search until the next successful run.",
            summary["batches_failed"],
        )
    logger.info(
        f"Vector ingestion complete! {summary['files_scanned']} scanned, "
        f"{summary['files_reindexed']} reindexed, {summary['files_skipped']} skipped, "
        f"{summary['files_pruned']} pruned, {summary['chunks_written']} chunks written."
    )
    # The BM25 index is a snapshot of the collection: rebuild it or the
    # keyword leg keeps answering from the pre-ingestion corpus.
    _build_lexical_index()


@app.post("/api/index", dependencies=[Depends(deny_when_read_only)])
def trigger_index(background_tasks: BackgroundTasks):
    background_tasks.add_task(run_ingestion_sync)
    return {"status": "started", "message": "Vector indexing started in background."}


@app.post("/api/lexical/refresh")
def refresh_lexical():
    """Reload the store from disk and rebuild the in-memory BM25 index.

    Out-of-process indexers (scripts/rebuild_rag_index.py, the nightly
    auto_archive) write Chroma without touching this process; they call this
    afterward. Queries also self-heal through ensure_chroma_fresh(), so this
    mainly gets both legs current before the next request arrives.
    """
    # "Tracked" = this process opened a real store at some point (a client, or
    # a stamp left behind by a failed reopen). Anything else is an injected
    # collection with nothing to reopen.
    tracked = chroma_client is not None or _chroma_stamp_seen is not None
    if chroma_collection is None and not tracked:
        raise HTTPException(status_code=503, detail="Chroma collection is not initialized.")
    if tracked:
        reopened = reopen_chroma("refresh requested")  # rebuilds BM25 as well
        if chroma_collection is None:
            raise HTTPException(status_code=503, detail="Chroma store could not be reopened.")
    else:
        _build_lexical_index()
        reopened = False
    size = len(lexical_index) if lexical_index is not None else 0
    # Map, Recent and Repair read the health cache, not the store; rebuild it
    # too or they keep showing the vault as of the last manual scan.
    health_scan = rescan_health_if_stale("index changed on disk (refresh requested)")
    return {"status": "ok", "chunks": size, "reopened": reopened, "health_scan_started": health_scan}



@app.get("/api/graph")
def get_graph():
    global health_cache
    nodes = health_cache.get("nodes", [])
    edges = health_cache.get("edges", [])
    # If no cached graph yet, build on-demand from ChromaDB
    if not nodes:
        graph = build_graph_from_chroma()
        nodes = graph["nodes"]
        edges = graph["edges"]
    return {"nodes": nodes, "edges": edges}

def _ask_query_text(request: QueryRequest) -> str:
    """The trimmed question, once the engine can serve it; 503/400 otherwise."""
    ensure_chroma_fresh()  # picks up another process's writes; retries a failed reopen
    if model is None or chroma_collection is None:
        raise HTTPException(status_code=503, detail="Vector search engine or embedding model is not initialized.")

    query_text = request.query.strip()
    if not query_text:
        raise HTTPException(status_code=400, detail="Query text cannot be empty.")
    return query_text


def _prepare_ask(request: QueryRequest, query_text: str):
    """Retrieve context for an Ask and build the chat messages.

    Returns (sources, messages): the sources list the client shows and the
    messages Ollama answers from.
    """
    history = clean_history(request.history)

    # 1. Embed the retrieval text. Follow-ups like "expand on that" carry
    # no topic words themselves, so fold the last couple of user turns
    # into the embedding to keep retrieval anchored to the conversation.
    recent_user_turns = [m["content"] for m in history if m["role"] == "user"][-2:]
    retrieval_text = "\n".join(recent_user_turns + [query_text])

    # 2. Retrieve context chunks
    if request.context_nodes and len(request.context_nodes) > 0:
        # Specifically requested nodes bypass search entirely.
        raw = chroma_collection.get(where={"source": {"$in": request.context_nodes}})
        candidates = [
            {
                "source": (meta or {}).get("source", ""),
                "title": (meta or {}).get("title", "Untitled Note"),
                "chunk": doc,
                "distance": 0.0,
            }
            for doc, meta in zip(raw.get("documents") or [], raw.get("metadatas") or [])
        ]
    else:
        candidates = cached_retrieve(retrieval_text, scope=request.scope or "notes")

    # 3. Format context source items
    sources = []
    context_chunks = []
    for c in candidates:
        sources.append({
            "title": c["title"],
            "source": c["source"],
            "snippet": c["chunk"][:400] + "..." if len(c["chunk"]) > 400 else c["chunk"],
            # A lexical-only fused candidate carries "score", not "distance".
            "distance": c.get("distance", 0.0),
        })
        context_chunks.append(f"From Note: {c['title']}\nContent: {c['chunk']}")

    # 4. Generate prompt context
    context_str = "\n\n".join(context_chunks)

    system_prompt = (
        "You are an expert Second Brain Personal AI Assistant. "
        "Answer the user's question using ONLY the provided Markdown note snippets and the conversation so far as context. "
        "If the context doesn't contain the answer, explain that you couldn't find sufficient information in their notes "
        "but supply whatever relevant details are in the context. "
        "Always cite the source notes by name (e.g., 'According to your notes on [Note Name]...') in a professional, senior portfolio-grade format."
    )

    # 5. Carry the conversation so far into the local Ollama call
    messages = (
        [{"role": "system", "content": system_prompt}]
        + history
        + [{"role": "user", "content": f"Context snippets:\n{context_str}\n\nQuestion: {query_text}"}]
    )
    logger.info(
        "Ask prepared for local %s via Ollama (%d history turns, %d sources).",
        config.get_ollama_model(), len(history), len(sources),
    )
    return sources, messages


@app.post("/api/query", response_model=QueryResponse)
def run_query(request: QueryRequest):
    query_text = _ask_query_text(request)
    try:
        sources, messages = _prepare_ask(request, query_text)
        key = _answer_cache_key(messages)
        answer_text = answer_cache.get(key)
        if answer_text is None:
            answer_text = ollama_chat(messages, max_tokens=ASK_MAX_TOKENS)
            if answer_text:
                answer_cache.put(key, answer_text)

        # Emoji/ANSI print here crashed the endpoint on Windows (cp1252
        # stdout raises UnicodeEncodeError inside the handler -> 500).
        logger.info("Model response generated (%d chars, %d sources).", len(answer_text), len(sources))

        _record_ask(request, query_text, answer_text, sources)
        return QueryResponse(answer=answer_text, sources=sources, api_configured=True)

    except Exception as e:
        logger.error(f"RAG search query failure: {e}")
        raise HTTPException(status_code=500, detail=str(e))


def _record_ask(request: QueryRequest, query_text: str, answer_text: str, sources) -> None:
    """Save an answered Ask to history, cache hit or not, for both Ask endpoints."""
    ask_history.record(query_text, answer_text, sources, scope=request.scope or "notes",
                       context_nodes=request.context_nodes)


def _ndjson(event: Dict[str, Any]) -> str:
    return json.dumps(event) + "\n"


@app.post("/api/query/stream")
def run_query_stream(request: QueryRequest):
    """/api/query as newline-delimited JSON: the sources first, then the answer as it is generated.

    Events, one JSON object per line:
      {"type": "sources", "sources": [...], "api_configured": true}  always first
      {"type": "token", "text": "..."}                              zero or more
      {"type": "done"}                                              the answer is complete
      {"type": "error", "detail": "..."}                            generation failed

    Same request body as /api/query. Errors before the stream starts (engine
    not ready, empty query, retrieval failure) keep their HTTP status codes;
    once the sources line is out, a generation failure can only arrive as an
    error event.
    """
    query_text = _ask_query_text(request)
    try:
        sources, messages = _prepare_ask(request, query_text)
    except Exception as e:
        logger.error(f"RAG search query failure: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    key = _answer_cache_key(messages)

    def events():
        yield _ndjson({"type": "sources", "sources": sources, "api_configured": True})
        answer_text = answer_cache.get(key)
        if answer_text is not None:
            yield _ndjson({"type": "token", "text": answer_text})
        else:
            parts = []
            try:
                for text in ollama_chat_stream(messages, max_tokens=ASK_MAX_TOKENS):
                    parts.append(text)
                    yield _ndjson({"type": "token", "text": text})
            except Exception as e:
                logger.error(f"Streamed answer failure: {e}")
                yield _ndjson({"type": "error", "detail": str(e)})
                return
            answer_text = "".join(parts)
            if answer_text:
                answer_cache.put(key, answer_text)
        logger.info("Model response streamed (%d chars, %d sources).", len(answer_text), len(sources))
        _record_ask(request, query_text, answer_text, sources)
        yield _ndjson({"type": "done"})

    return StreamingResponse(
        events(), media_type="application/x-ndjson", headers={"Cache-Control": "no-cache"}
    )

class CreateNoteRequest(BaseModel):
    title: str
    content: str = ""

@app.post("/api/note/create", dependencies=[Depends(deny_when_read_only)])
def create_new_note(request: CreateNoteRequest):
    """Create a root-level Markdown note.

    This static route must stay above the dynamic /api/note/{title} POST route so
    FastAPI does not interpret the word "create" as a note title.
    """
    home_dir = os.path.expanduser("~")
    vault_path = os.environ.get("OBSIDIAN_VAULT_PATH") or os.path.join(home_dir, "OneDrive/Documents/Obsidian Vault")
    if not os.path.exists(vault_path):
        vault_path = os.path.join(home_dir, "Library/CloudStorage/OneDrive-Personal/Documents/Obsidian Vault")

    safe_title = "".join(c for c in request.title if c.isalnum() or c in " -_").strip()
    if not safe_title:
        safe_title = "Untitled Note"

    target_path = os.path.join(vault_path, f"{safe_title}.md")

    if not os.path.abspath(target_path).startswith(os.path.abspath(vault_path)):
        raise HTTPException(status_code=403, detail="Path traversal detected")

    if os.path.exists(target_path):
        raise HTTPException(status_code=409, detail="A note with that title already exists")

    content = request.content or f"# {request.title}\n\n"
    try:
        with open(target_path, "w", encoding="utf-8") as f:
            f.write(content)
        return {"status": "success", "title": safe_title}
    except Exception as e:
        logger.error(f"Create note failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/note/{note_ref:path}")
def get_note_content(note_ref: str):
    global health_cache
    nodes = health_cache.get("nodes", [])
    normalized_ref = note_ref.lower()
    node = next(
        (
            n for n in nodes
            if n.get("id", "").lower() == normalized_ref
            or n.get("label", "").lower() == normalized_ref
        ),
        None,
    )

    if not node:
        raise HTTPException(status_code=404, detail="Note not found")

    rel_path = node["id"]
    full_path = resolve_vault_file(rel_path)
        
    if not os.path.exists(full_path):
        raise HTTPException(status_code=404, detail="Note file not found at expected path")

    if is_dataless_file(full_path):
        indexed_content = get_indexed_note_text(rel_path)
        if indexed_content:
            return {
                "title": node["label"],
                "content": indexed_content,
                "read_only_fallback": True,
            }

    try:
        with open(full_path, "r", encoding="utf-8") as file_obj:
            return {"title": node["label"], "content": file_obj.read()}
    except OSError as error:
        indexed_content = get_indexed_note_text(rel_path)
        if indexed_content:
            return {
                "title": node["label"],
                "content": indexed_content,
                "read_only_fallback": True,
            }
        raise HTTPException(status_code=500, detail=str(error))

class NoteSaveRequest(BaseModel):
    content: str

@app.post("/api/note/{note_ref:path}", dependencies=[Depends(deny_when_read_only)])
def save_note_content(note_ref: str, request: NoteSaveRequest):
    global health_cache
    nodes = health_cache.get("nodes", [])
    normalized_ref = note_ref.lower()
    node = next(
        (
            n for n in nodes
            if n.get("id", "").lower() == normalized_ref
            or n.get("label", "").lower() == normalized_ref
        ),
        None,
    )

    if node:
        target_path = resolve_vault_file(node["id"])
    else:
        # Create at root if doesn't exist. Sanitize title first.
        safe_title = os.path.splitext(os.path.basename(note_ref))[0]
        target_path = resolve_vault_file(f"{safe_title}.md")
        
    try:
        with open(target_path, "w", encoding="utf-8") as file_obj:
            file_obj.write(request.content)
        return {"status": "success", "message": "Note saved"}
    except Exception as e:
        logger.error(f"Failed to save note: {e}")
        raise HTTPException(status_code=500, detail=str(e))

class CowriteRequest(BaseModel):
    content: str
    
@app.post("/api/cowrite")
def run_cowrite(request: CowriteRequest):
    prompt = (
        "You are an AI co-writer. Continue the following markdown text naturally. "
        "Provide ONLY the continuation text, do NOT repeat the provided text, and do not include conversational filler.\n\n"
        f"{request.content[-2000:]}"
    )
    try:
        completion = ollama_chat([{"role": "user", "content": prompt}], max_tokens=256)
        return {"completion": completion}
    except Exception as e:
        logger.error(f"Co-write failure: {e}")
        raise HTTPException(status_code=500, detail=str(e))

class ClipRequest(BaseModel):
    title: str
    content: str
    url: str

@app.post("/api/clip", dependencies=[Depends(deny_when_read_only)])
def save_web_clip(request: ClipRequest):
    home_dir = os.path.expanduser("~")
    vault_path = os.environ.get("OBSIDIAN_VAULT_PATH") or os.path.join(home_dir, "OneDrive/Documents/Obsidian Vault")
    if not os.path.exists(vault_path):
        vault_path = os.path.join(home_dir, "Library/CloudStorage/OneDrive-Personal/Documents/Obsidian Vault")
        
    inbox_dir = os.path.join(vault_path, "Inbox")
    if not os.path.exists(inbox_dir):
        os.makedirs(inbox_dir, exist_ok=True)
        
    safe_title = "".join(c for c in request.title if c.isalnum() or c in " -_").strip()
    if not safe_title: safe_title = "Clipped Note"
    
    target_path = os.path.join(inbox_dir, f"{safe_title}.md")
    
    file_content = f"# {request.title}\n\n**Source**: {request.url}\n\n{request.content}\n"
    
    try:
        with open(target_path, "a", encoding="utf-8") as f:
            f.write(file_content + "\\n---\\n")
        return {"status": "success"}
    except Exception as e:
        logger.error(f"Clip save failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/digest")
def get_daily_digest():
    global health_cache
    nodes = health_cache.get("nodes", [])
    if not nodes:
        return {"digest": []}
    
    # Stable for the current day so the review set does not jump during polling.
    daily_random = random.Random(time.strftime("%Y-%m-%d"))
    selected = daily_random.sample(nodes, min(3, len(nodes)))
    return {"digest": selected}

@app.get("/api/recent")
def get_recent_notes():
    # The health cache already contains every indexed note. Stat those known files
    # instead of recursively walking a cloud-synced vault on every dashboard load.
    candidates = []
    for node in health_cache.get("nodes", []):
        try:
            path = resolve_vault_file(node["id"])
            if os.path.isfile(path):
                candidates.append((os.path.getmtime(path), node, path))
        except (OSError, HTTPException, KeyError):
            continue

    candidates.sort(key=lambda item: item[0], reverse=True)
    recent = []
    for mtime, node, path in candidates[:6]:
        indexed_content = get_indexed_note_text(node["id"])
        preview = indexed_content[:200].strip()
        recent.append({
            "title": node.get("label") or os.path.splitext(os.path.basename(path))[0],
            "id": node["id"],
            "mtime": mtime,
            "preview": preview,
        })

    return {"notes": recent}

@app.get("/api/search")
def search_notes(q: str = "", scope: str = "notes"):
    global model, chroma_collection, lexical_index, cross_encoder
    if q.strip():
        ensure_chroma_fresh()  # picks up another process's writes; retries a failed reopen
    if not q.strip() or model is None or chroma_collection is None:
        return {"results": []}

    try:
        candidates = cached_retrieve(q.strip(), scope=scope, k=retrieval.TOP_K)
        seen_titles = set()
        items = []
        for c in candidates:
            if c["title"] in seen_titles:
                continue
            seen_titles.add(c["title"])
            items.append({
                "title": c["title"],
                "id": c["source"],
                "snippet": c["chunk"][:150],
            })
        return {"results": items}
    except Exception as e:
        logger.error(f"Search failed: {e}")
        return {"results": []}


# ── Ask history ───────────────────────────────────────────────────────────
# Every answered /api/query and /api/query/stream (cache hits included) is
# saved by _record_ask() -> ask_history.record(), whichever
# client asked (web UI, Obsidian plugin, MCP). See ask_history.py.

@app.get("/api/ask/history")
def get_ask_history(limit: int = 0):
    """Saved asks, newest first: question, answer, sources, asked_at (epoch seconds)."""
    entries = ask_history.list_entries(limit=limit if limit > 0 else None)
    return {"enabled": ask_history.enabled(), "entries": entries}


@app.delete("/api/ask/history", dependencies=[Depends(deny_when_read_only)])
def clear_ask_history():
    return {"status": "cleared", "removed": ask_history.clear()}


@app.delete("/api/ask/history/{entry_id}", dependencies=[Depends(deny_when_read_only)])
def delete_ask_history_entry(entry_id: str):
    if not ask_history.delete(entry_id):
        raise HTTPException(status_code=404, detail="No such history entry.")
    return {"status": "deleted", "id": entry_id}


if __name__ == "__main__":
    import uvicorn
    # Load settings from environment or fallback
    port = int(os.environ.get("PORT", 8000))
    host = os.environ.get("HOST", "127.0.0.1")
    uvicorn.run("main:app", host=host, port=port, reload=True)
