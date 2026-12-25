"""WP5 tests: reconcile.py against the stateful fakes (plan D4, N-1, N-2, D-9).

No real store is touched. The A3 abort state is built exactly as the
before-purge failpoint would leave it: the Surreal leg is reloaded from canon
v2 while purge() is suppressed, so the v1 leftovers survive.
"""
import json
import os
from pathlib import Path

import pytest

import load_graph as LG
import load_neo4j as LN
import reconcile as R
import snapshot as S
from fakes_stateful import (FakeDriver, FakeSurreal, canon_v1_objects,
                            canon_v2_objects, fake_embed_stage, write_canon)

WRITE_PREFIXES = ("DELETE", "UPSERT", "RELATE", "UPDATE", "DEFINE", "REMOVE")
ORPHAN_EDGE = {"src": "pat:fixture-a", "type": "IMPLEMENTED_BY", "dst": "tech:fixture-b"}
ORPHAN_EDGE_KEY = LG.edge_key(ORPHAN_EDGE)
MODEL = "fake-embed-v1"


def prepare(monkeypatch, tmp_path, nodes, edges, merge_mode="replace"):
    root = write_canon(tmp_path, nodes, edges)
    monkeypatch.setenv("KB_CANON_DIR", str(root))
    monkeypatch.setenv("NEO4J_PASS", "fake-pass")
    fs, fd = FakeSurreal(merge_mode), FakeDriver()
    monkeypatch.setattr(LG, "rpc", fs.rpc)
    monkeypatch.setattr(LG, "rpc_batch", fs.rpc_batch)
    import neo4j
    monkeypatch.setattr(neo4j.GraphDatabase, "driver", lambda uri, auth=None: fd)
    return fs, fd, root


def load_both():
    LG.main()
    LN.main()


def abort_state(monkeypatch, tmp_path, merge_mode="replace"):
    """v1 in both fakes (with vectors), canon switched to v2, Surreal reloaded
    with purge suppressed - the post-crash state of the before-purge point."""
    fs, fd, root = prepare(monkeypatch, tmp_path, *canon_v1_objects(), merge_mode=merge_mode)
    load_both()
    fake_embed_stage(fs)
    write_canon(root, *canon_v2_objects())
    real_purge = LG.purge
    monkeypatch.setattr(LG, "purge", lambda *a, **k: None)
    LG.main()
    monkeypatch.setattr(LG, "purge", real_purge)
    return fs, fd, root


def writes(statements):
    return [s for s in statements if s.strip().startswith(WRITE_PREFIXES)]


def _emit(name, payload):
    """D-9/N-3: write an A3 artifact only when KB_EVIDENCE_DIR is set."""
    d = os.environ.get("KB_EVIDENCE_DIR")
    if not d:
        return None
    payload = dict(payload, evidence_level="semantics-only (stateful fakes)")
    d = Path(d)
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
                 encoding="utf-8")
    return p


# ------------------------------------------------------------------ 1

def test_clean_state_reports_no_differences(monkeypatch, tmp_path):
    fs, fd, root = prepare(monkeypatch, tmp_path, *canon_v1_objects())
    load_both()
    fake_embed_stage(fs)
    rep = R.reconcile(store="all", client=fs, driver=fd, model=MODEL)
    assert rep["derive_errors"] == []
    assert rep["differences"] == 0
    assert R.exit_code(rep) == 0
    for sec in ("surreal", "neo4j"):
        for k, v in rep[sec].items():
            if isinstance(v, list):
                assert v == [], f"{sec}.{k}"


# ------------------------------------------------------------------ 2

