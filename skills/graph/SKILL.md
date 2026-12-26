---
name: graph
description: Working with the Synapse knowledge base: bringing the stack up and down (SurrealDB, Neo4j, Ollama, UI), graph search (ask.py, the kb-mcp connector, the JSON API), correct data ingestion (inbox → merge_inbox → rebuild_all), the ontology schema and the taboos. Apply on ANY interaction with the knowledge base: searching for nodes/patterns/findings, reading evidence, adding new knowledge, rebuilding indexes, using the kb-mcp tools.
---

# graph: operational skill for the Synapse knowledge base

## 1. What this is

Synapse is a local (personal or team) knowledge base: production patterns, decisions, findings and
write-ups. When data comes with evidence (evidence paths), trust the data, not your memory.

**Canonical layer (source of truth, versioned in git):**
- `graph/nodes/*.jsonl`, `graph/edges/*.jsonl` are the graph nodes and edges;
- `dossiers/**/*.md` are optional dossiers (full write-ups); canonical evidence paths may point at them.

**Derived indexes** (never edited by hand, rebuilt from the canonical layer in seconds):

| Service | Port | Role |
|---|---|---|
| SurrealDB | 8123 | the main "ask anything" index: morphological RU+EN BM25 + semantic kNN (Ollama `embeddinggemma:300m`, 768d), SurrealQL |
| Neo4j CE | 7687 bolt / 7474 http | structural traversals: neighbors, SOLVES chains, DEPLOYED_ON maps, cycles; full Cypher, read-only for agents |
| Ollama | 11434 | `embeddinggemma:300m` (768d) embeddings for the vector leg of search |
| UI server | 8321 | web interface for the human + read-only JSON API |
| kb-mcp | (stdio) | read-only MCP connector for agents: five `kb_*` tools (see §5) |

All services listen on 127.0.0.1 only. The graph schema lives in `ONTOLOGY.md`, the stack decisions in
`ADR-001-stack.md`.

Split roles (ADR-001): **Surreal** is morphological RU/EN BM25 + kNN; **Neo4j** is traversals and
structural queries (for agents through `ask.py neo` or `kb_neo`, read-only). Both are derived from the
canonical layer. Every derived record (SurrealDB document/relation, Neo4j node/relationship) carries
provenance: `src_file`, `src_line`, `content_hash`, `src_line_id`.

## 2. Starting and stopping

### Start: the whole stack in one command (from any directory)

```
powershell -NoProfile -ExecutionPolicy Bypass -File "<repo-root>\tools\start-all.ps1"
```

- The script is idempotent (anything already up is marked `[skip]`); it brings up SurrealDB → Neo4j
  (up to 2 minutes) → Ollama → UI and opens the interface window. If SurrealDB lost the `kb` namespace,
  it rebuilds the namespace from the canonical layer automatically.
- For agents, stdin is redirected: the script runs to completion and exits on its own, stopping nothing.
- Launched interactively (shortcut or live terminal), the console becomes a control panel: `stop` stops
  the whole stack and unloads it from memory; `status` shows services and ports; Ctrl+C means the same
  as `stop`. Closing the window with the X does NOT stop the services: they keep running in the
  background (agents keep hitting the database).
- Cosmetic: Russian text in ps1 script output under Git Bash may render as `?`; exit codes and
  statuses are still correct.

Per component (targeted, from `<repo-root>`):

```
powershell -File tools\surreal.ps1 start
powershell -File tools\neo4j.ps1 start        # needs JDK 21 (Windows: default Adoptium JDK 21 install directory; Linux/WSL: JAVA_HOME)
powershell -File ui\ui.ps1 start
powershell -File tools\ollama.ps1 start       # rarely needed: the Ollama tray app keeps serve :11434 up itself
```

**Linux/WSL:** the same commands via bash scripts: `tools/start-all.sh [--headless|--agent]`,
`tools/stop-all.sh`, `tools/surreal.sh|neo4j.sh|ollama.sh start|stop|status`, `ui/ui.sh`;
the contracts (including the headless JSON and the exit codes) are identical to the ps1 versions.

