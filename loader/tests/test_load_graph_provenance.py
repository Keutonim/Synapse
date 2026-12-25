"""WP2 tests: provenance stamping in the SurrealDB loader.

Contract (plan D1/D3/D-6/D-10, WP2): every Surreal write carries the four
provenance fields; the schema declares them `option<...>` (so a row written
before they existed stays updatable); the DDL is parameterised by KB_DB; the
canon root honours KB_CANON_DIR; defaults stay byte-identical.
"""
import importlib
import json
import re

import pytest

import load_graph as LG
import provenance as P

FOUR = ("src_file", "src_line", "content_hash", "src_line_id")
TYPES = {"src_file": "option<string>", "src_line": "option<int>",
         "content_hash": "option<string>", "src_line_id": "option<string>"}
NODE_TABLES = list(LG.TABLE.values())


class Recorder:
    """Records every statement the loader issues through rpc / rpc_batch."""

    def __init__(self):
        self.stmts = []

    def rpc(self, q):
        self.stmts.append(q)
        if q.startswith("INFO FOR DB"):
            return [{"result": {"tables": {t: {} for t in NODE_TABLES}}}]
        if q.startswith("INFO FOR TABLE"):
            return [{"result": {"indexes": {}}}]
        return [{"result": []}]

    def rpc_batch(self, stmts, tolerate=False, chunk=60):
        self.stmts.extend(stmts)
        return [("OK", []) for _ in stmts]


def field_type(text, field, table):
    m = re.search(rf"DEFINE FIELD OVERWRITE\s+{field}\s+ON\s+{table}\s+TYPE\s+([^;]+);", text)
    return m.group(1).strip() if m else None


def fixture_node():
    return {"id": "pat:fixture-a", "labels": ["Pattern"],
            "props": {"name": "Fixture A", "summary": "привязка лицензии"},
            "evidence": [{"src": "demo/fixture/a.py"}], "confidence": "verified"}


def fixture_edge():
    return {"src": "pat:fixture-a", "type": "IMPLEMENTED_BY", "dst": "tech:fixture-b",
            "props": {"note": "n"}, "evidence": [{"src": "demo/fixture/e.py"}]}


def upsert_content(stmt):
    return json.loads(stmt.split(" MERGE ", 1)[1].rstrip().rstrip(";"))


def relate_content(stmt):
    return json.loads(stmt.split(" CONTENT ", 1)[1].rstrip().rstrip(";"))


# ------------------------------------------------------------------ schema

def test_schema_declares_the_four_option_fields_on_every_node_table(monkeypatch):
    rec = Recorder()
    monkeypatch.setattr(LG, "rpc", rec.rpc)
    LG.schema()
    text = "\n".join(rec.stmts)
    for t in NODE_TABLES:
        for field, typ in TYPES.items():
            assert field_type(text, field, t) == typ, f"{field} on {t}"


def test_schema_adds_no_new_index(monkeypatch):
    """RK4: purge() drops every index outside its allow-list."""
    rec = Recorder()
    monkeypatch.setattr(LG, "rpc", rec.rpc)
    LG.schema()
    text = "\n".join(rec.stmts)
    assert text.count("DEFINE INDEX OVERWRITE") == len(LG.LABELS) + 1  # {t}_uid + pattern_vec


def test_relation_table_declares_the_same_four_option_fields(monkeypatch):
    rec = Recorder()
    monkeypatch.setattr(LG, "rpc", rec.rpc)
    o = fixture_edge()
    prov = P.stamp("graph/edges/collected.jsonl", 1,
                   P.edge_record_key(o["src"], o["type"], o["dst"]), o)
    known = set()
    LG.relate(o, known, prov)
    assert known == {"implemented_by"}
    text = "\n".join(rec.stmts)
    assert "DEFINE TABLE OVERWRITE implemented_by SCHEMAFULL TYPE RELATION;" in text
    for field, typ in TYPES.items():
        assert field_type(text, field, "implemented_by") == typ


# ------------------------------------------------------------------ writes

def test_upsert_content_carries_the_four_fields_and_matches_the_canon_hash(monkeypatch):
    rec = Recorder()
    monkeypatch.setattr(LG, "rpc", rec.rpc)
    o = fixture_node()
    prov = P.stamp("graph/nodes/collected.jsonl", 3, o["id"], o)
    LG.upsert_node(o, prov)
    stmt = [s for s in rec.stmts if s.startswith("UPSERT")][0]
    content = upsert_content(stmt)
    for k in FOUR:
        assert k in content
    assert content["src_file"] == "graph/nodes/collected.jsonl"
    assert content["src_line"] == 3 and isinstance(content["src_line"], int)
    assert content["content_hash"] == P.content_hash(o)
    assert content["src_line_id"] == prov["src_line_id"]
    assert content["key"] == "pat:fixture-a"


