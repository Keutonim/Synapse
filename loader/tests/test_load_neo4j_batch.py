"""Tests for the A2 UNWIND-batched Neo4j load (plan §3.2, Stage 4 RED-first).

GraphDatabase.driver is stubbed (monkeypatch) and tx.run / session.run calls
are captured; nodes/edges come from temporary canonical-shaped JSONL files.
Contract: full wipe per label + constraints stay auto-commit session.run;
node phase + edge phase run as chunked UNWIND statements inside ONE explicit
transaction; SET fields, props json-dump rule, dangling skip and the stdout
line stay identical to the legacy per-row loader.
"""
import json
from pathlib import Path

import pytest

import load_neo4j as LN
import provenance as P


# ------------------------------------------------------------------ fakes

class FakeTx:
    def __init__(self, log):
        self.log = log

    def run(self, query, **kw):
        self.log["tx"].append((query, kw))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.log["committed"] = True
        return False


class FakeSession:
    def __init__(self, log):
        self.log = log

    def run(self, query, **kw):
        self.log["session"].append((query, kw))
        return []

    def begin_transaction(self):
        return FakeTx(self.log)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeDriver:
    def __init__(self, log):
        self.log = log

    def verify_connectivity(self):
        self.log["verify"] = True

    def session(self, database=None):
        self.log["database"] = database
        return FakeSession(self.log)

    def close(self):
        self.log["closed"] = True


@pytest.fixture()
def fake_neo(monkeypatch):
    import neo4j
    log = {"session": [], "tx": [], "committed": False,
           "verify": False, "closed": False, "database": None}
    monkeypatch.setattr(neo4j.GraphDatabase, "driver",
                        lambda uri, auth=None: FakeDriver(log))
    return log


