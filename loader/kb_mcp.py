"""kb-mcp: read-only MCP connector for the Synapse knowledge base.

Exposes the ask.py query surface as MCP tools over stdio (plan Phase 3 / §3.7):
  kb_search(text, limit=12)  hybrid RU/EN BM25 + kNN, RRF 1/(60+rank), CONTAINS fallback
  kb_node(id)                full record minus embedding (props + evidence + confidence)
  kb_neighbors(id)           in/out edges grouped by type, canonical prefixed ids
  kb_stats()                 label/confidence/edge-type counts + store health
  kb_neo(cypher)             read-only Cypher pass-through (A13 guard, CALL-writes blocked)

Rails:
  * READ-ONLY: no mutation tools, no kb_sql (not implemented by design); kb_neo rejects
    writes before any connection is opened.
  * Per-query connections (fresh Surreal REST call / fresh Neo4j driver each
    time) -> rebuild output is visible immediately, no restart, no stale cache.
  * Secrets: runtime/surreal.pass and runtime/neo4j.pass are read into the
    request at runtime (existing load_graph/ask.py pattern); values are never
    printed, logged, or returned.
  * stdio is the protocol channel: diagnostics go into result payloads
    ("warnings") or stderr, never stray stdout. UTF-8 end to end (RU text is
    JSON data, never shell argv).

Transport: FastMCP stdio (mcp>=1.30,<2; mcp 2.x renamed FastMCP -> MCPServer).
U6 probe 2026-11-19: SDK import + stdio handshake + RU UTF-8 roundtrip verified
on the machine interpreter 3.14.7 and on the loader venv 3.12.14.

Run: uv run python kb_mcp.py   (spawned per-client by the agent, no daemon)
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import load_graph as LG  # noqa: E402
import embed as E  # noqa: E402
from ask import REL_TYPES, clean_query  # noqa: E402

from mcp.server.fastmcp import FastMCP  # noqa: E402

TABLES = list(LG.TABLE.values())
STORE_DOWN = {"error": "store_unavailable",
              "hint": "tools/start-all.ps1 start (Windows) | tools/start-all.sh (Linux)"}

# D7: the four stored provenance fields and the widened projections
PROV_KEYS = ("src_line_id", "src_file", "src_line", "content_hash")
SEARCH_PROJ = "key, name, summary, labels, src_file, src_line, content_hash, src_line_id"
NEIGH_PROJ = "key, src_file, src_line, content_hash, src_line_id"


def _prov(row: dict) -> dict:
    """Uniform provenance object: exactly the four keys (D7)."""
    return {"src_line_id": row.get("src_line_id"), "src_file": row.get("src_file"),
            "src_line": row.get("src_line"), "content_hash": row.get("content_hash")}

mcp = FastMCP("kb-mcp")

# reverse of load_graph._PREFIX_TABLE, first prefix wins (asset/domain -> asset)
_TABLE_PREFIX: dict[str, str] = {}
for _pfx, _tbl in LG._PREFIX_TABLE.items():
    _TABLE_PREFIX.setdefault(_tbl, _pfx)


def _canon_id(rec: str) -> str:
    """Surreal record id ('pattern:`demo-hwid-guard`') -> canonical id ('pat:demo-hwid-guard')."""
    s = rec.strip().replace("`", "").replace("\u27e8", "").replace("\u27e9", "")
    table, sep, key = s.partition(":")
    if not sep:
        return rec
    pfx = _TABLE_PREFIX.get(table)
    return f"{pfx}:{key}" if pfx else rec


# --------------------------------------------------------------- neo4j guard

# A13 (ask.py cmd_neo): word-boundary match with string literals removed blocks
# formatted writes ("SET\n x=1", tabs, mixed case) without false-positiving on
# read-only literals like WHERE name CONTAINS 'remove'.
_LITERALS = re.compile(r"'([^'\\]|\\.)*'|\"([^\"\\]|\\.)*\"")
_WRITE_WORDS = re.compile(r"\b(create|merge|delete|detach|set|drop|remove)\b")
# CALL-with-writes extension: db.createLabel / apoc.create.* / apoc.merge.* etc.
# (camelCase procedure names defeat \bcreate\b; read procedures such as
# db.index.fulltext.queryNodes or db.awaitIndex stay allowed).
_CALL_WRITE = re.compile(
    r"\bcall\s+(?:apoc|db)\.[\w.]*?(create|merge|delete|drop|remove|set|write|mutate)")


def is_readonly_cypher(cypher: str) -> bool:
    """True when the query contains no write clause (A13 guard + CALL-writes)."""
    stripped = _LITERALS.sub("", cypher.lower())
    if _WRITE_WORDS.search(stripped):
        return False
    if _CALL_WRITE.search(stripped):
        return False
    return True


def _neo_run(cypher: str) -> list[dict]:
    """Fresh driver per query (no long-lived cache); flattens like ask.py cmd_neo."""
    from neo4j import GraphDatabase

    pw = os.environ.get("NEO4J_PASS") or \
        (ROOT / "runtime" / "neo4j.pass").read_text(encoding="utf-8").strip()
    uri = os.environ.get("NEO4J_URI", "bolt://127.0.0.1:7687")
    timeout = float(os.environ.get("KB_NEO_TIMEOUT", "5"))
    # neo4j 6.x: max_retry_time was removed -> max_transaction_retry_time
    drv = GraphDatabase.driver(uri, auth=("neo4j", pw),
                               connection_timeout=timeout,
                               max_transaction_retry_time=timeout)
    try:
        with drv.session(database="neo4j") as s:
            recs = s.run(cypher)
            names = list(recs.keys()) or []
            rows = []
            for rec in recs:
                row = {}
                for k in names:
                    v = rec[k]
                    if isinstance(v, dict):  # node/relationship -> flatten id/props
                        row[k] = {kk: str(vv)[:200] for kk, vv in v.items()}
                    else:
                        row[k] = v
                rows.append(row)
        # plain JSON types only (Node/Path/Temporal -> str), UTF-8 preserved
        return json.loads(json.dumps(rows, ensure_ascii=False, default=str))
    finally:
        drv.close()


# ------------------------------------------------------------------- tools

@mcp.tool()
def kb_search(text: str, limit: int = 12) -> dict:
    """Hybrid KB search: RU/EN BM25 stems + Pattern kNN, RRF-merged (1/(60+rank)).

    Ports ask.py cmd_search. When BM25 finds nothing (kb_ru stemming is unstable
    on some forms, e.g. «заявка»), retries with case-insensitive CONTAINS and
    sets contains_used. Returns {results: [{id,label,name,score,snippet,provenance}],
    contains_used, warnings}; every item carries provenance =
    {src_line_id, src_file, src_line, content_hash} (the canon line it came
    from). store down -> {error: store_unavailable, hint}.
    """
    words = list(dict.fromkeys(clean_query(text).split()))[:6]
    scores: dict[str, list] = {}
    ft_hits = 0
    warnings: list[str] = []
    ok = conn_fail = 0
    # A3+: BM25 legs keep their exact statement texts and ride tolerate
    # batches (<=60 statements per POST); the per-statement walk order ==
    # legacy loop order, so warnings, RRF ranks and the ok/conn_fail
    # bookkeeping (and thus STORE_DOWN semantics) are preserved bit-for-bit.
    legs = []
    for tbl in TABLES:
        for col in ("search_txt", "search_en"):
            for w in words:
                legs.append((tbl, w, f"SELECT {SEARCH_PROJ} FROM {tbl} "
                                     f"WHERE {col} @@ {json.dumps(w)} LIMIT 10;"))
    try:
        results = LG.rpc_batch([q for _tbl, _w, q in legs], tolerate=True)
    except Exception as ex:
        results = [("CONNFAIL", ex)] * len(legs)
    for (tbl, w, _q), (status, payload) in zip(legs, results):
        if status == "OK":
            ok += 1
            ft = payload
            ft_hits += len(ft)
            for rank, row in enumerate(ft):
                e = scores.setdefault(row["key"], [row, 0.0, 0.0])
                e[1] += 1.0 / (60 + rank)
        elif status == "ERR":
            ok += 1
            warnings.append(f"BM25 leg failed on {tbl}/{w}: {str(payload)[:100]}")
        else:
            conn_fail += 1
    if ok == 0 and conn_fail > 0:
        return dict(STORE_DOWN)
    contains_used = False
    if ft_hits == 0:
        contains_used = True
        legs = []
        for tbl in TABLES:
            for w in words:
                legs.append((tbl, w, f"SELECT {SEARCH_PROJ} FROM {tbl} "
                                     f"WHERE string::lowercase(search_txt) CONTAINS "
                                     f"{json.dumps(w.lower())} LIMIT 10;"))
        try:
            results = LG.rpc_batch([q for _tbl, _w, q in legs], tolerate=True)
        except Exception as ex:
            results = [("CONNFAIL", ex)] * len(legs)
        for (tbl, w, _q), (status, payload) in zip(legs, results):
            if status == "OK":
                rows = payload
                for rank, row in enumerate(rows):
                    e = scores.setdefault(row["key"], [row, 0.0, 0.0])
                    e[1] += 1.0 / (60 + rank)
            elif status == "ERR":
                warnings.append(f"CONTAINS leg failed on {tbl}/{w}: {str(payload)[:100]}")
            # CONNFAIL -> silent, legacy `except OSError: pass`
        if not scores and conn_fail > 0:
            return dict(STORE_DOWN)
    try:
        q_prefix, _ = E.prefixes(E.MODEL)
        vec = E.embed(q_prefix + text)
        vs = ",".join(f"{x:.6f}" for x in vec)
        kn = LG.rpc(f"SELECT {SEARCH_PROJ}, vector::distance::knn() AS vdist "
                    f"FROM pattern WHERE embedding <|15,200|> [{vs}];")[0]["result"]
        for rank, row in enumerate(kn):
            k = row["key"]
            entry = scores.setdefault(k, [row, 0.0, 1.0 / (60 + rank)])
            entry[2] = 1.0 / (60 + rank)
    except Exception as ex:
        warnings.append(f"vector leg failed (run embed.py first): {str(ex)[:140]}")
    ranked = sorted(scores.values(), key=lambda x: -(x[1] + x[2]))[:limit]
    results = []
    for row, sft, svn in ranked:
        labs = row.get("labels") or []
        results.append({
            "id": row.get("key"),
            "label": labs[0] if labs else None,
            "name": row.get("name"),
            "score": sft + svn,
            "snippet": str(row.get("summary") or "")[:140],
            "provenance": _prov(row),
        })
    return {"results": results, "contains_used": contains_used, "warnings": warnings}


@mcp.tool()
def kb_node(id: str) -> dict:
    """Full canonical record by prefixed id (e.g. 'pat:demo-hwid-guard').

    Returns the store row without the embedding vector: key, labels, props,
    evidence[], confidence, name, summary plus the four provenance fields
    (src_file, src_line, content_hash, src_line_id) and a top-level
    provenance object with exactly those four keys. Missing ->
    {error: not_found}; store down -> {error: store_unavailable, hint}.
    """
    try:
        rec = LG.rid(id)
    except RuntimeError as ex:
        return {"error": "invalid_id", "detail": str(ex)[:200]}
    try:
        rows = LG.rpc(f"SELECT * OMIT embedding FROM {rec};")[0]["result"]
    except OSError:
        return dict(STORE_DOWN)
    except RuntimeError as ex:
        return {"error": "query_error", "detail": str(ex)[:300]}
    if not rows:
        return {"error": "not_found", "id": id}
    row = dict(rows[0])
    row["provenance"] = _prov(row)
    return row


@mcp.tool()
def kb_neighbors(id: str) -> dict:
    """Edges touching a node, separated by direction and type (A1-corrected).

    Direction is classified server-side (Surreal record-id equality), never by
    client-side string comparison. Returns {id, out: {type: [ids]}, in: {type:
    [ids]}, edges: [{type, direction, src, dst, provenance}]} with canonical
    prefixed ids; edges is sorted by (direction, type, src, dst) and each
    entry carries the edge's provenance object. store down -> store_unavailable.
    """
    try:
        rec = str(LG.rid(id))
    except RuntimeError as ex:
        return {"error": "invalid_id", "detail": str(ex)[:200]}
    out: dict[str, list[str]] = {}
    ins: dict[str, list[str]] = {}
    edges: list[dict] = []
    ok = conn_fail = 0
    # A3+: the 24 direction-classified statements (12 rel types x in/out,
    # server-side WHERE in/out = rec kept verbatim) ride ONE tolerate batch;
    # walk order == legacy loop order -> identical dedupe inputs and counters.
    legs = []
    for t in REL_TYPES:
        legs.append((t, "out", f"SELECT {NEIGH_PROJ}, out FROM `{t}` WHERE in = {rec};"))
        legs.append((t, "in", f"SELECT {NEIGH_PROJ}, in FROM `{t}` WHERE out = {rec};"))
    try:
        results = LG.rpc_batch([q for _t, _side, q in legs], tolerate=True)
    except Exception as ex:
        results = [("CONNFAIL", ex)] * len(legs)
    for (t, side, _q), (status, payload) in zip(legs, results):
        if status == "OK":
            ok += 1
            for e in payload:
                other = _canon_id(str(e.get(side)))
                (out if side == "out" else ins).setdefault(t, []).append(other)
                edges.append({"type": t, "direction": side,
                              "src": id if side == "out" else other,
                              "dst": other if side == "out" else id,
                              "provenance": _prov(e)})
        elif status == "ERR":
            continue  # relation table absent yet (ask.py parity)
        else:
            conn_fail += 1
    if ok == 0 and conn_fail > 0:
        return dict(STORE_DOWN)
    uniq, seen = [], set()
    for e in sorted(edges, key=lambda x: (x["direction"], x["type"], x["src"], x["dst"])):
        k = (e["direction"], e["type"], e["src"], e["dst"])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(e)
    return {"id": id,
            "out": {t: sorted(set(v)) for t, v in out.items()},
            "in": {t: sorted(set(v)) for t, v in ins.items()},
            "edges": uniq}


@mcp.tool()
def kb_stats() -> dict:
    """Counts per label / confidence / edge type plus store health.

    Reads the live stores per query, so a rebuild is reflected without restart.
    Returns {labels, confidence, edge_types, health: {surreal, neo4j}};
    Surreal down -> store_unavailable (Neo4j down is reported in health).
    """
    labels: dict[str, int] = {}
    confidence: dict[str, int] = {}
    edge_types: dict[str, int] = {}
    try:
        # A3+: all 30 statements (9 count + 9 confidence + 12 rel counts) ride
        # ONE tolerate batch; walk order == legacy loop order.
        legs = []
        for t in TABLES:
            legs.append(("count", t, f"SELECT count() FROM {t} GROUP ALL;"))
            legs.append(("conf", t, f"SELECT confidence, count() FROM {t} "
                                    f"GROUP BY confidence;"))
        for t in REL_TYPES:
            legs.append(("rel", t, f"SELECT count() FROM {t} GROUP ALL;"))
        try:
            results = LG.rpc_batch([q for _k, _t, q in legs], tolerate=True)
        except OSError:
            return dict(STORE_DOWN)
        for (kind, t, _q), (status, payload) in zip(legs, results):
            if status == "CONNFAIL":
                return dict(STORE_DOWN)
            if status == "ERR":
                if kind == "rel":
                    continue  # relation table absent
                raise RuntimeError(payload)  # legacy: node-table failure propagated
            if kind == "count":
                labels[t] = payload[0]["count"] if payload else 0
            elif kind == "conf":
                for row in payload:
                    c = row["confidence"]
                    confidence[c] = confidence.get(c, 0) + row["count"]
            else:
                n = payload[0]["count"] if payload else 0
                if n:
                    edge_types[t] = n
    except OSError:
        return dict(STORE_DOWN)
    health = {"surreal": "ok", "neo4j": "ok"}
    try:
        _neo_run("RETURN 1 AS ok")
    except Exception:
        health["neo4j"] = "down"
    return {"labels": labels, "confidence": confidence,
            "edge_types": edge_types, "health": health}


@mcp.tool()
def kb_neo(cypher: str) -> dict:
    """Read-only Cypher against Neo4j (second backend, same canonical data).

    Mutations (CREATE/MERGE/DELETE/DETACH/SET/DROP/REMOVE, newline/tab/case
    bypass variants, CALL-with-writes) are rejected BEFORE connecting:
    {error: read_only}. Reads return {rows: [...]}; store down ->
    store_unavailable; bad query -> {error: query_error}.
    """
    if not is_readonly_cypher(cypher):
        return {"error": "read_only",
                "hint": "kb_neo is READ-ONLY (store is rebuilt from canonical files)"}
    from neo4j.exceptions import ServiceUnavailable
    try:
        rows = _neo_run(cypher)
    except (OSError, ServiceUnavailable):
        return dict(STORE_DOWN)
    except Exception as ex:
        return {"error": "query_error", "detail": str(ex)[:300]}
    return {"rows": rows}


def main() -> None:
    """stdio transport: spawned per-client by the agent, no daemon."""
    mcp.run()


if __name__ == "__main__":
    main()