def test_dry_run_reports_exactly_the_a3_orphans(monkeypatch, tmp_path):
    fs, fd, root = abort_state(monkeypatch, tmp_path)
    before = len(fs.statements)
    rep = R.reconcile(store="surreal", client=fs, driver=fd, model=MODEL)
    s = rep["surreal"]
    assert R.exit_code(rep) == 1
    assert [e["key"] for e in s["orphan_nodes"]] == ["pat:fixture-a"]
    assert s["orphan_nodes"][0]["table"] == "pattern"
    assert len(s["orphan_edges"]) == 1
    assert s["orphan_edges"][0]["table"] == "implemented_by"
    assert s["orphan_edges"][0]["key"] == ORPHAN_EDGE_KEY
    assert ORPHAN_EDGE_KEY == "pat-fixture-a|IMPLEMENTED_BY|tech-fixture-b"
    assert [e["key"] for e in s["orphan_vectors"]] == ["pat:fixture-a"]
    assert s["missing"] == [] and s["misplaced"] == [] and s["stale"] == []
    # nothing was changed
    assert not writes(fs.statements[before:])
    assert any(r.get("key") == "pat:fixture-a" for r in fs.tables["pattern"].values())

    neo = R.reconcile(store="neo4j", driver=fd, model=MODEL)["neo4j"]
    assert neo["orphan_nodes"] and neo["missing"] and neo["stale"]
    assert any(m["record_key"] == "pat:fixture-d" for m in neo["missing"])
    assert any(e["record_key"] == "tech:fixture-b" for e in neo["stale"])


# ------------------------------------------------------------------ 3

def test_apply_removes_the_three_orphans_and_rebuild_reproduces_clean(monkeypatch, tmp_path):
    fs, fd, root = abort_state(monkeypatch, tmp_path)
    rep = R.reconcile(store="surreal", apply=True, client=fs, driver=fd, model=MODEL)
    assert rep["refused"] is None
    assert R.exit_code(rep) == 1
    assert len(rep["removed"]["surreal"]["nodes"]) == 1
    assert len(rep["removed"]["surreal"]["edges"]) == 1
    assert len(rep["removed"]["surreal"]["vectors"]) == 1
    assert not any(r.get("key") == "pat:fixture-a" for r in fs.tables["pattern"].values())
    assert not any(r.get("key") == ORPHAN_EDGE_KEY for r in fs.tables["implemented_by"].values())
    assert any(r.get("key") == "pat:fixture-d" for r in fs.tables["pattern"].values())
    assert rep["surreal"]["stale"] == [] and rep["surreal"]["misplaced"] == []

    # a subsequent full v2 rebuild must reproduce the clean v2 snapshot
    LG.main()
    LN.main()
    fake_embed_stage(fs)
    rebuilt = S.build_snapshot(client=fs, driver=fd)      # before the fakes are swapped
    fs2, fd2, _root2 = prepare(monkeypatch, tmp_path / "clean", *canon_v2_objects())
    load_both()
    fake_embed_stage(fs2)
    clean = S.build_snapshot(client=fs2, driver=fd2)
    for key in ("hash_algo", "canon_digest", "canon", "surreal", "neo4j"):
        assert rebuilt[key] == clean[key], key


# ------------------------------------------------------------------ 4

def test_apply_is_idempotent(monkeypatch, tmp_path):
    fs, fd, root = abort_state(monkeypatch, tmp_path)
    first = R.reconcile(store="surreal", apply=True, client=fs, driver=fd, model=MODEL)
    assert first["removed"]["surreal"]["nodes"]
    second = R.reconcile(store="surreal", apply=True, client=fs, driver=fd, model=MODEL)
    assert second["surreal"]["orphan_nodes"] == []
    assert second["surreal"]["orphan_edges"] == []
    assert second["surreal"]["orphan_vectors"] == []
    assert second["removed"]["surreal"] == {"nodes": [], "edges": [], "vectors": []}
    assert R.exit_code(second) == 0


# ------------------------------------------------------------------ 5

def test_stale_is_reported_in_the_unreloaded_store_and_never_removed(monkeypatch, tmp_path):
    fs, fd, root = abort_state(monkeypatch, tmp_path)
    sur = R.reconcile(store="surreal", client=fs, driver=fd, model=MODEL)
    assert sur["surreal"]["stale"] == []          # replace-mode reload carries v2 content
    neo = R.reconcile(store="neo4j", driver=fd, model=MODEL)["neo4j"]
    stale = [e["record_key"] for e in neo["stale"]]
    assert "tech:fixture-b" in stale              # v1 summary still stored
    applied = R.reconcile(store="neo4j", apply=True, driver=fd, model=MODEL)
    assert applied["neo4j"]["stale"]              # reported, never removed
    after = R.reconcile(store="neo4j", driver=fd, model=MODEL)["neo4j"]
    assert [e["record_key"] for e in after["stale"]] == stale


