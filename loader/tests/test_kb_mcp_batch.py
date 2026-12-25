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
import hashlib

import pytest

import embed as E
import load_graph as LG

TABLES3 = ["project", "tech", "pattern"]
WORDS2 = ["w1", "w2"]
REL_TYPES = ["solves", "uses", "supersedes", "related_to", "documented_in",
             "part_of", "has_component", "implemented_by", "deployed_on",
             "depends_on", "discovered_in", "protected_by"]
ERR_MSG = "canned boom"

PROV_KEYS = ("src_line_id", "src_file", "src_line", "content_hash")
# the reference loop must issue the same statement text as kb_mcp (WP6), because
# the canned ERR warning embeds the statement prefix
LEGACY_PROJ = "key, name, summary, labels, src_file, src_line, content_hash, src_line_id"


def _row(key, name, summary, labels, src_file="graph/nodes/demo.jsonl", src_line=1,
         extra=None):
    """Canned store row carrying the four provenance fields (WP2/WP6)."""
    chash = hashlib.sha256(f"{src_file}#{key}#{src_line}".encode("utf-8")).hexdigest()
    row = {"key": key, "name": name, "summary": summary, "labels": labels,
           "src_file": src_file, "src_line": src_line, "content_hash": chash,
           "src_line_id": f"{src_file}#{key}@{chash[:16]}"}
    if extra:
        row.update(extra)
    return row


def _edge_row(t, side, other):
    src_file = f"graph/edges/{t}.jsonl"
    key = f"{t}|{side}|{other}"
    chash = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return {side: other, "key": key, "src_file": src_file, "src_line": 1,
            "content_hash": chash, "src_line_id": f"{src_file}#{key}@{chash[:16]}"}


ROWS = {
    ("project", "search_txt", "w1"): [_row("p1", "P one", "s", ["Project"], src_line=1)],
    ("tech", "search_en", "w2"): [_row("t2", "T two", "s", ["Tech"], src_line=2)],
}
KN_ROWS = [_row("kn1", "KN", "s", ["Pattern"], src_line=3, extra={"vdist": 0.1})]
CONTAINS_ROWS = {("pattern", "w1"): [_row("c1", "C one", "s", ["Pattern"], src_line=4)]}
NEIGH_ROWS = {("solves", "out"): ["pattern:`p9`"],
              ("uses", "in"): ["tech:`t7`", "tech:`t8`"]}
NODE_ROWS = {"pattern:`p1`": _row("pat:p1", "P one", "s", ["Pattern"], src_line=3,
                                   extra={"props": {"name": "P one"},
                                          "evidence": [{"src": "demo/x.py"}],
                                          "confidence": "verified"})}


def _ref_item(r):
    row = r[0]
    return {"id": row["key"], "label": (row.get("labels") or [None])[0],
            "name": row.get("name"), "score": r[1] + r[2],
            "snippet": str(row.get("summary") or "")[:140],
            "provenance": {k: row.get(k) for k in PROV_KEYS}}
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
        if stmt.startswith("SELECT * OMIT embedding FROM"):
            rec = stmt.split("FROM ", 1)[1].strip().rstrip(";")
            return "OK", ([NODE_ROWS[rec]] if rec in NODE_ROWS else [])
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
            # projection-independent: matches both the legacy and the widened
            # (WP6) direction-classified statements
            if f"FROM `{t}` WHERE in =" in stmt:
                if t in self.absent_rels:
                    return "ERR", f"query error: no table {t} :: {stmt[:160]}"
                return "OK", [_edge_row(t, "out", o)
                              for o in NEIGH_ROWS.get((t, "out"), [])]
            if f"FROM `{t}` WHERE out =" in stmt:
                if t in self.absent_rels:
                    return "ERR", f"query error: no table {t} :: {stmt[:160]}"
                return "OK", [_edge_row(t, "in", i)
                              for i in NEIGH_ROWS.get((t, "in"), [])]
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
                    ft = LG.rpc(f"SELECT {LEGACY_PROJ} FROM {tbl} "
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
                    rows = LG.rpc(f"SELECT {LEGACY_PROJ} FROM {tbl} "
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
    kn = LG.rpc(f"SELECT {LEGACY_PROJ}, vector::distance::knn() AS vdist "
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
    ref = [_ref_item(r) for r in ranked]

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
    ref = [_ref_item(r) for r in ranked]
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


# ------------------------------------------------- WP6 provenance (plan D7)

def test_kb_search_items_carry_provenance(kb):
    m, fake = kb()
    res = m.kb_search("w1 w2")
    assert res["results"]
    for item in res["results"]:
        assert set(item["provenance"]) == set(PROV_KEYS)
        assert item["provenance"]["src_file"].startswith("graph/nodes/")
        assert isinstance(item["provenance"]["src_line"], int)
        assert len(item["provenance"]["content_hash"]) == 64
        assert item["provenance"]["src_line_id"].startswith(item["provenance"]["src_file"])


def test_kb_search_projections_select_the_four_fields(kb):
    m, fake = kb()
    m.kb_search("w1 w2")
    stmts = [s for call in fake.batch_calls for s in call] + fake.rpc_stmts
    legs = [s for s in stmts if "@@" in s or "CONTAINS" in s or "knn" in s]
    assert legs
    for s in legs:
        for f in PROV_KEYS:
            assert f in s, f"{f} missing from {s[:90]}"


def test_kb_node_carries_the_four_fields_plus_a_provenance_object(kb):
    m, fake = kb()
    res = m.kb_node("pat:p1")
    assert set(res["provenance"]) == set(PROV_KEYS)
    for f in PROV_KEYS:
        assert res[f] == res["provenance"][f]
    assert "embedding" not in res
    assert res["props"] == {"name": "P one"}


def test_kb_node_not_found_and_store_down_shapes_unchanged(kb):
    m, fake = kb()
    assert m.kb_node("pat:no-such-node") == {"error": "not_found", "id": "pat:no-such-node"}
    m2, fake2 = kb(conn_fail_batch=True)
    assert m2.kb_node("pat:p1") == {"error": "store_unavailable",
                                    "hint": "tools/start-all.ps1 start (Windows) | "
                                            "tools/start-all.sh (Linux)"}


def test_kb_neighbors_keeps_out_in_and_gains_sorted_edges(kb):
    m, fake = kb()
    res = m.kb_neighbors("pat:p1")
    assert res["id"] == "pat:p1"
    assert res["out"] == {"solves": ["pat:p9"]}
    assert res["in"] == {"uses": ["tech:t7", "tech:t8"]}
    edges = res["edges"]
    assert [e["direction"] for e in edges] == ["in", "in", "out"]
    keys = [(e["direction"], e["type"], e["src"], e["dst"]) for e in edges]
    assert keys == sorted(keys)
    for e in edges:
        assert set(e) == {"type", "direction", "src", "dst", "provenance"}
        assert set(e["provenance"]) == set(PROV_KEYS)
        if e["direction"] == "out":
            assert e["src"] == "pat:p1"
        else:
            assert e["dst"] == "pat:p1"


def test_kb_neighbors_store_down_shape_unchanged(kb):
    m, fake = kb(conn_fail_batch=True)
    assert m.kb_neighbors("pat:p1") == {
        "error": "store_unavailable",
        "hint": "tools/start-all.ps1 start (Windows) | tools/start-all.sh (Linux)"}