def test_relate_content_carries_the_four_fields(monkeypatch):
    rec = Recorder()
    monkeypatch.setattr(LG, "rpc", rec.rpc)
    o = fixture_edge()
    triple = P.edge_record_key(o["src"], o["type"], o["dst"])
    prov = P.stamp("graph/edges/collected.jsonl", 4, triple, o)
    LG.relate(o, set(), prov)
    stmt = [s for s in rec.stmts if s.startswith("RELATE OR UPDATE")][0]
    content = relate_content(stmt)
    for k in FOUR:
        assert k in content
    assert content["src_line_id"] == f"graph/edges/collected.jsonl#{triple}@{P.content_hash(o)[:16]}"
    assert content["src_line"] == 4
    assert content["content_hash"] == P.content_hash(o)


def test_rel_table_is_the_shared_lowercase_type_helper():
    assert LG.rel_table({"type": "IMPLEMENTED_BY"}) == "implemented_by"
    assert LG.rel_table({"type": "solves"}) == "solves"


# ------------------------------------------------------------------ main()

def _run_main(monkeypatch, tmp_path, node_lines, edge_lines=()):
    nd, ed = tmp_path / "nodes", tmp_path / "edges"
    nd.mkdir(parents=True, exist_ok=True)
    ed.mkdir(parents=True, exist_ok=True)
    (nd / "collected.jsonl").write_text("\n".join(node_lines), encoding="utf-8")
    (ed / "collected.jsonl").write_text("\n".join(edge_lines), encoding="utf-8")
    monkeypatch.setattr(LG, "NODES_DIR", nd)
    monkeypatch.setattr(LG, "EDGES_DIR", ed)
    monkeypatch.delenv("KB_CANON_DIR", raising=False)
    rec = Recorder()
    monkeypatch.setattr(LG, "rpc", rec.rpc)
    monkeypatch.setattr(LG, "rpc_batch", rec.rpc_batch)
    LG.main()
    return rec


def test_main_stamps_from_the_canon_tuple(monkeypatch, tmp_path):
    node_line = json.dumps(fixture_node(), ensure_ascii=False)
    rec = _run_main(monkeypatch, tmp_path, ["", node_line])   # node on line 2
    content = upsert_content([s for s in rec.stmts if s.startswith("UPSERT")][0])
    assert content["src_file"] == "nodes/collected.jsonl"    # never an absolute path
    assert content["src_line"] == 2
    assert content["content_hash"] == P.content_hash(fixture_node())


def test_src_line_id_survives_a_canon_line_move(monkeypatch, tmp_path):
    node_line = json.dumps(fixture_node(), ensure_ascii=False)
    a = _run_main(monkeypatch, tmp_path / "a", ["", node_line])           # line 2
    b = _run_main(monkeypatch, tmp_path / "b", ["", "", "", "", node_line])  # line 5
    ca = upsert_content([s for s in a.stmts if s.startswith("UPSERT")][0])
    cb = upsert_content([s for s in b.stmts if s.startswith("UPSERT")][0])
    assert ca["src_line"] == 2 and cb["src_line"] == 5
    assert ca["src_line_id"] == cb["src_line_id"]
    assert ca["content_hash"] == cb["content_hash"]


def test_main_stamps_edges_with_the_raw_triple_key(monkeypatch, tmp_path):
    node_lines = [json.dumps(fixture_node(), ensure_ascii=False),
                  json.dumps({"id": "tech:fixture-b", "labels": ["Tech"],
                              "props": {"name": "Fixture B"},
                              "evidence": [{"src": "demo/fixture/b.py"}],
                              "confidence": "verified"}, ensure_ascii=False)]
    edge_lines = [json.dumps(fixture_edge(), ensure_ascii=False)]
    rec = _run_main(monkeypatch, tmp_path, node_lines, edge_lines)
    content = relate_content([s for s in rec.stmts if s.startswith("RELATE OR UPDATE")][0])
    triple = "pat:fixture-a|IMPLEMENTED_BY|tech:fixture-b"
    assert content["src_line_id"].startswith(f"edges/collected.jsonl#{triple}@")
    assert content["content_hash"] == P.content_hash(fixture_edge())