# ------------------------------------------------------------------ 6

def test_missing_is_reported_and_never_blocks_removal(monkeypatch, tmp_path):
    fs, fd, root = abort_state(monkeypatch, tmp_path)
    del fs.tables["tech"]["fixture-b"]            # test-only seeding on the fake
    dry = R.reconcile(store="surreal", client=fs, driver=fd, model=MODEL)
    assert any(m["key"] == "tech:fixture-b" for m in dry["surreal"]["missing"])
    assert R.exit_code(dry) == 1
    app = R.reconcile(store="surreal", apply=True, client=fs, driver=fd, model=MODEL)
    assert app["refused"] is None                 # missing is not a guard (N-2)
    assert len(app["removed"]["surreal"]["nodes"]) == 1
    assert app["surreal"]["missing"]              # still reported
    assert "fixture-b" not in fs.tables["tech"]   # nothing was created


# ------------------------------------------------------------------ 7

def test_neo4j_apply_leg_on_a_seeded_fake(monkeypatch, tmp_path):
    fs, fd, root = prepare(monkeypatch, tmp_path, *canon_v2_objects())
    load_both()
    fake_embed_stage(fs)
    fd.nodes["pat:seeded-orphan"] = {"id": "pat:seeded-orphan", "confidence": "verified"}
    fd.node_labels["pat:seeded-orphan"] = ["Pattern", "KB:Pattern"]
    fd.edges[("pat:fixture-d", "SEEDED", "tech:fixture-b")] = {"evidence": "[]"}
    fd.nodes["foreign:node"] = {"id": "foreign:node"}
    fd.node_labels["foreign:node"] = ["Foreign"]

    dry = R.reconcile(store="neo4j", driver=fd, model=MODEL)
    assert [e["id"] for e in dry["neo4j"]["orphan_nodes"]] == ["pat:seeded-orphan"]
    assert [e["type"] for e in dry["neo4j"]["orphan_edges"]] == ["SEEDED"]
    assert R.exit_code(dry) == 1

    app = R.reconcile(store="neo4j", apply=True, driver=fd, model=MODEL)
    assert len(app["removed"]["neo4j"]["nodes"]) == 1
    assert len(app["removed"]["neo4j"]["edges"]) == 1
    assert "pat:seeded-orphan" not in fd.nodes
    assert ("pat:fixture-d", "SEEDED", "tech:fixture-b") not in fd.edges
    assert "foreign:node" in fd.nodes             # outside the loader's labels: untouched

    again = R.reconcile(store="neo4j", apply=True, driver=fd, model=MODEL)
    assert again["neo4j"]["orphan_nodes"] == [] and again["neo4j"]["orphan_edges"] == []
    assert R.exit_code(again) == 0


def test_surreal_apply_never_touches_a_foreign_table(monkeypatch, tmp_path):
    """S-1 (Surreal half): --apply must never delete a row in a table the loader
    does not own. A foreign table in the same database, whose rows carry a
    `key` the canon does not contain, must be neither classified nor deleted,
    while the genuine orphans of the abort state are still removed.
    """
    fs, fd, root = abort_state(monkeypatch, tmp_path)
    fs.tables["foreign_table"] = {"f1": {"key": "not-in-canon", "props": {}},
                                  "f2": {"key": "also-not-in-canon", "props": {}}}

    dry = R.reconcile(store="surreal", client=fs, driver=fd, model=MODEL)
    assert "foreign_table" not in [e["table"] for e in dry["surreal"]["orphan_edges"]]
    assert [e["key"] for e in dry["surreal"]["orphan_nodes"]] == ["pat:fixture-a"]

    app = R.reconcile(store="surreal", apply=True, client=fs, driver=fd, model=MODEL)
    assert fs.tables["foreign_table"]                      # untouched
    assert len(app["removed"]["surreal"]["nodes"]) == 1    # genuine orphans still removed
    assert len(app["removed"]["surreal"]["edges"]) == 1