**Stack readiness:** ports 8123/7687/7474/11434/8321 are listening; `ollama list` contains
`embeddinggemma:300m`; `GET http://127.0.0.1:8321/api/stats` returns non-zero counters.
Do NOT memorize or hardcode the current node/edge counts; check them via `kb_stats` / `ask.py stats`.

### Start for agents (headless / agent mode)

```
powershell -NoProfile -ExecutionPolicy Bypass -File "<repo-root>\tools\start-all.ps1" -Headless
```

Alias: `-Agent`. Brings up only SurrealDB + Neo4j + Ollama (with auto-rebuild when `kb` is empty, now
after all three dependencies are up); the UI server, the browser and the interactive console do NOT
start. The last stdout line is machine-readable JSON (a real run from 2026-12-01):

```json
{"mode":"headless","ok":true,"surreal":true,"neo4j":true,"ollama":true,"model":"embeddinggemma:300m","model_available":true,"ns_kb":"populated","rebuild_ok":null,"ports":{"8123":true,"7687":true,"7474":true,"11434":true},"ts":"2026-12-01T23:23:12"}
```

- Exit code: `0` on `ok:true`, `1` if any of the three services failed to come up. After startup the
  stack keeps running (that is the point): the agent works right away through `kb_*` / `ask.py`.
- Fields: `ns_kb` = `populated` | `rebuilt` | `empty_after_rebuild`; `rebuild_ok` = `null` (no rebuild
  needed) | `true` | `false`; `ports` is the actual reachability of the four service ports.
- Readiness check: MCP `kb_stats()` (`health: {surreal: ok, neo4j: ok}`) or
  `uv run python ask.py stats` (from `loader/`).
- Stopping after a headless start: `powershell -File ui\ui.ps1 stop` prints `nothing to stop` with
  exit 0 (tolerant) when no UI is running; then stop per component: `tools\neo4j.ps1 stop`,
  `tools\surreal.ps1 stop` (Ollama usually stays with the tray app).
- Agent scenario: bring the stack up with `-Headless` → `kb_stats` →
  `kb_search`/`kb_node`/`kb_neighbors`/`kb_neo` (or the `ask.py` equivalents).

### Stopping

- In the console of a running `start-all.ps1`: `stop` (or Ctrl+C) stops the whole stack in the order
  UI → Neo4j → SurrealDB → Ollama. The window X does NOT stop the stack.
- Per component, from `<repo-root>`:

```
powershell -File ui\ui.ps1 stop
powershell -File tools\neo4j.ps1 stop
powershell -File tools\surreal.ps1 stop
powershell -File tools\ollama.ps1 stop        # stops both the serve process and the Ollama tray app
```

- A repeated `stop` on an already stopped service prints a harmless informational message (not an error).
- Neo4j is stopped by killing the JVM hard: the next cold start takes ~9 s, which is normal, and the
  data is intact.
- The Ollama tray app sits in Windows autostart: it comes back on the next login; to raise it in the
  current session, run `tools\ollama.ps1 start`.

**Passwords:** `runtime/surreal.pass`, `runtime/neo4j.pass`: read them at runtime when needed,
NEVER print them into outputs/logs/reports.

## 3. Searching data

### 3.1 CLI `loader/ask.py` (the Surreal password is picked up from `runtime/surreal.pass` on its own, no env needed)

```
cd <repo-root>\loader
powershell -NoProfile -ExecutionPolicy Bypass -File ..\tools\start-all.ps1 -Headless   # stack not up? bring it up without UI/browser (exit 0/1, JSON summary)
uv run python ask.py search "request"               # hybrid BM25+vector, top-12 with ids
uv run python ask.py node pat:demo-hwid-guard
uv run python ask.py neighbors proj:aurora-notes   # all edges, in and out, across all types
uv run python ask.py stats
uv run python ask.py sql "SELECT * FROM pattern WHERE search_txt @@ 'binding'"   # raw SurrealQL
uv run python ask.py neo "MATCH (a)-[r:SOLVES]->(b) RETURN a.id AS src, b.id AS dst ORDER BY src, dst LIMIT 10"   # read-only Cypher
```

