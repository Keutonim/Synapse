# kbloader

Python package skeleton for the Synapse loader pipeline (see the repository root README.md
and `loader/` scripts: rebuild_all.py, validate.py, ask.py, kb_mcp.py).

## Pipeline modules

| module | role |
|---|---|
| `validate.py` | accuracy gate over canon (schema, id namespaces, evidence, secret scan) |
| `load_graph.py` | canon -> SurrealDB; stamps provenance on every document and relation |
| `embed.py` | embeddings for Pattern rows with a stale `embedding_sha` |
| `load_neo4j.py` | canon -> Neo4j; stamps provenance on every node and relationship |
| `rebuild_all.py` | one-shot rebuild: merge -> validate -> SurrealDB -> embed -> Neo4j |
| `provenance.py` | canonical JSON, `content_hash`, `src_line_id`, `HASH_ALGO = "sha256-canonjson-v1"` |
| `snapshot.py` | read-only store snapshot (counts, hash sets, row digests, `--spot N`) |
| `reconcile.py` | canon-driven reconciliation; dry-run by default, `--apply` removes orphans only |
| `crash_recovery.py` | live crash-recovery procedure (always passes `--no-merge`) |
| `failpoints.py` | test-only crash injection behind `KB_FAILPOINT` |

## Environment overrides

| variable | default | purpose |
|---|---|---|
| `KB_CANON_DIR` | unset -> `<repo-root>/graph` | canon root containing `nodes/` and `edges/`; used by tests |
| `KB_DB` | `kg` | SurrealDB database name (reaches both the HTTP header and the DDL) |
| `KB_FAILPOINT` | unset | test-only crash injection; inert unless it equals a failpoint name |
| `KB_EVIDENCE_DIR` | unset | test-only: where the autonomous reconcile test writes its A3 artifacts |

## Reconciliation

```
uv run python reconcile.py [--apply] [--store all|surreal|neo4j] [--json FILE] [--quiet]
```

Canon-driven: the canon alone decides what an orphan is; there is no store-to-store comparison and
no healing, and canon is never written. Exit codes: `0` no differences, `1` differences found,
`2` usage/connection error or an `--apply` guard refusal (nothing deleted). A canon-present row is
never an orphan and never deleted: it is reported as `stale` with a reason in the additive
`stale_reasons` map (`provenance_missing` / `hash_mismatch` / `provenance_mispointed`), and its
remedy is a rebuild. `src_line` is revision-scoped and never compared for equality.
