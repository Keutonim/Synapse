# ADR-001: Knowledge graph stack

Status: accepted. Dates: initial decision 2026-09, Neo4j backend added same cycle, embedding
model swap 2026-10. This is a language-neutral rewrite of the original decision record; the
operational findings below were all verified hands-on on Windows.

## Decision

- **Canon**: git-versioned JSONL files (`graph/nodes/*.jsonl`, `graph/edges/*.jsonl`) plus
  optional Markdown dossiers, with mandatory evidence paths on every record.
- **Primary engine**: SurrealDB 3.2.4 (single binary in `runtime/`, file backend
  `runtime/data`, loopback :8123). BM25 over all node tables (morphological RU + EN analyzers)
  plus HNSW vectors (768d) over Pattern rows.
- **Embeddings**: Ollama `embeddinggemma:300m` (768d). The client applies the Gemma prompt
  prefixes (`task: search result | query: ` / `title: none | text: `); stored
  `embedding_sha` is model-aware: sha256(model + text), so a model swap only re-embeds stale
  rows. An earlier candidate (`embeddinggemma-2:270m`) was not runnable on Windows at decision
  time (MLX-only build); switching back is a one-line tag change since prefixes and dimensionality
  match. The same "hash the inputs, store the hash" precedent now covers provenance: every derived
  record carries `content_hash` (sha256 over the canonical JSON of the parsed canon record,
  `HASH_ALGO = "sha256-canonjson-v1"`) and the stable `src_line_id`, next to the model-aware
  `embedding_sha`.
- **Loading**: deterministic, **no LLM extraction**. `loader/validate.py` gates every rebuild
  (schema, duplicate ids, edge endpoints, secret scan). Both loaders stamp provenance (`src_file`,
  `src_line`, `content_hash`, `src_line_id`) on every row they write, and
  `loader/reconcile.py` compares the stores with canon expectations.
- **Second backend**: Neo4j Community Edition 2026.07.1 on the same canon (bolt 7687, http 7474,
  loopback). Role split: Surreal = hybrid BM25 + kNN search surface; Neo4j = structural
  traversals (neighbors, SOLVES chains, cycles), read-only for agents. Both stores are derived
  and rebuilt in seconds by `loader/rebuild_all.py`. Neo4j nodes and relationships carry the same
  four provenance fields as the SurrealDB rows.

## Why not the alternatives (evaluated hands-on, 09/2026)

- **Neo4j (+ Graphiti) as the primary store**: Graphiti relies on LLM structured output, which
  small local models break, risking hallucinated nodes. Accuracy is the priority here, so
  LLM extraction is deliberately excluded from the main path. Neo4j remains valuable as a
  traversal backend, which is how it is used.
- **Letta**: agent memory server (V1 retired), not a knowledge base; also Docker-only.
- **Kuzu**: repository archived (10/2025); verified live that 0.11.3 creates no vector index
  with any syntax. Unusable as a foundation.
- **Memgraph**: Windows only via Docker/WSL; mixed BSL/MEL licensing (not OSS).
- **Apache AGE**: active, but no released Windows binaries (source only).
- **NetworkX / sqlite-graph**: no ACID or Cypher frontend; toy-grade for this workload.

SurrealDB won the primary slot: actively developed, one executable, document + graph + vector +
fulltext in one engine, plain REST (no ws dependencies in the loader), portable data files.
Its weaker Cypher story (RELATE instead of Cypher) is isolated inside `loader/load_graph.py`;
canon never depends on engine-specific syntax. The Surreal-specific declarations — including the
four `option<...>` provenance fields on every node and relation table — live in
`loader/load_graph.py`.

## Operational findings: running Neo4j CE on Windows from an unpacked distribution

Recorded for future reconfigurations (each cost real debugging time):

- The server's real main class is `org.neo4j.server.Neo4jCommunity`, launched as
  `java -cp "<home>\lib\*" org.neo4j.server.Neo4jCommunity --home-dir=<home>
  --config-dir=<home>\conf --console-mode`. `CommunityBootstrapper` / `EntryPoint` have no
  public main, and the Neo4j-Management module misresolves directories outside the official
  zip layout.
- `neo4j-admin` and the server honor the **NEO4J_HOME** env var, not `-Dapp.home`.
- `dbms set-initial-password` writes `<NEO4J_HOME>/data/dbms/auth.ini`, which is consumed only
  during the FIRST bootstrap of the system database; otherwise the default `neo4j/neo4j`
  password stays active with CredentialsExpired. Sequence strictly: empty data dir ->
  set-initial-password -> start.
- A Community noarch RPM unpacks fine with Windows `tar.exe` (libarchive reads RPM). Use the
  `lib`/`conf`/`web`/`labs` (incl. APOC core) from the unpacked distribution; keep `data`,
  `run`, `logs` local. RPM-derived configs carry Linux paths (`/etc/neo4j`) that crash the
  Windows boot with IllegalState - replace them; the `server.metrics.enabled` key is invalid in
  2026.07.
- Run it detached (hidden child process) so a calling agent never hangs on console handles;
  see `tools/neo4j.ps1`.

## Reassessment triggers

Temporal episodes (would add graphiti-core from PyPI against the same Neo4j, with LLM
extraction enabled only behind an explicit API key of a capable model), or a migration to a
shared server.