- `neo` blocks the write keywords (`create`, `merge`, `delete`, `detach`, `set`, `drop`, `remove`) by word-boundary match after stripping string literals, but not camelCase CALL procedures (`CALL db.createLabel(...)` passes this guard; `kb_neo` blocks it). Do not mutate Neo4j via `ask.py neo`.
- Direct full-text search over nodes: Surreal `SELECT * FROM pattern WHERE search_txt @@ '<text>'` /
  Neo4j `CALL db.index.fulltext.queryNodes('pattern_ftx','<text>') YIELD node,score ...`.

### 3.2 kb-mcp (MCP tools `kb_*`, read-only)

| Tool | Contract |
|---|---|
| `kb_search(text, limit=12)` | hybrid BM25+vector; CONTAINS fallback when BM25 finds 0 hits; returns `{results:[{id,label,name,score,snippet,provenance}], contains_used, warnings}` — every item carries `provenance: {src_line_id, src_file, src_line, content_hash}` |
| `kb_node(id)` | full node record (no embedding): key/labels/props/evidence[]/confidence plus the four provenance fields and a top-level `provenance` object; errors `not_found` / `invalid_id` / `store_unavailable` / `query_error` |
| `kb_neighbors(id)` | `{id, out:{type:[ids]}, in:{type:[ids]}, edges:[{type,direction,src,dst,provenance}]}`; directions are classified on the server, `edges` is sorted by (direction, type, src, dst) |
| `kb_stats()` | `{labels, confidence, edge_types, health:{surreal,neo4j}}` from the live stores |
| `kb_neo(cypher)` | read-only guard + execution; `{rows}` or `{error: read_only / store_unavailable / query_error}` |

Call examples (one per tool):

```
kb_search     {"text": "license binding", "limit": 5}
kb_node       {"id": "pat:demo-hwid-guard"}
kb_neighbors  {"id": "proj:aurora-notes"}
kb_stats      {}
kb_neo        {"cypher": "MATCH (a)-[r:SOLVES]->(b) RETURN a.id AS src, b.id AS dst ORDER BY src, dst LIMIT 10"}
```

- Freshness: there is no cache: after a rebuild the data is visible without a session restart.
  Provenance (`src_file`/`src_line`/`content_hash`/`src_line_id`) is whatever the last rebuild wrote;
  `src_line` is revision-scoped, so it may point at a different line after a merge.
- `kb_sql` is NOT implemented (raw SurrealQL is available through `ask.py sql`). When a store is
  unavailable: `{"error":"store_unavailable", "hint":"tools/start-all.ps1 start (Windows) | tools/start-all.sh (Linux)"}`:
  bring the stack up (§2) and repeat the query.

### 3.3 Which one to pick

- **kb-mcp** (if registered in the MCP client config, §5) is the default for agents: a structured JSON
  contract, a guaranteed read-only guard, no need for shell/uv or the `loader` directory.
- **ask.py** is the universal path from a shell; it is required when you need `sql` (SurrealQL is
  absent from MCP) or MCP is not registered yet.
- **The UI JSON API** is read-only HTTP without passwords, from any HTTP client:
  `GET http://127.0.0.1:8321/api/search?q=binding` (top-15),
  `/api/node?id=proj:aurora-notes`, `/api/neighbors?id=proj:aurora-notes&depth=1` (depth 1..2),
  `/api/graph`, `/api/stats`.

### 3.4 RU search specifics (critical for the found/not-found verdict)

- BM25 is morphological (RU+EN): regular word forms match through stemming.
- Hard forms (the "zayavka" word class, Russian for "request/application order") can miss the BM25 leg; the CONTAINS fallback fires then.
  In `kb_search` you see it in the `contains_used` flag, in `/api/search` in `contains_fallback`.
