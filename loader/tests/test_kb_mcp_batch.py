"""Tests for the A3+ kb_mcp fan-out collapse (plan §3.4, Stage 6 RED-first).

kb_search / kb_neighbors / kb_stats must pack their BM25/CONTAINS/rel/stats
statements into <=60-statement POSTs over the shared transport while the
{results, contains_used, warnings} contract, RRF 1/(60+rank), per-leg
warning order, ok/conn_fail bookkeeping (STORE_DOWN semantics) and direction
classification stay bit-for-bit identical to the legacy per-leg loops.

Method: LG.rpc / LG.rpc_batch are replaced by a canned responder; the
reference expectations come from verbatim copies of the legacy loops driven
through the same canned data. Collapse = batch_calls counts.
"""
import pytest

import embed as E
import load_graph as LG

TABLES3 = ["project", "tech", "pattern"]
WORDS2 = ["w1", "w2"]
REL_TYPES = ["solves", "uses", "supersedes", "related_to", "documented_in",
             "part_of", "has_component", "implemented_by", "deployed_on",
             "depends_on", "discovered_in", "protected_by"]
ERR_MSG = "canned boom"

ROWS = {
    ("project", "search_txt", "w1"): [{"key": "p1", "name": "P one",
                                       "summary": "s", "labels": ["Project"]}],
    ("tech", "search_en", "w2"): [{"key": "t2", "name": "T two",
                                   "summary": "s", "labels": ["Tech"]}],
}
KN_ROWS = [{"key": "kn1", "name": "KN", "summary": "s", "labels": ["Pattern"],
            "vdist": 0.1}]
CONTAINS_ROWS = {("pattern", "w1"): [{"key": "c1", "name": "C one",
                                      "summary": "s", "labels": ["Pattern"]}]}
NEIGH_ROWS = {("solves", "out"): ["pattern:`p9`"],
              ("uses", "in"): ["tech:`t7`", "tech:`t8`"]}
STATS_COUNTS = {"project": 26, "tech": 65, "pattern": 645}
STATS_CONF = {"project": [{"confidence": "verified", "count": 25},
                          {"confidence": "inferred", "count": 1}]}
STATS_RELS = {"solves": 12, "uses": 40}


class FakeStores:
    """Canned Surreal responder + call recorder for rpc (legacy singles) and
    rpc_batch (A3+ batches)."""

    def __init__(self, err_bm25_leg=None, absent_rels=(), bm25_empty=False,
                 conn_fail_batch=False):
        self.rpc_stmts = []
        self.batch_calls = []
        self.err_bm25_leg = err_bm25_leg
        self.absent_rels = set(absent_rels)
        self.bm25_empty = bm25_empty
        self.conn_fail_batch = conn_fail_batch

    # ---- statement classification
    def _answer(self, stmt):
        if "vector::distance::knn" in stmt:
            return "OK", KN_ROWS
        if "@@" in stmt:
            if self.bm25_empty:
                return "OK", []
            for (tbl, col, w), rows in ROWS.items():
                if f"FROM {tbl} " in stmt and f"{col} @@ \"{w}\"" in stmt:
                    if (tbl, col, w) == self.err_bm25_leg:
                        return "ERR", (f"query error: {ERR_MSG} :: {stmt[:160]}")
                    return "OK", rows
            return "OK", []
        if "CONTAINS" in stmt:
            for (tbl, w), rows in CONTAINS_ROWS.items():
                if f"FROM {tbl} " in stmt and f"CONTAINS \"{w}\"" in stmt:
                    return "OK", rows
            return "OK", []
        for t in REL_TYPES:
            if f"SELECT out FROM `{t}` WHERE in =" in stmt:
                if t in self.absent_rels:
                    return "ERR", f"query error: no table {t} :: {stmt[:160]}"
                return "OK", [{"out": o} for o in NEIGH_ROWS.get((t, "out"), [])]
            if f"SELECT in FROM `{t}` WHERE out =" in stmt:
                if t in self.absent_rels:
                    return "ERR", f"query error: no table {t} :: {stmt[:160]}"
                return "OK", [{"in": i} for i in NEIGH_ROWS.get((t, "in"), [])]
        for t, n in STATS_COUNTS.items():
            if stmt.startswith(f"SELECT count() FROM {t} GROUP ALL"):
                return "OK", [{"count": n}]
        for t, rows in STATS_CONF.items():
            if stmt.startswith(f"SELECT confidence, count() FROM {t} "):
                return "OK", rows
        for t, n in STATS_RELS.items():
            if stmt.startswith(f"SELECT count() FROM {t} GROUP ALL"):
                return "OK", [{"count": n}]
        return "OK", []

    def rpc(self, q):
        self.rpc_stmts.append(q)
        status, payload = self._answer(q)
        if status == "ERR":
            raise RuntimeError(payload)
        if self.conn_fail_batch:
            raise ConnectionRefusedError("[stub] connection refused")
        return [{"result": payload}]

    def rpc_batch(self, stmts, tolerate=False, chunk=60):
        self.batch_calls.append(list(stmts))
        if self.conn_fail_batch:
            if not tolerate:
                raise ConnectionRefusedError("[stub] connection refused")
            return [("CONNFAIL", ConnectionRefusedError("[stub] refused"))] * len(stmts)
        out = []
        for q in stmts:
            status, payload = self._answer(q)
            out.append((status, payload))
        return out