def test_neo4j_apply_never_touches_foreign_labels(monkeypatch, tmp_path):
    """F-1: the destructive Neo4j leg must be scoped to the loader's own labels.

    A foreign node / relationship in the same database that happens to carry the
    same id property (or the same id triple) as an orphan must survive --apply.
    """
    fs, fd, root = prepare(monkeypatch, tmp_path, *canon_v2_objects())
    load_both()
    fake_embed_stage(fs)
    fd.nodes["pat:seeded-orphan"] = {"id": "pat:seeded-orphan", "confidence": "verified"}
    fd.node_labels["pat:seeded-orphan"] = ["Pattern", "KB:Pattern"]
    fd.edges[("pat:fixture-d", "SEEDED", "tech:fixture-b")] = {"evidence": "[]"}
    # foreign instances that COLLIDE with the orphans above
    fd.foreign_nodes["f-node"] = {"props": {"id": "pat:seeded-orphan"},
                                  "labels": ["Foreign"]}
    fd.foreign_edges["f-edge"] = {"src": "pat:fixture-d", "type": "SEEDED",
                                  "dst": "tech:fixture-b", "props": {"evidence": "[]"},
                                  "src_labels": ["Foreign"], "dst_labels": ["Foreign"]}

    dry = R.reconcile(store="neo4j", driver=fd, model=MODEL)
    assert [e["id"] for e in dry["neo4j"]["orphan_nodes"]] == ["pat:seeded-orphan"]
    assert [e["type"] for e in dry["neo4j"]["orphan_edges"]] == ["SEEDED"]

    R.reconcile(store="neo4j", apply=True, driver=fd, model=MODEL)
    assert "pat:seeded-orphan" not in fd.nodes
    assert ("pat:fixture-d", "SEEDED", "tech:fixture-b") not in fd.edges
    assert "f-node" in fd.foreign_nodes     # same id, foreign labels: untouched
    assert "f-edge" in fd.foreign_edges     # same triple, foreign endpoints: untouched


# ------------------------------------------------------------------ 8

def test_g1_refuses_when_a_table_with_orphans_also_has_misplaced_rows(monkeypatch, tmp_path):
    fs, fd, root = abort_state(monkeypatch, tmp_path)
    real = LG.rel_table
    monkeypatch.setattr(LG, "rel_table",
                        lambda o: ("implemented_by_wrong"
                                   if o["type"] == "IMPLEMENTED_BY" else real(o)))
    dry = R.reconcile(store="surreal", client=fs, driver=fd, model=MODEL)
    assert dry["surreal"]["misplaced"]            # report-only in dry-run
    assert dry["refused"] is None                 # guards refuse only under --apply
    fs.statements.clear()
    app = R.reconcile(store="surreal", apply=True, client=fs, driver=fd, model=MODEL)
    assert app["refused"]["guard"] == "G-1"
    assert app["refused"]["table"] == "implemented_by"
    assert R.exit_code(app) == 2
    assert not [s for s in fs.statements if s.strip().startswith("DELETE")]
    assert any(r.get("key") == "pat:fixture-a" for r in fs.tables["pattern"].values())


def test_g2_refuses_when_a_canon_record_fails_to_derive(monkeypatch, tmp_path):
    nodes, edges = canon_v1_objects()
    fs, fd, root = prepare(monkeypatch, tmp_path, nodes, edges)
    load_both()
    bad = list(nodes) + [{"id": "zzz:fixture-x", "labels": ["Pattern"], "props": {},
                          "evidence": [], "confidence": "verified"}]
    write_canon(root, bad, edges)
    dry = R.reconcile(store="surreal", client=fs, driver=fd, model=MODEL)
    assert dry["derive_errors"]
    fs.statements.clear()
    app = R.reconcile(store="surreal", apply=True, client=fs, driver=fd, model=MODEL)
    assert app["refused"]["guard"] == "G-2"
    assert R.exit_code(app) == 2
    assert not [s for s in fs.statements if s.strip().startswith("DELETE")]