- Consumer contract (verified 2026-10-28): treat results as relevant ONLY with the fallback off
  (ft > 0); a meaningless query returns a list of fallback rows with `ft=0.0`.
  "Rows matched" ≠ "found".
- `neighbors` returns both incoming and outgoing edges (in `kb_neighbors` they are split out/in by type).

## 4. Correct data ingestion

**The only path allowed for agents:**

1. Collector output → `inbox/<name>/graph/`: files `nodes.jsonl` and `edges.jsonl` following the
   `ONTOLOGY.md` schema.
2. From the root `<repo-root>`: `loader\.venv\Scripts\python.exe tools\merge_inbox.py`
   (an incremental merge into the canonical layer; the canonical layer is never overwritten, the backup
   goes to `runtime\merge-backup\`, the report to `graph/MERGE-REPORT.md`).
3. Validator check: `loader\.venv\Scripts\python.exe loader\validate.py` → `problems=0`.
   The validator is a mandatory gate: it blocks duplicate ids, dangling references and secret-like strings.
4. Store rebuild, from the `loader` directory: `.venv\Scripts\python.exe rebuild_all.py [--skip-embed]`
   (the full pipeline: merge inbox → validate → surreal → embed → neo4j; requires Surreal and Neo4j up,
   and Ollama whenever any Pattern row needs embedding — `--skip-embed` skips that leg).
   The `--skip-embed` flag is for when the Ollama embeddings must not be touched (for example, a parallel
   ingest): new nodes stay without vectors, full-text search is unaffected.
5. Retrievability check: `kb_stats` / `ask.py stats` / `GET /api/stats`, the counters grew;
   `kb_node("<new id>")` returns the node with evidence.
6. Reconciliation check (from `loader/`): `uv run python reconcile.py [--apply] [--store all|surreal|neo4j] [--json FILE] [--quiet]` — canon-driven, dry-run by default; it reports orphans, stale, missing and misplaced rows (`stale_reasons`: `provenance_missing` / `hash_mismatch` / `provenance_mispointed`; also `stale_vectors`, `rows_without_provenance`). Exit codes: `0` clean, `1` differences, `2` error or `--apply` guard refusal (G-1 / G-2, all-or-nothing, nothing deleted). `--apply` removes orphans only.

**Scope of `--apply` and its fail-safe caveat.** The destructive leg can only reach what the loader
created: on SurrealDB the nine node tables plus the relation tables that pass the ownership predicate
`_is_loader_relation_table()` (the table must declare `key`, `evidence`, `props`, `src_file`,
`src_line`, `content_hash`, `src_line_id` **and** its `{table}_uid` unique index, both read from
`INFO FOR TABLE <table>`); on Neo4j the reads and the deletes carry the loader's label predicate
(`WHERE any(l IN labels(n) WHERE l IN $labels)`). A foreign table, node or relationship is never read,
so it can never be classified as an orphan and never enters a delete batch.

The Surreal predicate is *schema-based* and has been verified only against the in-memory test fake.
On a real store whose `INFO FOR TABLE` shape differs from the loader's DDL (different payload,
missing field or index entries, another server version) it returns `False` for **every** relation
table: the leg then deletes nothing in relation tables (fail-safe) **and** silently stops the
legitimately-emptied-table cleanup, while every canon relation edge is reported as `missing` although
it is present — the report reads as "the store is behind the canon" when it is not. Confirm the
predicate against the real server before relying on relation-orphan removal.

**Standing rule:** `reconcile.py --apply` must never be executed against the owner's live SurrealDB
or Neo4j stores.

**Maintenance CLIs** (from `loader/`):

- `uv run python snapshot.py --out FILE [--store all|surreal|neo4j] [--spot N]` — read-only snapshot:
  counts, hash sets, row digests, optional provenance spot check against canon; exit `0` ok / `2` error.
- `uv run python crash_recovery.py --evidence FILE [--skip-embed|--with-embed] [--failpoints a,b]` —
  live crash-recovery procedure (rebuild path only; every rebuild passes `--no-merge`; refuses to start
  on redirect env or a canon-digest change); exit `0` converged / `1` mismatch / `2` error.
- Failpoints (`loader/failpoints.py`, test-only; inert unless the name matches): `KB_FAILPOINT=<name>`
  or `rebuild_all.py --failpoint NAME`; names `before-neo4j` (exit 137), `neo4j-after-wipe`,
  `before-purge` (exit 1).
- Env overrides: `KB_CANON_DIR` (canon root with `nodes/` and `edges/`; default the repo `graph/`),
  `KB_DB` (SurrealDB database, default `kg`), `KB_EVIDENCE_DIR` (test-only: where the autonomous
  reconcile test writes its artifacts).

**Tool defects (do not step on these):**

- `tools/merge_inbox.py` and `loader/rebuild_all.py` have no argument parser: `--help` still runs the
  pipeline, and for `rebuild_all.py` that includes the merge of all pending inboxes into the canonical
  layer. The recognized flags are only `--skip-embed`, `--no-merge` (skips the merge leg entirely, so a
  rebuild never rewrites the canonical layer) and `--failpoint NAME` (test-only crash injection,
  equivalent to `KB_FAILPOINT`). The merge leg runs only when `inbox/*/graph/*.jsonl` matches at least
  one file.
- System python has no `neo4j` driver and breaks the rebuild at the `load_neo4j` step: use ONLY
  `loader\.venv\Scripts\python.exe` (or `uv run python` from the `loader` directory).
- The merge takes ALL pending inboxes at once (it iterates `inbox/*/graph/nodes.jsonl`,
  `inbox/*/graph/nodes/*.jsonl`, `inbox/*/graph/edges.jsonl` and `inbox/*/graph/edges/*.jsonl`), so the
  canonical counter grows beyond one ingest's contribution; that is normal. The merge is idempotent,
  the canonical layer never shrinks.

**Record schema (ONTOLOGY.md + `loader/validate.py`):**

- `id` is snake_case with a kind prefix from the set
  `proj|srv|comp|tech|pat|dos|find|asset|rb|domain`
  (examples: `proj:demo-app`, `pat:demo-hwid-guard`, `find:demo-finding-1`, `comp:demo-app/license-server`).
- A node label is one of 9: `Project, Server, Component, Tech, Pattern, Dossier, Finding, Asset, Runbook`
  (the key properties of each are in a table in ONTOLOGY.md).
- An edge type is one of 12: `HAS_COMPONENT, USES, DEPLOYED_ON, IMPLEMENTED_BY, DOCUMENTED_IN, DISCOVERED_IN,
  SOLVES, PROTECTED_BY, DEPENDS_ON, RELATED_TO, SUPERSEDES, PART_OF`.
- `evidence: [{src, note}]` is REQUIRED at confidence `verified`/`documented` (`src` is a path to a
  project or server file, optionally with a section/line). No evidence, no node. `inferred` needs no
  evidence.
- `confidence`: `verified` (collected straight from project code/documents) | `documented` (from
  project documentation) | `inferred` (derived, needs verification).
- Secrets NEVER go into the graph: the validator scans a deny list plus heuristics, any hit = FAIL.
- The four provenance fields (`src_file`, `src_line`, `content_hash`, `src_line_id`) are written by the
  loaders on the derived side; they are never part of canon and are never hand-edited.
- Dossiers: a file in `dossiers/<area>/`, then a `dos:<id>` node + `PART_OF` / `DOCUMENTED_IN` edges.
- Hand-editing canonical files is a deliberate exception; the standard path is inbox → merge → validate
  → rebuild. Discuss disputed cases with the repository maintainer.

**General final summary md.** Create the final summary as a real markdown file inside this project
tree, on the working branch (e.g. a `final-summary.md` under this project's own records directory for that campaign); in a
git repository with a branch, commit it there so the branch tracks it. The deliverable is that
file with the summary content — a link, shortcut or pointer note to a file in a scratch, temp or
session directory outside the project, or any external path that may later be deleted, is never
an acceptable deliverable.

## 5. The kb-mcp connector

- **What it is:** `loader/kb_mcp.py`, a read-only MCP server on top of FastMCP (stdio, pin
  `mcp>=1.30.0,<2`), wraps the `ask.py` query surface. Exactly five tools: `kb_search, kb_node,
  kb_neighbors, kb_stats, kb_neo`. There are no mutation tools.
- **Registration** (once, manually, a machine administrator action): in the MCP client config →
  `mcp.servers`, add (paths come from your environment):

```json
"kb": {
  "command": "<repo-root>\\loader\\.venv\\Scripts\\python.exe",
  "args": ["<repo-root>\\loader\\kb_mcp.py"]
}
```

  After the config edit, an **MCP client restart** is needed for the tools to appear. An env block is
  not needed: pass files are read at runtime, `SURREAL_URL`/`NEO4J_URI` default to loopback.
  stdio = spawn by the client, no daemon.
  Linux/WSL uses `loader/.venv/bin/python` in the same JSON (`README.md` shows both shapes).
- **Read-only guarantee:** `kb_neo` filters mutations before any connection (a word-boundary block list
  with normalization: `SET` split across a newline/tab/case does not pass; CALL invocations of the
  `db.createLabel`, `apoc.create.*`, `apoc.merge.*` kind are blocked; read procedures and literals with
  "write words" stay allowed). Verified with 13 mutation variants over the wire → `{error:read_only}`.
  Caveat: the guard is a block list, not an allow list; exotic write procedures outside the `db`/`apoc`
  namespaces could theoretically get through, but the store is derived and rebuilt from the canonical
  layer, and Neo4j mutation by agents is forbidden by the taboos (§6). Reconciliation is the
  sanctioned comparison path: `reconcile.py` is canon-driven, dry-run by default, and its
  `--apply` removes orphans only.
- **Tests/checks:** `loader/tests/test_kb_mcp.py` is the live contract suite (needs the stack up:
  `uv run pytest tests/test_kb_mcp.py -q` from `loader/`); the rest of the suite is stub-based:
  `uv run pytest tests --ignore=tests/test_kb_mcp.py -q`. CI runs the stub-based subset only
  (`.github/workflows/ci.yml` ignores `test_kb_mcp.py` and runs the provenance, snapshot, reconcile
  and crash-recovery suites).

## 6. Taboos (critical rules)

- Source projects/servers are read-only; never delete or move files inside the projects.
- Secrets (passwords, tokens, leak dumps) never go into the graph/files/logs; only `<redacted: path>`.
- No manual edits in the databases (a rebuild overwrites everything; the canonical layer is eternal).
  The one sanctioned exception is `loader/reconcile.py --apply`: canon-driven, dry-run by default,
  orphans only (edges before nodes). `stale`, `missing` and `misplaced` rows are reported, never
  deleted, and their remedy is a rebuild.
- Do not mutate Neo4j/`ask.py neo`; a direct `neo4j` connection with writes is forbidden to agents.

Additionally:

- Never expose passwords from `runtime/*.pass` in outputs/logs/reports (read them at runtime).
- Neo4j Browser: http://127.0.0.1:7474/browser/ (for the human; password `runtime/neo4j.pass`). Do NOT
  use Bloom: the license is Aura/commercial only.
- Opening port 8123 in a browser is pointless: it is an API (the root redirects to surrealdb.com).
- Commit/push only with the repository maintainer's explicit permission.

## 7. Pointers

| What | Where |
|---|---|
| Graph schema (labels, edges, evidence/confidence) | `<repo-root>\ONTOLOGY.md` |
| Stack decisions (why SurrealDB + Neo4j, versions, ops findings) | `<repo-root>\ADR-001-stack.md` |
| Quick start and agent mode | `<repo-root>\README.md` |
| Loader modules, reconcile scope/caveat, env overrides | `<repo-root>\loader\README.md` |

Disputed and out-of-scope cases (hand-editing the canonical layer, commits, config edits, mcp 2.x
migration, changing the embed model) escalate to the project maintainer.