@pytest.fixture()
def kb(monkeypatch):
    import kb_mcp

    def install(**kw):
        fake = FakeStores(**kw)
        monkeypatch.setattr(LG, "rpc", fake.rpc)
        monkeypatch.setattr(LG, "rpc_batch", fake.rpc_batch)
        monkeypatch.setattr(kb_mcp, "TABLES", list(TABLES3))
        monkeypatch.setattr(kb_mcp, "REL_TYPES", list(REL_TYPES))
        monkeypatch.setattr(E, "embed", lambda text: [0.1] * 768)
        monkeypatch.setattr(kb_mcp, "_neo_run", lambda q: [{"ok": 1}])
        return kb_mcp, fake
    yield install


# ------------------------------------------------- legacy reference loops

def _legacy_search_rows():
    """Verbatim pre-A3+ kb_search BM25+CONTAINS walk (returns ranked rows)."""
    scores = {}
    ft_hits = 0
    warnings = []
    ok = conn_fail = 0
    for tbl in TABLES3:
        for col in ("search_txt", "search_en"):
            for w in WORDS2:
                try:
                    ft = LG.rpc(f"SELECT key, name, summary, labels FROM {tbl} "
                                f"WHERE {col} @@ {json_dumps(w)} LIMIT 10;")[0]["result"]
                    ok += 1
                    ft_hits += len(ft)
                    for rank, row in enumerate(ft):
                        e = scores.setdefault(row["key"], [row, 0.0, 0.0])
                        e[1] += 1.0 / (60 + rank)
                except OSError:
                    conn_fail += 1
                except Exception as ex:
                    ok += 1
                    warnings.append(f"BM25 leg failed on {tbl}/{w}: {str(ex)[:100]}")
    del ok, conn_fail
    contains_used = False
    if ft_hits == 0:
        contains_used = True
        for tbl in TABLES3:
            for w in WORDS2:
                try:
                    rows = LG.rpc(f"SELECT key, name, summary, labels FROM {tbl} "
                                  f"WHERE string::lowercase(search_txt) CONTAINS "
                                  f"{json_dumps(w.lower())} LIMIT 10;")[0]["result"]
                    for rank, row in enumerate(rows):
                        e = scores.setdefault(row["key"], [row, 0.0, 0.0])
                        e[1] += 1.0 / (60 + rank)
                except OSError:
                    pass
                except Exception as ex:
                    warnings.append(f"CONTAINS leg failed on {tbl}/{w}: {str(ex)[:100]}")
    vs = ",".join(f"{x:.6f}" for x in [0.1] * 768)
    kn = LG.rpc(f"SELECT key, name, summary, labels, vector::distance::knn() AS vdist "
                f"FROM pattern WHERE embedding <|15,200|> [{vs}];")[0]["result"]
    for rank, row in enumerate(kn):
        k = row["key"]
        entry = scores.setdefault(k, [row, 0.0, 1.0 / (60 + rank)])
        entry[2] = 1.0 / (60 + rank)
    ranked = sorted(scores.values(), key=lambda x: -(x[1] + x[2]))
    return ranked, contains_used, warnings


def json_dumps(v):
    import json
    return json.dumps(v)


def _legacy_neighbors():
    """Verbatim pre-A3+ kb_neighbors walk (incl. _canon_id post-processing)."""
    from kb_mcp import _canon_id
    out_map = {}
    in_map = {}
    ok = conn_fail = 0
    rec = "pattern:`p1`"
    for t in REL_TYPES:
        for side, q in (("out", f"SELECT out FROM `{t}` WHERE in = {rec};"),
                        ("in", f"SELECT in FROM `{t}` WHERE out = {rec};")):
            try:
                rows = LG.rpc(q)[0]["result"]
                ok += 1
            except OSError:
                conn_fail += 1
                continue
            except RuntimeError:
                continue
            for e in rows:
                other = _canon_id(str(e.get(side)))
                (out_map if side == "out" else in_map).setdefault(t, []).append(other)
    del ok, conn_fail
    return out_map, in_map


