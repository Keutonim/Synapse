# Synapse
<p align="center">
  <img src="Synapse.png" alt="Synapse — Your personal graph knowledge base for AI agents" width="100%">
</p>
**Synapse is a local-first knowledge graph that gives AI agents context backed by evidence instead of recalled guesses. Plain JSONL files are the source of truth, and two derived stores (SurrealDB and Neo4j) are rebuilt from them deterministically and queried through a read-only MCP server.**

Search is hybrid: morphological Russian and English BM25 plus 768-dimensional vector search (Ollama, `embeddinggemma:300m`), merged client-side with reciprocal rank fusion (`1/(60+rank)`). The pipeline has no LLM extraction. Every record carries an explicit evidence field, and a validator checks each record before any rebuild.

All services bind to `127.0.0.1` only, so nothing leaves the loopback interface.

```mermaid
flowchart LR
    subgraph canon[Canon: git-versioned JSONL]
        N[graph/nodes/*.jsonl]
        E[graph/edges/*.jsonl]
    end
    IN[inbox/&lt;campaign&gt;/] -->|merge_inbox.py| N
    N --> V[validate.py: schema · ids · evidence · secret scan]
    E --> V
    V -->|gates the build| S[(SurrealDB: BM25 + HNSW kNN)]
    V --> O[Ollama embeddings] --> NEO[(Neo4j: graph traversals)]
    S --> Q["ask.py CLI · kb_* MCP tools (read-only)"]
    NEO --> Q
    Q --> AG[AI agent]
    Q --> UI[Local web explorer]
```

## Quick start

```bash
git clone https://github.com/Keutonim/Synapse.git && cd Synapse
cp runtime/surreal.pass.example runtime/surreal.pass        # Windows: copy
cp runtime/neo4j.pass.example runtime/neo4j.pass
cp runtime/secret-deny.txt.example runtime/secret-deny.txt
tools/start-all.sh            # Windows: powershell -NoProfile -ExecutionPolicy Bypass -File tools\start-all.ps1
cd loader && uv run python ask.py stats                     # first start rebuilds the demo dataset
```

The copy commands put the example secrets in place. The start script brings up SurrealDB, Neo4j and Ollama and, on a fresh database, runs the first rebuild of the demo dataset. On Windows use `copy` and the PowerShell line noted in the block.

