# Second Brain Knowledge Engine

Night Atlas UI for exploring a local Obsidian vault — Notes, Map, Repair, and Ask — with everything running on your own machine.

[![CI Pipeline](https://github.com/Bryancruzcb/second-brain-tools/actions/workflows/ci.yml/badge.svg)](https://github.com/Bryancruzcb/second-brain-tools/actions/workflows/ci.yml)

Nothing leaves the machine. There are no cloud calls and no hosted AI: retrieval is local ChromaDB plus an in-memory BM25 index, generation is Qwen through Ollama, and both LLM clients are constructed against localhost. Map, Notes, and Repair all keep working when Ollama is off — only Ask needs it.

## The hard part: parsing a cloud-synced vault

The vault lives in OneDrive, so half the problem is the filesystem lying to you.

Parallelising the file reads is the obvious first move and it's wrong — it saturates OneDrive's File Provider daemon and the scan dies with `os error 60`. So the Rust core reads files **sequentially on purpose** and parallelises only the CPU-bound work, fanning wikilink and tag extraction across cores with Rayon ([`core/src/main.rs:173`](core/src/main.rs#L173) and [`:194`](core/src/main.rs#L194)).

The second trap is files that aren't really there. OneDrive leaves placeholders — metadata on disk, content not downloaded — and touching one triggers a blocking download or an error. `is_dataless_file()` detects them without reading: `FILE_ATTRIBUTE_OFFLINE` / `FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS` on Windows, `SF_DATALESS` on macOS. Those notes are served read-only from the last index instead of failing the request.

Both of these came from running it against my own vault and watching it stall.

![Demo of the vault UI](docs/demo.gif)

*Atlas: the 3D map of the vault (each dot is a note or AI chat; the closer to the middle, the newer; each folder is a slice of the circle), Map only, then hovering and opening a chat. Shown with made-up sample data, not a real vault.*

## What it includes

- **Notes** — recent list from `GET /api/recent`, a 3D map of the whole vault from `GET /api/graph` (every note and AI chat is a dot: the closer to the middle, the newer; each folder is a slice of the circle; click a dot to open it), and the inspector, which reads `GET /api/note/{ref}` and can save via `POST /api/note/{ref}`. Recent and the inspector fold to slim rails, and Map only folds both so the map fills the screen.
- **Map** — the same 3D vault map full size, from `GET /api/graph`; name highlight, folder filter, Chats toggle, spin/zoom/reset, tooltip, counts; clicking a dot opens the inspector and can set Ask context.
- **Repair** — broken links, orphans, and tagless notes from `GET /api/health`; `POST /api/health/scan` from the view. When `vault-core` is missing (common on Windows), `backend/health_hygiene.py` derives the same lists from Chroma so the panel is not empty.
- **Ask** — streams from `POST /api/query/stream` (NDJSON: the sources as soon as retrieval finishes, then the answer as Qwen writes it); `POST /api/query` returns the same answer whole and keeps its shape for Ask Anywhere. Both share a per-process retrieval and answer cache that is dropped whenever the index changes (`ASK_CACHE_TTL_SECONDS`, default 900; 0 turns it off). Optional context chip from Map/Notes; clear errors when Ollama is down.
- **Shell** — tabs at the top, a search palette (`Ctrl K` / `⌘K`, `GET /api/search`), one active view. Shortcuts `Ctrl 1`–`Ctrl 4` (or `⌘`). The look is the Observatory system in [`DESIGN.md`](DESIGN.md).
- **API client** — `frontend/src/lib/api.ts` calls same-origin `/api/...`, and `frontend/next.config.ts` proxies it to the backend at `ATLAS_BACKEND_URL` (server-side, default `http://127.0.0.1:8000`), so the page works from another device (e.g. over Tailscale) while the backend stays on loopback. `NEXT_PUBLIC_API_URL`, if set, makes the browser call that backend directly instead. See [`ATLAS_MOCK.md`](ATLAS_MOCK.md) for the endpoint table.
- **MCP server** (`backend/mcp_server.py`) on the official Python SDK over stdio, so Claude Desktop, Claude Code, Codex, Cursor, or VS Code can call the vault as tools: `search_vault` returns ranked passages from `GET /api/search`, and `query_vault` returns Ask's grounded answer and sources from `POST /api/query`. It is a thin HTTP client, so the index and both torch models stay in one process, and it checks `GET /api/ready` first: that endpoint reports whether the embedding model, Chroma collection, lexical index, and reranker have actually loaded, where `/api/health` answers 200 before they have. (`GET /api/ready?strict=1` answers 503 instead of 200 while anything is still cold or the index is empty, for a Kubernetes readiness probe, which reads the status line and not the body.) This is the one path where note text leaves the machine, because the caller is a hosted model.
- **Obsidian command** (`obsidian/`) — a small plugin that sends a question, or the selected text, to `POST /api/query` and shows the answer and its sources in a modal inside Obsidian, with "Insert into note" as a callout. Backend URL and scope are plugin settings. See [`obsidian/README.md`](obsidian/README.md).
- **Clipper / vault archive scripts** — Chrome extension for web clips into the vault inbox, plus `scripts/auto_archive.py` for chat export, health report, incremental re-embed, and backup.

## Retrieval quality

Retrieval is scored against a private set of 40 real questions about my own
vault, 32 about notes and 8 about chat transcripts: each case asks whether
the note that actually answers the question is among the chunks handed to
Qwen. The harness is public (`backend/eval/`); the dataset stays local
because it's my personal notes.

The public score is the fixture at `backend/eval/public/questions.jsonl`,
scored in CI against the notes in `backend/eval/public/vault`. The measured
hit-rate@4 is 100% over 3 cases, and the MRR@4 is 1.0. The tables below,
including the 100% row, are the private 40-question set. They are not this
fixture.

The August sequence, hit-rate@4 and MRR@4 on the index of that day:

| Change | hit-rate@4 | MRR@4 |
|---|---|---|
| Baseline: MiniLM embeddings, 500-word chunks, vector-only | 70.0% | 0.496 |
| + Heading-aware chunking (split at markdown headings, code-fence aware) | 70.0% | 0.529 |
| + Hybrid retrieval (BM25 keyword leg + reciprocal rank fusion) | 70.0% | 0.592 |
| + Cross-encoder reranker (ms-marco-MiniLM over the fused top-20) | 80.0% | 0.694 |
| + bge-small-en-v1.5 embeddings, with the BGE query instruction | 80.0% | 0.713 |

Each change was aimed at a measured diagnosis, not added on faith. The
first three rows improved ranking while hit-rate sat still: the misses
were sibling-note confusion (right folder, wrong note), which is exactly
what a cross-encoder fixes, and it converted four of those twelve misses.
The embedding swap then targeted the misses that never reached the fused
top-20 at all, pulled one of those five into the pool, and the harness
caught something subtler: bge *without* its query instruction was a
hit-rate regression (77.5%), *with* it a modest win, so the instruction
shipped as the default.

### Re-measured 2026-09-04

By September the same pipeline scored 77.5% / 0.715 on the same
questions. The corpus had grown underneath it (4,321 chunks, 4,215 of them
chat transcripts) and nothing was watching. Two changes, both measured on
one frozen copy of that index:

| Configuration | hit-rate@4 | hit-rate@6 | MRR@4 |
|---|---|---|---|
| Shipped in August: depth 20, 4 chunks | 77.5% | | 0.715 |
| Depth 30 | 80.0% | 80.0% | 0.717 |
| Depth 30, one chunk per note, 6 chunks served | 80.0% | 82.5% | 0.717 |
| Depth 30, one chunk per note, 8 chunks served (shipped now) | 80.0% | 85.0% | 0.717 |

Fetching 30 candidates per leg instead of 20 lifts pool recall from 87.5%
to 90.0% and converts one miss; going deeper than 30 costs reranker time
and converts nothing (still 80.0% at depth 80). Showing more chunks did not
help by itself: at depth 30 the served hit-rate was 80.0% at 4, 6 and 8
chunks with the same eight misses, because the extra slots went to further
chunks of the same long, generic notes (one interview-prep note appears in
32 of the 40 candidate pools). Capping each note to one chunk turns the
extra slots into extra notes: 82.5% at 6 chunks and 85.0% at 8.
Eight ships with `OLLAMA_NUM_CTX=16384` (six still fits the older
8,192-token window). The default reranker is the Xenova int8 ONNX export
of MiniLM-L-6 (`RERANKER_MODEL=Xenova/ms-marco-MiniLM-L-6-v2` plus
`RERANKER_ONNX_FILE=onnx/model_quantized.onnx`), which hit the same eval
cases as the torch weights at about 0.9 s median against 1.5 s for
`cross-encoder/ms-marco-MiniLM-L-6-v2` on this laptop's CPU (Core Ultra 7
155H).

One honesty note on precision: rebuilding the index and re-running the
eval moves the numbers by about one case (±2.5 points hit-rate, ±0.03
MRR) because Chroma's approximate-nearest-neighbor index is
non-deterministic at build time; within a single build the eval is
exactly reproducible. Treat the tables as a trend, not tenths.

Every retrieval knob is an env var: `EMBEDDING_MODEL`,
`EMBEDDING_QUERY_PREFIX`, `RERANKER_MODEL` (set to `off` on slow CPUs),
`HYBRID_DEPTH`, `RERANK_DEPTH`, `TOP_K`, `MAX_CHUNKS_PER_NOTE` (0 disables
the cap), `QUERY_REWRITE`, `NOTES_CHAT_GUARD`, `SIBLING_DISAMBIG` (all
default on; set to `0` to disable), `OLLAMA_MODEL`. Changing the embedding
model requires a full re-embed: `python scripts/rebuild_rag_index.py --full`
from `backend/`.

*The August rows were measured 2026-08-05/06; the September table on
2026-09-04. Two cases accept either of two related notes; the rest label
a single expected note.*

Score it against your own vault:

```bash
cd backend
cp eval/dataset.example.jsonl eval/dataset.jsonl   # then write real cases
python -m eval.run_eval
```

The published number is kept honest by a committed scorecard,
`backend/eval/scorecard.json`: the metrics, the retrieval settings they were
measured under, and a census of the index, with no questions and no note
paths. A test compares it with the shipped settings and with the block below,
so changing a retrieval setting without re-running the eval fails CI. The
nightly archive job re-scores the private set after each incremental index
update and prints a drift warning when the hit-rate falls by two cases or more.

<!-- eval-scorecard:start -->
Recorded 2026-09-07 over 40 cases against an index of 4,963 chunks from 637 files (375 notes, 262 chat transcripts): `BAAI/bge-small-en-v1.5` embeddings with its query instruction, each leg fetched to depth 30, the fused top 30 reranked by `Xenova/ms-marco-MiniLM-L-6-v2`, 8 chunks served, at most 1 per note, chunk scheme `heading-aware`.

| Chunks shown | Hit-rate | MRR |
|---|---|---|
| 4 | 92.5% | 0.775 |
| 8 (shipped) | 100.0% | 0.786 |
<!-- eval-scorecard:end -->

## Architecture

1. **`core` — Rust**  
   Walks the vault and parses Markdown, wikilinks, tags, and structure. Reads sequentially to survive OneDrive; parses in parallel with Rayon.
2. **`backend` — FastAPI / Python**  
   Serves graph and note APIs, stores embeddings in ChromaDB, and queries local Qwen through Ollama. Ships a `Dockerfile` that CI builds on every push, import-tests `main.py` inside the image, and asserts the torch wheel is CPU-only. When `vault-core` is missing, `health_hygiene.py` fills Repair lists from Chroma.
3. **`frontend` — Next.js / React / Tailwind**  
   Night Atlas workspace (top tabs, Ctrl K search, Notes / Ask / Map / Repair) wired to FastAPI — not a marketing landing page, not React Three Fiber / WebGL.
4. **`clipper` — Chrome extension**  
   Saves selected web content into the vault inbox.
5. **`scripts` — archive pipeline**  
   Exports AI chat transcripts (Claude Code, Codex, Gemini) into the vault as Markdown, regenerates the per-source chat indexes, runs a vault health report, updates the vector index incrementally, and backs up the vault. Designed to run unattended on a schedule.

## Prerequisites

- Node.js 18+ (or [Bun](https://bun.sh) 1.4+; `frontend/package.json` pins `packageManager` to `bun@1.4.2`)
- Python 3.10+
- Rust and Cargo
- [Ollama](https://ollama.com/download) for Ask / Qwen

## Setup

### 1. Configure the vault

Copy `.env.template` to `.env` and set your vault path when it differs from the built-in macOS locations:

```bash
OBSIDIAN_VAULT_PATH="/absolute/path/to/Obsidian Vault"
```

### 2. Start Ollama

```bash
ollama pull qwen2.5
ollama serve
```

Map, Notes, and Repair remain usable when Ollama is offline; only Ask requires it.

### 3. Start the backend

```bash
cd backend
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --reload --host 127.0.0.1 --port 8000
```

### 4. Start the frontend

The frontend uses Bun (`packageManager` in `frontend/package.json`, lockfile `frontend/bun.lock`). CI and `frontend/Dockerfile` install from the same lockfile:

```bash
cd frontend
bun install
bun run dev
```

Open [http://localhost:3000](http://localhost:3000). The backend must be running for live vault data. The browser only talks to the frontend: Next.js proxies `/api/*` (including the streamed Ask) to `ATLAS_BACKEND_URL`, default `http://127.0.0.1:8000`, so the backend never has to listen beyond loopback.

To open Atlas from another device, such as over Tailscale, browse to `http://<this-machine>:3000` (the dev and start scripts already listen on `0.0.0.0`). In dev, Next.js blocks its dev resources for unknown hosts; `*.ts.net` names, `100.x.y.z` tailnet IPs and this machine's name are allowed by default, and `ATLAS_DEV_ORIGINS` (comma-separated) adds more. `ATLAS_BACKEND_URL` is read when the dev server starts or `next build` runs, so restart or rebuild after changing it. Set `NEXT_PUBLIC_API_URL` only if the browser should call a backend directly (that backend then needs CORS for the page's origin).

### 5. Connect a coding AI (optional)

`backend/mcp_server.py` talks to the running backend over HTTP, so start the backend first. Install the SDK into the backend venv:

```bash
cd backend
source venv/bin/activate
pip install -r requirements-mcp.txt
```

Then register it, with absolute paths (on Windows the interpreter is `backend\venv\Scripts\python.exe`). `SECOND_BRAIN_API_URL` defaults to `http://127.0.0.1:8000`; `SECOND_BRAIN_MCP_QUERY_TIMEOUT` (default 300 s) bounds `query_vault`, which waits on Ollama.

Claude Code:

```bash
claude mcp add second-brain -- /abs/repo/backend/venv/bin/python /abs/repo/backend/mcp_server.py
```

Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.second-brain]
command = "/abs/repo/backend/venv/bin/python"
args = ["/abs/repo/backend/mcp_server.py"]
```

Cursor (`~/.cursor/mcp.json`) and Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "second-brain": {
      "command": "/abs/repo/backend/venv/bin/python",
      "args": ["/abs/repo/backend/mcp_server.py"]
    }
  }
}
```

Both tools send note text to whichever hosted model is calling them (see the privacy note at the top of `mcp_server.py`).

### 6. Ask from inside Obsidian (optional)

```bash
cd obsidian
bun install
bun run build
```

Copy `obsidian/manifest.json` and `obsidian/main.js` into `<vault>/.obsidian/plugins/night-atlas-ask/`, enable **Night Atlas Ask** under Settings → Community plugins, and run **Night Atlas Ask: Ask vault** from the command palette. Details in [`obsidian/README.md`](obsidian/README.md).

## Daily workflow

1. Start the backend (`uvicorn` on `:8000`) and the frontend (`bun run dev` on `:3000`).
2. Browse **Notes** for the live recent reel; expand a card to read it inline.
3. Open **Map** to explore the whole vault in 3D; click a dot to read it and optionally feed Ask context.
4. Use **Repair** for vault hygiene (broken links, orphans, tagless); refresh the scan when the lists look stale.
5. Use **Ask** for grounded Q&A over the vault (needs Ollama).
6. After `auto_archive` updates the vector index from outside a running backend, restart the backend or re-index so the in-memory BM25 leg matches Chroma.

### Start with Windows (optional)

`scripts/windows/install-autostart.ps1` adds one logon entry, `NightAtlas-Autostart` (a Startup-folder shortcut by default), that starts the backend and frontend hidden at logon, skips any service whose port already answers, and logs to `%LOCALAPPDATA%\NightAtlas\logs`. Preview with `-DryRun`; remove with `scripts/windows/uninstall-autostart.ps1`. Details: [`scripts/windows/README.md`](scripts/windows/README.md).

### Weekly Repair digest (read-only)

`python scripts/repair_digest.py --out repair-digest.md --json-out last.json --previous last.json` summarizes the Repair view (broken links, orphans, tagless notes) as Markdown with a week-over-week diff. It only calls `GET /api/health` (falling back to reading `backend/health_cache.json` when the backend is down), never triggers a scan or writes to the vault or index, refuses output paths inside `OBSIDIAN_VAULT_PATH`, and flags a scan older than 7 days as stale. Stdlib only.

## Automated chat archiving

`scripts/auto_archive.py` runs the whole maintenance pass in one shot:

1. Export new Claude Code, Codex, and Gemini transcripts into `05 AI Chats/<Source>/<Category>/` (each session becomes one Markdown note, matched by id). A session whose transcript has grown since its last export is re-exported in place — renames are preserved and hand-written summary notes are never overwritten.
2. Delete empty or header-only chat exports.
3. Regenerate every `<Source> Chat Index.md` from the files on disk.
4. Write `00 Home/Vault Health Report.md` (broken links, orphans, missing tags).
5. Incrementally update the ChromaDB vector index — only changed, new, or deleted notes are re-embedded.
6. Zip the vault into `~/Documents/Obsidian Vault Backup/` and keep the newest 7 backups.

Run it manually with `python scripts/auto_archive.py`, or schedule it daily with Windows Task Scheduler pointing at `wscript.exe scripts/run_hidden.vbs` — that runs `scripts/run_auto_archive.cmd` with no visible console and appends to `scripts/auto_archive.log`.

### Topic stubs for project folders

Exported chats still live under `05 AI Chats/`. Topic routing writes small link stubs elsewhere:

- Configure routes in `scripts/topic_routes.json`.
- Transcripts stay in `05 AI Chats/`.
- Matching stubs land under `02 Projects/<Topic>/AI Chat Links/` (and School / Career paths as configured in that JSON).
- Unmatched chats go to `02 Projects/Chat Inbox/AI Chat Links` (`default_route_id`).
- Keyword match wins first; otherwise `scripts/topic_embed.py` (same BGE model as RAG) assigns at ≥0.50 with a margin, else Inbox.
- Optional LLM assist (default **off**): set `TOPIC_LLM_CLASSIFY=1` so middling embeds (below assign threshold or weak margin, with score ≥ `TOPIC_LLM_MIN_EMBED` default 0.35) ask local Ollama (`OLLAMA_MODEL` / `OLLAMA_URL`, same stack as Ask Qwen) to pick a known topic id or `chat-inbox`. Only accepted at confidence ≥ `TOPIC_LLM_MIN_CONF` (default 0.75); ~8s timeout (`TOPIC_LLM_TIMEOUT`); if Ollama is down or unsure → stay in Chat Inbox (`scripts/topic_llm.py`).
- Confident assignments append `learned_keywords` to `topic_routes.json` (log: `scripts/topic_keyword_learning.log`).
- Backfill existing exports with `python scripts/backfill_topic_stubs.py`.
- `scripts/.auto_archive_last_success` is local-only / gitignored (once-per-day latch for `--daily`).

The backend holds its own view of the store: Chroma's client keeps the HNSW index in memory and never hears about writes from another process, and the BM25 keyword index is a snapshot of the collection. Before each query the backend reads Chroma's write counter from `chroma.sqlite3` and, when the nightly pass (or a manual `rebuild_rag_index.py`) has moved it, closes and reopens the store and rebuilds BM25 (at most once per 15 s, and not while the backend is running its own `/api/index` ingestion, whose writes it already sees); a query that still hits the stale view is retried once after a reopen, and the pass also calls `POST /api/lexical/refresh` when it finishes. Without this a backend left running across the nightly pass answered every scoped Ask with `Error finding id` and served deleted chunks on unscoped ones until restarted.

Only one process may write the store at a time. The indexer and `/api/index` share a lock file inside the store folder: the indexer waits up to 30 minutes for it, and `/api/index` skips its run. If the store is ever damaged and freezes on open, the indexer says so and exits; stop the backend and run `python scripts/rebuild_rag_index.py --repair`, which moves the old store aside and rebuilds it from the vault.

Paths are resolved from `OBSIDIAN_VAULT_PATH` and `CHROMA_DB_PATH` (see `.env.template`); the vector index defaults to `backend/chroma_db`.

## Running the retrieval API on AWS

Optional, and separate from everything above: `deploy/` puts the backend on one EC2 node
running k3s, with a staging and a prod namespace, so that deploys, monitoring and failure
drills are practised on something real. It does not change how the app runs locally — the
desktop still makes no cloud calls, and the cloud copy is read-only.

What goes up is code plus a filtered copy of the vault: `deploy/sync/sync_vault.py` drops
anything the indexer would skip, anything `.cloudignore` names, and any file a secret
pattern matches, then mirrors the rest into a private S3 bucket. The node has no inbound
rules and there is no Ingress, so the only ways in are an SSM port forward and a script
sent over SSM Run Command. A merge to main deploys to staging, scores retrieval against a
recorded card, promotes to prod, smoke-tests it and rolls back if any step fails.

Start at [deploy/README.md](deploy/README.md). The design is
[docs/ops/PLAN.md](docs/ops/PLAN.md), the picture is
[docs/ops/architecture.md](docs/ops/architecture.md), what it costs is
[docs/ops/cost.md](docs/ops/cost.md), and the one incident this project has had is written
up in [docs/ops/postmortem-stale-index.md](docs/ops/postmortem-stale-index.md).

## Validation

```bash
cd frontend
bun install --frozen-lockfile
bun run lint
bunx tsc --noEmit
bun run build

cd ../
python3 -m py_compile backend/main.py backend/config.py backend/indexer.py backend/retrieval.py backend/lexical.py backend/eval/dataset.py backend/eval/scoring.py backend/eval/scorecard.py backend/eval/run_eval.py backend/eval/sweep_rerankers.py scripts/*.py
python3 -m pytest backend/tests -q
cargo check --manifest-path core/Cargo.toml
```

Local runtime data such as `.env`, ChromaDB files, health caches, virtual environments, and Next.js build output is excluded from Git.