def test_legitimately_emptied_table_is_cleaned_not_refused(monkeypatch, tmp_path):
    nodes, edges = canon_v2_objects()
    fs, fd, root = prepare(monkeypatch, tmp_path, nodes, edges)
    load_both()
    fake_embed_stage(fs)
    write_canon(root, nodes, [e for e in edges if e["type"] != "IMPLEMENTED_BY"])
    dry = R.reconcile(store="surreal", client=fs, driver=fd, model=MODEL)
    assert dry["surreal"]["orphan_edges"]
    assert all(e["table"] == "implemented_by" for e in dry["surreal"]["orphan_edges"])
    assert dry["surreal"]["misplaced"] == []
    assert dry["refused"] is None
    app = R.reconcile(store="surreal", apply=True, client=fs, driver=fd, model=MODEL)
    assert app["refused"] is None
    assert len(app["removed"]["surreal"]["edges"]) == 1
    assert fs.tables["implemented_by"] == {}


def test_canon_file_selection_is_consistent_across_the_three_implementations(tmp_path):
    import validate
    for with_collected in (True, False):
        d = tmp_path / f"case_{with_collected}" / "nodes"
        d.mkdir(parents=True)
        (d / "core.jsonl").write_text("{}\n", encoding="utf-8")
        (d / "a.jsonl").write_text("{}\n", encoding="utf-8")
        if with_collected:
            (d / "collected.jsonl").write_text("{}\n", encoding="utf-8")
        lg_names = [p.name for p in LG.files_for(d)]
        va_names = [p.name for p in validate.active_files(d)]
        ln_names = sorted({fname for fname, _ln, _o in LN.read_jsonl(d)})
        assert lg_names == va_names == ln_names


# ------------------------------------------------------------------ 9

def test_a3_evidence_files_follow_kb_evidence_dir(monkeypatch, tmp_path):
    """D-9 / N-3: the three A3 artifacts land in KB_EVIDENCE_DIR when the
    variable is set (the WP9 producing step) and nothing is written when it is
    unset (CI keeps running the plain suite)."""
    target = os.environ.get("KB_EVIDENCE_DIR")
    fs, fd, root = abort_state(monkeypatch, tmp_path)
    p1 = _emit("A3-dryrun.json", R.reconcile(store="surreal", client=fs, driver=fd, model=MODEL))
    p2 = _emit("A3-apply.json", R.reconcile(store="surreal", apply=True, client=fs, driver=fd,
                                            model=MODEL))
    LG.main()
    LN.main()
    fake_embed_stage(fs)
    p3 = _emit("A3-postrebuild-snapshot.json", S.build_snapshot(client=fs, driver=fd))
    if target:
        names = {p.name for p in Path(target).glob("A3-*.json")}
        assert {"A3-apply.json", "A3-dryrun.json",
                "A3-postrebuild-snapshot.json"} <= names
        dry = json.loads(p1.read_text(encoding="utf-8"))
        assert dry["evidence_level"] == "semantics-only (stateful fakes)"
        assert [e["key"] for e in dry["surreal"]["orphan_nodes"]] == ["pat:fixture-a"]
        applied = json.loads(p2.read_text(encoding="utf-8"))
        assert [e["key"] for e in applied["removed"]["surreal"]["nodes"]] == ["pat:fixture-a"]
        assert json.loads(p3.read_text(encoding="utf-8"))["surreal"]["documents"] == 3
    else:
        assert (p1, p2, p3) == (None, None, None)
        assert not list(tmp_path.glob("A3-*.json"))


def test_nothing_is_written_when_kb_evidence_dir_is_unset(monkeypatch, tmp_path):
    monkeypatch.delenv("KB_EVIDENCE_DIR", raising=False)
    fs, fd, root = abort_state(monkeypatch, tmp_path)
    assert _emit("A3-dryrun.json", R.reconcile(store="surreal", client=fs, driver=fd,
                                               model=MODEL)) is None
    assert not list(tmp_path.glob("A3-*.json"))


# ------------------------------------------------- 10 (W1d ruling, plan WP5)

FOUR = R.FOUR