# ------------------------------------------------------------------ env overrides

def test_default_canon_dirs_are_graph_nodes_and_edges(monkeypatch):
    monkeypatch.delenv("KB_CANON_DIR", raising=False)
    assert LG.NODES_DIR == LG.ROOT / "graph" / "nodes"
    assert LG.EDGES_DIR == LG.ROOT / "graph" / "edges"
    assert LG.canon_dirs() == (LG.NODES_DIR, LG.EDGES_DIR)


def test_kb_canon_dir_override_changes_the_target(monkeypatch, tmp_path):
    monkeypatch.setenv("KB_CANON_DIR", str(tmp_path))
    nd, ed = LG.canon_dirs()
    assert nd == tmp_path / "nodes"
    assert ed == tmp_path / "edges"


def _reload(monkeypatch, **env):
    for k, v in env.items():
        if v is None:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)
    return importlib.reload(LG)


def test_kb_db_override_reaches_the_ddl(monkeypatch):
    try:
        _reload(monkeypatch, KB_DB="kg_provtest")
        assert LG.DB == "kg_provtest"
        rec = Recorder()
        monkeypatch.setattr(LG, "rpc", rec.rpc)
        LG.schema()
        assert rec.stmts[0] == ("DEFINE NAMESPACE OVERWRITE kb;"
                                "DEFINE DATABASE OVERWRITE kg_provtest;")
    finally:
        _reload(monkeypatch, KB_DB=None)


def test_default_ddl_still_targets_kg(monkeypatch):
    try:
        _reload(monkeypatch, KB_DB=None)
        assert LG.DB == "kg"
        rec = Recorder()
        monkeypatch.setattr(LG, "rpc", rec.rpc)
        LG.schema()
        assert rec.stmts[0] == ("DEFINE NAMESPACE OVERWRITE kb;"
                                "DEFINE DATABASE OVERWRITE kg;")
    finally:
        _reload(monkeypatch, KB_DB=None)


# ------------------------------------------------------------------ D-10

class _MiniStore:
    """Schema model: a declared non-option field is required, an option<...>
    field may be absent; UPDATE may only set declared fields."""

    def __init__(self, declared):
        self.declared = declared
        self.rows = {}

    def insert(self, key, row):
        for f, typ in self.declared.items():
            if "." in f or typ.startswith("option<"):
                continue
            if f not in row:
                raise RuntimeError(f"missing required field {f}")
        self.rows[key] = dict(row)

    def update(self, key, sets):
        if key not in self.rows:
            raise RuntimeError("no such row")
        for f in sets:
            if f not in self.declared:
                raise RuntimeError(f"undeclared field {f}")
        self.rows[key].update(sets)


def test_row_predating_the_fields_still_accepts_the_embed_update(monkeypatch):
    """D-10: the four fields are option<...>, so a row written before WP2 is
    not blocked by a required-field violation and the exact embed.py UPDATE
    statement still applies and stays readable."""
    rec = Recorder()
    monkeypatch.setattr(LG, "rpc", rec.rpc)
    LG.schema()
    text = "\n".join(rec.stmts)
    declared = {}
    for m in re.finditer(r"DEFINE FIELD OVERWRITE\s+(\S+)\s+ON\s+pattern\s+TYPE\s+([^;]+);", text):
        declared[m.group(1)] = m.group(2).strip()
    for field in FOUR:
        assert declared[field].startswith("option<")

    store = _MiniStore(declared)
    legacy = {"key": "pat:fixture-a", "labels": ["Pattern"], "confidence": "verified",
              "evidence": [], "props": {}, "search_txt": "fixture a", "search_en": "fixture a"}
    store.insert("pat:fixture-a", legacy)          # written before the fields existed
    assert not any(f in store.rows["pat:fixture-a"] for f in FOUR)

    sha = "a" * 64
    stmt = (f"UPDATE {LG.rid('pat:fixture-a')} SET embedding = [0.1, 0.2], "
            f"embedding_sha = '{sha}';")
    assert stmt.startswith("UPDATE pattern:`fixture-a` SET embedding = ")
    store.update("pat:fixture-a", {"embedding": [0.1, 0.2], "embedding_sha": sha})
    row = store.rows["pat:fixture-a"]
    assert row["embedding"] == [0.1, 0.2]
    assert row["embedding_sha"] == sha