def make_input(monkeypatch, tmp_path, nodes, edges):
    nd, ed = tmp_path / "nodes", tmp_path / "edges"
    nd.mkdir(exist_ok=True)
    ed.mkdir(exist_ok=True)
    (nd / "collected.jsonl").write_text(
        "\n".join(json.dumps(n, ensure_ascii=False) for n in nodes), encoding="utf-8")
    (ed / "collected.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in edges), encoding="utf-8")
    monkeypatch.setattr(LN, "NODES_DIR", nd)
    monkeypatch.setattr(LN, "EDGES_DIR", ed)


def node(i, labels):
    return {"id": f"pat:n{i:04d}", "labels": labels,
            "props": {"name": f"N{i}", "summary": f"s{i}",
                      "tags": ["a", "b"], "meta": {"k": i}},
            "evidence": [{"src": "demo/src/main.py"}], "confidence": "verified"}


def edge(src, dst, t):
    return {"src": src, "type": t, "dst": dst,
            "props": {"note": "n"}, "evidence": [{"src": "demo/e.py"}]}


# ------------------------------------------------------------------ tests

def test_wipe_and_constraints_stay_autocommit(fake_neo, monkeypatch, tmp_path):
    """Test 1: wipe per label + constraints per label run as session.run
    BEFORE the transaction; only node/edge phases go inside tx."""
    make_input(monkeypatch, tmp_path, [node(0, ["Pattern"])], [])
    LN.main()
    session_stmts = [q for q, _ in fake_neo["session"]]
    assert sum("DETACH DELETE n" in q for q in session_stmts) == len(LN.LABELS)
    assert sum("CREATE CONSTRAINT unique_" in q for q in session_stmts) == len(LN.LABELS)
    tx_queries = [q for q, _ in fake_neo["tx"]]
    assert tx_queries and all("UNWIND" in q for q in tx_queries)
    assert fake_neo["committed"] is True
    # the first 2*len(LABELS) session statements are exactly wipe+constraints;
    # fulltext/awaitIndex come only after the transaction
    prefix = session_stmts[:2 * len(LN.LABELS)]
    assert all("DETACH DELETE n" in q or "CREATE CONSTRAINT unique_" in q
               for q in prefix)
    assert not any("FULLTEXT" in q or "awaitIndex" in q for q in prefix)


def test_unwind_node_batches_and_fields(fake_neo, monkeypatch, tmp_path, capsys):
    """Test 2: 1200 nodes across 3 labels -> <=3 node statements, each an
    UNWIND with <=500 rows; SET fields are exactly the 8 legacy fields;
    props values json-dumped per the legacy rule. A single-label 1200 case
    chunks into 500/500/200."""
    nodes = ([node(i, ["Pattern"]) for i in range(400)]
             + [node(1000 + i, ["Tech"]) for i in range(400)]
             + [node(2000 + i, ["Project"]) for i in range(400)])
    make_input(monkeypatch, tmp_path, nodes, [])
    LN.main()
    tx = [(q, kw) for q, kw in fake_neo["tx"] if "CREATE" in q]
    assert len(tx) == 3                                   # one per label group
    expected_first = [node(0, ["Pattern"]), node(1000, ["Tech"]), node(2000, ["Project"])]
    for (q, kw), expected in zip(tx, expected_first):
        assert "UNWIND $rows AS row" in q
        assert len(kw["rows"]) == 400
        r = kw["rows"][0]
        assert set(r) == {"props", "id", "conf", "name", "summary",
                          "stxt", "ev", "kind",
                          "src_file", "src_line", "content_hash", "src_line_id"}
        assert r["content_hash"] == P.content_hash(expected)
        assert isinstance(r["src_line"], int)
        assert json.loads(r["props"]["tags"]) == ["a", "b"]   # json-dump rule
        assert json.loads(r["props"]["meta"]) == expected["props"]["meta"]
        assert r["ev"] == json.dumps(expected["evidence"], ensure_ascii=False)
    q0 = tx[0][0]
    assert "SET n += row.props, n.id=row.id, n.confidence=row.conf," in q0
    assert "n.name=row.name, n.summary=row.summary," in q0
    assert "n.search_txt=row.stxt, n.evidence=row.ev, n.kind=row.kind" in q0
    assert "n.src_file=row.src_file, n.src_line=row.src_line," in q0
    assert "n.content_hash=row.content_hash, n.src_line_id=row.src_line_id" in q0

    # single label, 1200 nodes -> chunks of 500/500/200
    nodes = [node(i, ["Pattern"]) for i in range(1200)]
    make_input(monkeypatch, tmp_path, nodes, [])
    fake_neo["tx"].clear()
    LN.main()
    tx = [(q, kw) for q, kw in fake_neo["tx"] if "CREATE" in q]
    assert len(tx) == 3
    assert [len(kw["rows"]) for _, kw in tx] == [500, 500, 200]
    assert capsys.readouterr().out.strip().endswith(
        "neo4j loaded nodes=1200 edges=0 skipped=0")


def test_edges_grouped_by_type_merge_template(fake_neo, monkeypatch, tmp_path, capsys):
    """Test 3: edges grouped by type; MERGE template per type; row.ev is a
    json string; dangling edges skipped with the legacy counter."""
    nodes = [node(0, ["Pattern"]), node(1, ["Pattern"]), node(2, ["Pattern"])]
    edges = [edge("pat:n0000", "pat:n0001", "SOLVES"),
             edge("pat:n0001", "pat:n0002", "SOLVES"),
             edge("pat:n0000", "pat:n0002", "RELATED_TO"),
             edge("pat:n0002", "pat:nXXXX", "RELATED_TO")]   # dangling dst
    make_input(monkeypatch, tmp_path, nodes, edges)
    LN.main()
    tx = [(q, kw) for q, kw in fake_neo["tx"] if "MERGE" in q]
    assert len(tx) == 2                                     # two edge types
    types = {q.split("MERGE (a)-[r:`")[1].split("`")[0] for q, _ in tx}
    assert types == {"SOLVES", "RELATED_TO"}
    for q, kw in tx:
        assert q.startswith("UNWIND $rows AS row MATCH (a {id: row.src}), "
                            "(b {id: row.dst}) MERGE (a)-[r:`")
        assert q.endswith("]->(b) SET r += row.props, r.evidence = row.ev, "
                          "r.src_file=row.src_file, r.src_line=row.src_line, "
                          "r.content_hash=row.content_hash, r.src_line_id=row.src_line_id")
        row0 = kw["rows"][0]
        assert set(row0) == {"src", "dst", "props", "ev",
                             "src_file", "src_line", "content_hash", "src_line_id"}
        assert isinstance(row0["src_line"], int)
        assert kw["rows"][0]["ev"] == json.dumps(
            edge("pat:n0000", "pat:n0001", "SOLVES")["evidence"], ensure_ascii=False)
    solves_row = [kw for q, kw in tx if "`SOLVES`" in q][0]["rows"][0]
    assert solves_row["content_hash"] == P.content_hash(
        edge("pat:n0000", "pat:n0001", "SOLVES"))
    out = capsys.readouterr().out
    assert "neo4j loaded nodes=3 edges=3 skipped=1" in out


def test_stdout_line_identical_shape(fake_neo, monkeypatch, tmp_path, capsys):
    """Test 4: the final stdout line keeps the legacy format."""
    make_input(monkeypatch, tmp_path, [node(0, ["Pattern"])],
               [edge("pat:n0000", "pat:nXXXX", "USES")])
    LN.main()
    assert "neo4j loaded nodes=1 edges=0 skipped=1" in capsys.readouterr().out


def test_fulltext_index_and_await_once_at_end(fake_neo, monkeypatch, tmp_path):
    """Test 5: pattern_ftx fulltext + db.awaitIndex run once, AFTER the tx."""
    make_input(monkeypatch, tmp_path, [node(0, ["Pattern"])], [])
    LN.main()
    session_stmts = [q for q, _ in fake_neo["session"]]
    ft = [q for q in session_stmts if "CREATE FULLTEXT INDEX pattern_ftx" in q]
    aw = [q for q in session_stmts if "db.awaitIndex('pattern_ftx')" in q]
    assert len(ft) == 1 and len(aw) == 1
    assert session_stmts.index(ft[0]) == 2 * len(LN.LABELS)  # right after wipe+constraints
    assert fake_neo["committed"] is True
    assert fake_neo["closed"] is True


def test_canon_dirs_default_and_kb_canon_dir_override(monkeypatch, tmp_path):
    monkeypatch.delenv("KB_CANON_DIR", raising=False)
    assert LN.NODES_DIR == LN.ROOT / "graph" / "nodes"
    assert LN.EDGES_DIR == LN.ROOT / "graph" / "edges"
    assert LN.canon_dirs() == (LN.NODES_DIR, LN.EDGES_DIR)
    monkeypatch.setenv("KB_CANON_DIR", str(tmp_path))
    assert LN.canon_dirs() == (tmp_path / "nodes", tmp_path / "edges")