def _stale_keys(section):
    return [e["record_key"] for e in section["stale"]]


def _node_keys(section):
    return [e["key"] for e in section["orphan_nodes"]]


def test_w1d_provenance_missing_is_stale_and_never_deleted(monkeypatch, tmp_path):
    """10 (i): a canon-present row without the four fields is stale with
    provenance_missing, never an orphan, and --apply deletes nothing."""
    fs, fd, root = prepare(monkeypatch, tmp_path, *canon_v1_objects())
    load_both()
    fake_embed_stage(fs)
    row = fs.tables["tech"]["fixture-b"]
    for f in FOUR:
        row.pop(f, None)

    s = R.reconcile(store="surreal", client=fs, driver=fd, model=MODEL)["surreal"]
    assert "tech:fixture-b" in _stale_keys(s)
    assert s["stale_reasons"]["tech:fixture-b"] == "provenance_missing"
    assert "tech:fixture-b" not in _node_keys(s)
    assert s["rows_without_provenance"] == 1

    app = R.reconcile(store="surreal", apply=True, client=fs, driver=fd, model=MODEL)
    assert app["refused"] is None
    assert app["removed"]["surreal"] == {"nodes": [], "edges": [], "vectors": []}
    assert "fixture-b" in fs.tables["tech"]           # left in place


def test_w1d_hash_mismatch_is_stale(monkeypatch, tmp_path):
    """10 (ii)"""
    fs, fd, root = prepare(monkeypatch, tmp_path, *canon_v1_objects())
    load_both()
    fs.tables["tech"]["fixture-b"]["content_hash"] = "0" * 64
    s = R.reconcile(store="surreal", client=fs, driver=fd, model=MODEL)["surreal"]
    assert "tech:fixture-b" in _stale_keys(s)
    assert s["stale_reasons"]["tech:fixture-b"] == "hash_mismatch"
    assert "tech:fixture-b" not in _node_keys(s)


def test_w1d_mispointed_provenance_is_stale(monkeypatch, tmp_path):
    """10 (iii): src_file / src_line_id / a src_line that resolves to another
    record are all provenance_mispointed, never an orphan."""
    for mutate in ("src_file", "src_line_id", "src_line"):
        fs, fd, root = prepare(monkeypatch, tmp_path, *canon_v1_objects())
        load_both()
        row = fs.tables["tech"]["fixture-b"]
        if mutate == "src_file":
            row["src_file"] = "nodes/other.jsonl"
        elif mutate == "src_line_id":
            row["src_line_id"] = "nodes/collected.jsonl#tech:other@deadbeefdeadbeef"
        else:
            row["src_line"] = 1        # line 1 of the canon is pat:fixture-a
        s = R.reconcile(store="surreal", client=fs, driver=fd, model=MODEL)["surreal"]
        assert s["stale_reasons"].get("tech:fixture-b") == "provenance_mispointed", mutate
        assert "tech:fixture-b" not in _node_keys(s)


def test_w1d_shifted_src_line_that_still_resolves_is_not_stale(monkeypatch, tmp_path):
    """10 (iv): src_line is revision-scoped and never used for equality."""
    nodes, edges = canon_v1_objects()

    # (a) the canon is re-ordered, the record moves to line 4 and the row is
    #     re-stamped with the shifted line -> still resolves -> not stale
    fs, fd, root = prepare(monkeypatch, tmp_path, nodes, edges)
    load_both()
    (root / "nodes" / "collected.jsonl").write_text("\n".join([
        json.dumps(nodes[0], ensure_ascii=False), "",
        "// reordered", json.dumps(nodes[1], ensure_ascii=False),
        json.dumps(nodes[2], ensure_ascii=False)]), encoding="utf-8")
    fs.tables["tech"]["fixture-b"]["src_line"] = 4
    s = R.reconcile(store="surreal", client=fs, driver=fd, model=MODEL)["surreal"]
    assert "tech:fixture-b" not in _stale_keys(s)
    assert "tech:fixture-b" not in s["stale_reasons"]
    # the row that was NOT re-stamped now resolves to another line -> mispointed
    assert s["stale_reasons"].get("proj:fixture-c") == "provenance_mispointed"

    # (b) the row's src_line differs from the canon's current line for that
    #     record, yet still resolves to the same record -> not stale
    fs2, fd2, root2 = prepare(monkeypatch, tmp_path, nodes, edges)
    load_both()
    (root2 / "nodes" / "collected.jsonl").write_text("\n".join([
        json.dumps(nodes[0], ensure_ascii=False),
        json.dumps(nodes[1], ensure_ascii=False),
        json.dumps(nodes[2], ensure_ascii=False), "",
        json.dumps(nodes[1], ensure_ascii=False)]), encoding="utf-8")
    s2 = R.reconcile(store="surreal", client=fs2, driver=fd2, model=MODEL)["surreal"]
    assert "tech:fixture-b" not in _stale_keys(s2)