def _legacy_stats():
    """Verbatim pre-A3+ kb_stats walk."""
    labels = {}
    confidence = {}
    edge_types = {}
    for t in TABLES3:
        r = LG.rpc(f"SELECT count() FROM {t} GROUP ALL;")[0]["result"]
        labels[t] = r[0]["count"] if r else 0
        cr = LG.rpc(f"SELECT confidence, count() FROM {t} "
                    f"GROUP BY confidence;")[0]["result"]
        for row in cr:
            c = row["confidence"]
            confidence[c] = confidence.get(c, 0) + row["count"]
    for t in REL_TYPES:
        try:
            r = LG.rpc(f"SELECT count() FROM {t} GROUP ALL;")[0]["result"]
        except RuntimeError:
            continue
        n = r[0]["count"] if r else 0
        if n:
            edge_types[t] = n
    return labels, confidence, edge_types


# ------------------------------------------------------------------ tests

def test_kb_search_parity_and_collapse(kb):
    """Parity of {results, contains_used, warnings}; BM25 legs ride ONE batch;
    kNN stays a single rpc."""
    kb()                                   # reference loop's own fake
    ranked, cu, _ = _legacy_search_rows()
    m, fake = kb()                         # fresh fake for the batched call
    ref = [{"id": r[0]["key"], "label": (r[0].get("labels") or [None])[0],
            "name": r[0].get("name"), "score": r[1] + r[2],
            "snippet": str(r[0].get("summary") or "")[:140]} for r in ranked]

    res = m.kb_search("w1 w2")
    assert res["results"] == ref
    assert res["contains_used"] is cu is False
    assert res["warnings"] == []
    assert len(fake.batch_calls) == 1                      # one BM25 POST
    assert len(fake.batch_calls[0]) == len(TABLES3) * 2 * len(WORDS2)
    knn = [s for s in fake.rpc_stmts if "vector::distance::knn" in s]
    assert len(knn) == 1                                   # vector leg unchanged


def test_kb_search_err_warning_order_and_connfail_store_down(kb):
    """Mixed ERR: identical warning in statement order; whole-POST connection
    failure -> conn_fail legs -> STORE_DOWN dict preserved."""
    m, fake = kb(err_bm25_leg=("tech", "search_en", "w2"))
    ranked, cu, ref_warnings = _legacy_search_rows()
    res = m.kb_search("w1 w2")
    assert res["warnings"] == ref_warnings
    ref = [{"id": r[0]["key"], "label": (r[0].get("labels") or [None])[0],
            "name": r[0].get("name"), "score": r[1] + r[2],
            "snippet": str(r[0].get("summary") or "")[:140]} for r in ranked]
    assert res["results"] == ref

    m2, fake2 = kb(conn_fail_batch=True)
    res2 = m2.kb_search("w1 w2")
    assert res2 == {"error": "store_unavailable",
                    "hint": "tools/start-all.ps1 start (Windows) | tools/start-all.sh (Linux)"}


def test_kb_neighbors_parity_and_collapse(kb):
    """24 statements -> 1 POST; direction classification server-side kept;
    absent rel table -> silent skip (legacy RuntimeError: continue)."""
    kb(absent_rels=("supersedes",))            # reference loop's own fake
    ref_out, ref_in = _legacy_neighbors()
    m, fake = kb(absent_rels=("supersedes",))  # fresh fake for the batched call
    res = m.kb_neighbors("pat:p1")
    assert res["out"] == {t: sorted(set(v)) for t, v in ref_out.items()}
    assert res["in"] == {t: sorted(set(v)) for t, v in ref_in.items()}
    assert len(fake.batch_calls) == 1
    assert len(fake.batch_calls[0]) == len(REL_TYPES) * 2
    assert fake.rpc_stmts == []                            # zero legacy singles


def test_kb_stats_parity_and_collapse_and_store_down(kb):
    """30 statements -> 1 POST; label/confidence/edge-type aggregation
    identical; absent rel skipped; connection failure -> STORE_DOWN."""
    kb(absent_rels=("supersedes",))            # reference loop's own fake
    ref_labels, ref_conf, ref_edges = _legacy_stats()
    m, fake = kb(absent_rels=("supersedes",))  # fresh fake for the batched call
    res = m.kb_stats()
    assert res["labels"] == ref_labels
    assert res["confidence"] == ref_conf
    assert res["edge_types"] == ref_edges
    assert res["health"] == {"surreal": "ok", "neo4j": "ok"}
    assert len(fake.batch_calls) == 1
    assert len(fake.batch_calls[0]) == len(TABLES3) * 2 + len(REL_TYPES)

    m2, fake2 = kb(conn_fail_batch=True)
    res2 = m2.kb_stats()
    assert res2 == {"error": "store_unavailable",
                    "hint": "tools/start-all.ps1 start (Windows) | tools/start-all.sh (Linux)"}