Short requirements: Python 3.12 with [uv](https://docs.astral.sh/uv/), SurrealDB 3.x, Neo4j Community 2026.07.x with a JDK 21, and Ollama with `ollama pull embeddinggemma:300m`. The two stores can also run from `docker compose up -d`. Details are below.

## Agent flow

1. **Collect**: add records under `inbox/<name>/graph/`, or edit canon directly.
2. **Gate**: `uv run python validate.py` must report `problems=0`.
3. **Rebuild**: `uv run python rebuild_all.py` recreates both stores from canon.
4. **Ask**: agents query through the read-only MCP tools (`kb_search`, `kb_node`, `kb_neighbors`, `kb_stats`, `kb_neo`) or the `ask.py` CLI. Nothing an agent does can mutate the graph.

Every derived record carries provenance: the canon file and line it came from
(`src_file`, `src_line`), a content hash of the parsed canon record (`content_hash`) and a
stable source line id (`src_line_id`). Line numbers are revision-scoped — a merge that
renumbers the canon does not change `src_line_id`, and reconciliation never compares
`src_line` for equality.

## How it works

```
inbox/<campaign>/graph/*.jsonl          collector output (optional)
        |  tools/merge_inbox.py          incremental merge into canon (schema normalization, dedupe)
        v
graph/nodes/*.jsonl  graph/edges/*.jsonl  CANON (git-versioned, hand-editable)
        |  loader/validate.py            gates: schema, id namespaces, evidence, secret scan
        v
loader/rebuild_all.py                   full pipeline: merge -> validate -> SurrealDB -> embed -> Neo4j
        |                |                |
        v                v                v
   SurrealDB :8123   Ollama :11434   Neo4j :7687
   BM25 + kNN        embeddings      graph traversals (read-only for agents)
```

- `loader/load_graph.py` loads canon into SurrealDB (schema, tables, BM25 analyzers, HNSW index) and
  stamps the four provenance fields on every document and relation.
- `loader/embed.py` computes embeddings for nodes with stale `embedding_sha` (batch endpoint,
  delta-only updates).
- `loader/load_neo4j.py` mirrors the graph into Neo4j (batched UNWIND, fulltext index) and stamps the
  same four provenance fields on every node and relationship.
- `loader/provenance.py` holds the canonical-JSON hashing (`HASH_ALGO = "sha256-canonjson-v1"`);
  `loader/snapshot.py` and `loader/reconcile.py` compare the stores with canon expectations;
  `loader/crash_recovery.py` drives the crash-recovery procedure.
- `loader/ask.py` is the CLI; `loader/kb_mcp.py` is a read-only MCP connector; `ui/server.py`
  serves a local web explorer on port 8321.

Both stores are derived and disposable: delete them, re-run the rebuild, and the state is
recreated deterministically from canon. The canon itself is append-friendly and reviewed by
`loader/validate.py` before every rebuild. `loader/reconcile.py` compares both stores with canon
expectations (dry-run by default; `--apply` removes orphans only).

## Provenance and reconciliation

Every derived record — a SurrealDB document, a SurrealDB relation, a Neo4j node and a Neo4j
relationship — carries four provenance fields written by the loaders:

| field | meaning |
|---|---|
| `src_file` | canon-relative POSIX path of the JSONL file the record came from |
| `src_line` | 1-based line number in `src_file` **at load time** — a revision-scoped locator, never used for equality |
| `content_hash` | sha256 over the canonical JSON of the parsed canon record |
| `src_line_id` | `f"{src_file}#{record_key}@{content_hash[:16]}"` — the stable source line id |

`content_hash` uses `HASH_ALGO = "sha256-canonjson-v1"`: `json.dumps(obj, sort_keys=True,
ensure_ascii=False, separators=(",", ":"))` hashed as UTF-8, so the hash is stable under key order,
whitespace and re-serialisation. `src_line_id` contains no line number, so a merge that renumbers
the canon does not change it; `src_line` is kept only to locate the line today.

Two CLIs read the stores and compare them with canon expectations:

```
uv run python snapshot.py --out FILE [--store all|surreal|neo4j] [--spot N]
uv run python reconcile.py [--apply] [--store all|surreal|neo4j] [--json FILE] [--quiet]
```

- `snapshot.py` is read-only: counts, sorted hash sets, row digests and an optional deterministic
  spot check of stored provenance against the canon. Exit `0` ok / `2` error.
- `reconcile.py` is **canon-driven**: the canon alone decides what an orphan is. It never compares
  the stores with each other, never heals a row from a store and never writes canon. Dry-run is the
  default; `--apply` removes **orphans only** (edges before nodes) and is all-or-nothing: if a
  derivation guard fires, nothing is deleted anywhere and the run exits `2`. Exit codes: `0` no
  differences, `1` differences found, `2` usage/connection error or a guard refusal under
  `--apply`. `stale`, `missing` and `misplaced` are reported only — their remedy is a rebuild.
- The destructive leg is scoped to what the loader owns: on SurrealDB the nine node tables plus the
  relation tables that pass the ownership predicate `_is_loader_relation_table()` (loader relation
  schema **and** the `{table}_uid` unique index, read from `INFO FOR TABLE <table>`); on Neo4j the
  reads and deletes carry the loader's label predicate. A foreign table, node or relationship is
  never read, so it can never be classified as an orphan or deleted.
- **Fail-safe caveat:** the Surreal predicate is schema-based and has been verified only against the
  test fake. On a real store whose `INFO FOR TABLE` shape differs from the loader's DDL it returns
  `False` for every relation table: nothing is deleted in relation tables (fail-safe), but the
  legitimately-emptied-table cleanup stops silently and every canon relation edge is reported as
  `missing` although it is present. Confirm the predicate against the real server first.
- **Standing rule:** `reconcile.py --apply` must never be executed against the owner's live
  SurrealDB or Neo4j stores; dry-run is the default.

`KB_FAILPOINT` is a **test-only** crash-injection variable (`loader/failpoints.py`): it is inert
unless it equals a failpoint name and must never be set in a real run.

## Requirements

- Windows 10/11 with PowerShell 5.1 (pwsh 7 also works for the tools).
- Python 3.12 + [uv](https://docs.astral.sh/uv/).
- SurrealDB 3.x: put the Windows binary at `runtime/surreal.exe`.
- Neo4j Community Edition 2026.07.x: unpack the distribution so that `runtime/neo4j/lib`,
  `runtime/neo4j/conf` and `runtime/neo4j/bin` exist, plus a JDK 21
  (Eclipse Adoptium at `C:\Program Files\Eclipse Adoptium`).
- Ollama with the embedding model: `ollama pull embeddinggemma:300m`.

### Linux (bash) requirements

- Linux (or WSL2) with bash; `curl`, [uv](https://docs.astral.sh/uv/), Python 3.12
  (uv can provision it: `uv python install 3.12`).
- SurrealDB 3.x: put the binary at `runtime/surreal` (official installer:
  `curl --proto '=https' --tlsv1.2 -sSf https://install.surrealdb.com | sh` — copy/link the
  resulting binary to `runtime/surreal`), or use the docker-compose path below. A binary
  stored elsewhere can be advertised via the `SURREAL_BIN` environment variable.
- JDK 21 via `JAVA_HOME` (e.g. `export JAVA_HOME=/usr/lib/jvm/jdk-21`); Neo4j Community
  Edition 2026.07.x unpacked so that `runtime/neo4j/lib`, `runtime/neo4j/conf` and
  `runtime/neo4j/bin` exist (same as on Windows).
- Ollama: official install (`curl -fsSL https://ollama.com/install.sh | sh`, creates a
  system service; the scripts detect it by the port check), then
  `ollama pull embeddinggemma:300m`.

### Docker (alternative provisioning)

`docker-compose.yml` raises SurrealDB + Neo4j + Ollama as loopback-only containers — an
alternative to provisioning `runtime/surreal` and `runtime/neo4j` by hand:

```
cp runtime/surreal.pass.example runtime/surreal.pass    # python and ui/server.py still read runtime/*.pass
cp runtime/neo4j.pass.example   runtime/neo4j.pass
export SURREAL_PASS=$(cat runtime/surreal.pass)
export NEO4J_PASSWORD=$(cat runtime/neo4j.pass)
docker compose up -d
docker compose exec ollama ollama pull embeddinggemma:300m
```

Mutually exclusive with `tools/*.sh` on the same host ports — never run both at once.
Compose keeps its stores in separate dirs (`runtime/*-compose`), so container and native
data never mix.

## Quickstart: step by step

1. Configure `runtime/` (all of it is gitignored, never committed):

   ```
   copy runtime\surreal.pass.example runtime\surreal.pass
   copy runtime\neo4j.pass.example   runtime\neo4j.pass
   copy runtime\secret-deny.txt.example runtime\secret-deny.txt
   ```

   On Linux (bash) the same step is `cp`:

   ```
   cp runtime/surreal.pass.example     runtime/surreal.pass
   cp runtime/neo4j.pass.example       runtime/neo4j.pass
   cp runtime/secret-deny.txt.example  runtime/secret-deny.txt
   ```

   - `runtime/surreal.pass`: password for the SurrealDB `root` user. If the file is missing,
     `tools/surreal.ps1 start` generates a random one and writes it there.
   - `runtime/neo4j.pass`: password for the Neo4j `neo4j` user. Set it once on first start:

     ```
     runtime\neo4j\bin\neo4j-admin dbms set-initial-password <the same password>
     ```

   - `runtime/secret-deny.txt`: optional deny-list of literals the validator must never find
     in canon (one per line).

2. Start the full stack (SurrealDB, Neo4j, Ollama, UI server, then a browser window):

   ```
   powershell -NoProfile -ExecutionPolicy Bypass -File tools\start-all.ps1
   ```

   Linux equivalent:

   ```
   tools/start-all.sh
   ```

   The script is idempotent. If the SurrealDB namespace `kb` is empty, it automatically
   rebuilds both stores from the demo data in `graph/` (requires `uv`; run it from the repo root).

3. Query it:

   ```
   cd loader
   uv run python ask.py search "привязка"
   uv run python ask.py stats
   ```

The repo ships a small fictional demo dataset (`graph/nodes/demo.jsonl`,
`graph/edges/demo.jsonl`, the imaginary "Aurora Notes" project). Delete those two files and add
your own data when you are ready.

## Agent mode (headless)

One command raises the database stack without any UI, browser or interactive console, prints a
machine-readable JSON summary as the LAST stdout line, and exits 0 (healthy) or 1 (any core
service down). The stack keeps running in the background afterwards, which is exactly what an
agent needs:

```
powershell -NoProfile -ExecutionPolicy Bypass -File tools\start-all.ps1 -Headless
```

Linux equivalent: `tools/start-all.sh --headless` (or `--agent`). The JSON contract and the
exit codes are identical to the Windows run — the LAST stdout line parses with exactly these
keys: `mode, ok, surreal, neo4j, ollama, model, model_available, ns_kb, rebuild_ok, ports, ts`.

`-Agent` is an alias for `-Headless`. Example output (last line):

```json
{"mode":"headless","ok":true,"surreal":true,"neo4j":true,"ollama":true,"model":"embeddinggemma:300m","model_available":true,"ns_kb":"populated","rebuild_ok":null,"ports":{"8123":true,"7687":true,"7474":true,"11434":true},"ts":"2026-12-01T23:23:12"}
```

Fields: `ns_kb` is `populated` | `rebuilt` | `empty_after_rebuild`; `rebuild_ok` is `null` when
no rebuild was needed; `ports` reports actual reachability of the four service ports.

Typical agent scenario:

```
powershell -NoProfile -ExecutionPolicy Bypass -File tools\start-all.ps1 -Headless
uv run python ask.py stats            # readiness check (from loader/)
uv run python ask.py search "..."     # or the MCP tools kb_* (see below)
```

Stopping after a headless run:

```
powershell -NoProfile -ExecutionPolicy Bypass -File ui\ui.ps1 stop      # tolerant: "nothing to stop", exit 0, when UI never started
powershell -NoProfile -ExecutionPolicy Bypass -File tools\neo4j.ps1 stop
powershell -NoProfile -ExecutionPolicy Bypass -File tools\surreal.ps1 stop
powershell -NoProfile -ExecutionPolicy Bypass -File tools\ollama.ps1 stop   # optional; the tray app usually owns Ollama
```

Linux equivalent — either the stop chain one by one, or one command:

```
tools/stop-all.sh
```

Per-service control on Linux: `tools/surreal.sh start|stop|status [--port 8123]`,
`tools/neo4j.sh start|stop|status`, `tools/ollama.sh start|stop|status`,
`ui/ui.sh start|stop|status` — same stdout lines and exit codes as the ps1 twins.

## CLI reference (`loader/ask.py`)

| Command | Purpose |
|---|---|
| `ask.py search "<text>"` | hybrid BM25 + vector search, top-12 with ids; CONTAINS fallback when BM25 finds nothing |
| `ask.py node <id>` | full node record without the embedding vector, including the four provenance fields |
| `ask.py neighbors <id>` | all incoming and outgoing edges by type |
| `ask.py stats` | SurrealDB table counts (one line per label table) |
| `ask.py sql "<SurrealQL>"` | raw SurrealQL (read) |
| `ask.py neo "<Cypher>"` | read-only Cypher; mutation keywords are rejected before connecting |

Passwords are picked up automatically from `runtime/*.pass` (or via the `SURREAL_PASS` /
`NEO4J_PASS` environment variables). Nothing is printed, logged, or returned.

## MCP server setup

`loader/kb_mcp.py` is a read-only MCP server over stdio (FastMCP, `mcp>=1.30,<2`) exposing five
tools: `kb_search`, `kb_node`, `kb_neighbors`, `kb_stats`, `kb_neo`. After installing the loader
environment (`cd loader && uv sync`), register it in your MCP client, for example:

Windows (`uv sync` puts the venv python at `loader\.venv\Scripts\python.exe`):

```json
{
  "mcpServers": {
    "kb": {
      "command": "C:\\path\\to\\Synapse\\loader\\.venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\Synapse\\loader\\kb_mcp.py"]
    }
  }
}
```

Linux/WSL (same venv, POSIX layout `loader/.venv/bin/python`; use the real absolute path
of your clone):

```json
{
  "mcpServers": {
    "kb": {
      "command": "/path/to/Synapse/loader/.venv/bin/python",
      "args": ["/path/to/Synapse/loader/kb_mcp.py"]
    }
  }
}
```

No env block is needed: pass files are read at request time and endpoints default to loopback.
If a store is down, every tool answers `{"error": "store_unavailable",
"hint": "tools/start-all.ps1 start (Windows) | tools/start-all.sh (Linux)"}`: raise the stack —
`powershell -NoProfile -ExecutionPolicy Bypass -File tools\start-all.ps1` on Windows or
`tools/start-all.sh` on Linux (add `-Headless` / `--headless` for agent mode) — and retry.

## Agent skill

`skills/graph/SKILL.md` is an operating runbook for AI agents: how to bring the stack up and
down, search recipes for `ask.py` and the MCP tools, the data ingestion path, and the taboos
(read-only stores, no secrets in the graph). To hook it into a ZCode-compatible agent, copy it
to `~/.agents/skills/graph/SKILL.md` (the runbook's commands use `<repo-root>` for the clone
path; substitute your clone location); any other agent can consume the same file as context.

## Adding your data

1. Follow `ONTOLOGY.md`: node labels, edge types, id namespaces (`proj:`, `pat:`, ...), the
   mandatory `evidence` field, and the `confidence` scale (`verified` | `documented` | `inferred`).
2. Put collector output into `inbox/<name>/graph/` and merge it, or edit canon directly:
   `graph/nodes/*.jsonl`, `graph/edges/*.jsonl`.
3. Gate: `cd loader && uv run python validate.py` must report `problems=0`.
4. Rebuild: `cd loader && uv run python rebuild_all.py` (needs SurrealDB + Neo4j + Ollama up).
5. Verify: `ask.py stats`, `ask.py node <new-id>`, and `uv run python reconcile.py` (dry-run; it
   reports orphans, stale, missing and misplaced rows against canon).

No evidence, no node. Secrets never enter the graph: the validator scans every string against
the deny-list plus heuristic patterns and fails the build on any hit.

## Tests

```
cd loader
uv run pytest -q
```

Most suites are offline unit tests with stubbed HTTP servers. The `tests/test_kb_mcp.py`
contract suite is a live-store integration suite: start the stack first
(`tools\start-all.ps1 -Headless`) and create `runtime/*.pass` from the examples.

## Third-party notices

- The graph explorer bundles [Cytoscape.js](https://js.cytoscape.org/) (MIT license) in
  `ui/static/vendor/`.
- SurrealDB, Neo4j Community Edition, and Ollama are external services launched locally by the
  `tools/*.ps1` scripts; this repository only starts and queries them.

## License

MIT. See [LICENSE](LICENSE).