def test_w1d_same_cases_on_the_neo4j_legs(monkeypatch, tmp_path):
    """10 (v)"""
    cases = [("node", "missing", "provenance_missing", 1),
             ("node", "hash", "hash_mismatch", 1),
             ("node", "mispointed", "provenance_mispointed", 1),
             ("edge", "missing", "provenance_missing", 2),
             ("edge", "hash", "hash_mismatch", 2),
             ("edge", "mispointed", "provenance_mispointed", 2)]
    for leg, mutation, want, other_line in cases:
        fs, fd, root = prepare(monkeypatch, tmp_path, *canon_v1_objects())
        load_both()
        if leg == "node":
            target, rk = fd.nodes["tech:fixture-b"], "tech:fixture-b"
        else:
            target = fd.edges[("proj:fixture-c", "USES", "tech:fixture-b")]
            rk = "proj:fixture-c|USES|tech:fixture-b"
        if mutation == "missing":
            for f in FOUR:
                target.pop(f, None)
        elif mutation == "hash":
            target["content_hash"] = "0" * 64
        else:
            target["src_line"] = other_line     # resolves to another record
        rep = R.reconcile(store="neo4j", driver=fd, model=MODEL)["neo4j"]
        assert rep["stale_reasons"].get(rk) == want, (leg, mutation, rep["stale_reasons"])
        assert rk not in _stale_keys(rep) or rep["stale_reasons"][rk] == want
        assert rk not in [e["key"] for e in rep["orphan_edges"]]
        assert "tech:fixture-b" not in [e["id"] for e in rep["orphan_nodes"]]


def test_w1d_shifted_src_line_is_not_stale_on_neo4j(monkeypatch, tmp_path):
    nodes, edges = canon_v1_objects()
    fs, fd, root = prepare(monkeypatch, tmp_path, nodes, edges)
    load_both()
    (root / "nodes" / "collected.jsonl").write_text("\n".join([
        json.dumps(nodes[0], ensure_ascii=False), "",
        "// reordered", json.dumps(nodes[1], ensure_ascii=False),
        json.dumps(nodes[2], ensure_ascii=False)]), encoding="utf-8")
    fd.nodes["tech:fixture-b"]["src_line"] = 4
    rep = R.reconcile(store="neo4j", driver=fd, model=MODEL)["neo4j"]
    assert "tech:fixture-b" not in _stale_keys(rep)


def test_w1d_apply_still_removes_orphans_and_never_touches_stale(monkeypatch, tmp_path):
    """10 (vi)"""
    fs, fd, root = abort_state(monkeypatch, tmp_path)
    fs.tables["tech"]["fixture-b"]["content_hash"] = "0" * 64
    app = R.reconcile(store="surreal", apply=True, client=fs, driver=fd, model=MODEL)
    assert app["refused"] is None                       # stale never blocks removal
    assert app["surreal"]["stale_reasons"]["tech:fixture-b"] == "hash_mismatch"
    assert len(app["removed"]["surreal"]["nodes"]) == 1
    assert len(app["removed"]["surreal"]["edges"]) == 1
    assert not any(r.get("key") == "pat:fixture-a" for r in fs.tables["pattern"].values())
    assert any(r.get("key") == "tech:fixture-b" for r in fs.tables["tech"].values())
