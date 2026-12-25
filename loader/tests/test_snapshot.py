"""WP4 tests: snapshot.py against the stateful fakes (plan D8, D-5, D-11, D-13, N-5).

No real store is touched: both legs are in-memory fakes and the canon is a
temporary directory reached through KB_CANON_DIR.
"""
import json

import pytest

import load_graph as LG
import load_neo4j as LN
import provenance as P
import snapshot as S
from fakes_stateful import (FakeDriver, FakeSurreal, canon_v1_objects,
                            fake_embed_stage, write_canon)

WRITE_PREFIXES = ("DELETE", "UPSERT", "RELATE", "UPDATE", "DEFINE", "REMOVE", "CREATE", "MERGE")


def prepare(monkeypatch, tmp_path, nodes, edges, merge_mode="replace"):
    """Load a canon into both fakes through the real loaders."""
    root = write_canon(tmp_path, nodes, edges)
    monkeypatch.setenv("KB_CANON_DIR", str(root))
    monkeypatch.setenv("NEO4J_PASS", "fake-pass")
    fs, fd = FakeSurreal(merge_mode=merge_mode), FakeDriver()
    monkeypatch.setattr(LG, "rpc", fs.rpc)
    monkeypatch.setattr(LG, "rpc_batch", fs.rpc_batch)
    import neo4j
    monkeypatch.setattr(neo4j.GraphDatabase, "driver", lambda uri, auth=None: fd)
    LG.main()
    LN.main()
    return fs, fd


def test_counts_and_hash_sets_after_a_fixture_load(monkeypatch, tmp_path):
    nodes, edges = canon_v1_objects()
    fs, fd = prepare(monkeypatch, tmp_path, nodes, edges)
    fake_embed_stage(fs)
    snap = S.build_snapshot(client=fs, driver=fd)

    assert snap["hash_algo"] == P.HASH_ALGO
    assert snap["canon"]["nodes"] == 3 and snap["canon"]["edges"] == 3
    assert snap["surreal"]["documents"] == 3
    assert snap["surreal"]["relations"] == 3
    assert snap["surreal"]["vectors"] == 1
    assert len(snap["surreal"]["vector_shas"]) == 1
    assert snap["surreal"]["rows_without_provenance"] == 0
    assert snap["neo4j"]["nodes"] == 3 and snap["neo4j"]["edges"] == 3
    assert snap["surreal"]["content_hashes"] == snap["canon"]["content_hashes"]
    assert snap["neo4j"]["content_hashes"] == snap["canon"]["content_hashes"]
    assert all(h == h.lower() and len(h) == 64 for h in snap["surreal"]["content_hashes"])


def test_row_digest_excludes_embedding(monkeypatch, tmp_path):
    """D8/D-13: row_digests drop the embedding, row_digests_eq drop the
    embedding AND src_line (the revision-scoped locator)."""
    nodes, edges = canon_v1_objects()
    fs, fd = prepare(monkeypatch, tmp_path, nodes, edges)
    fake_embed_stage(fs)
    snap = S.build_snapshot(client=fs, driver=fd)
    assert snap["surreal"]["vectors"] == 1

    row = next(r for r in fs.tables["pattern"].values() if r.get("embedding") is not None)
    without = {k: v for k, v in row.items() if k != "embedding"}
    assert S.row_digest(row, exclude=("embedding",)) == S.row_digest(without)
    assert S.row_digest(row) != S.row_digest(without)          # embedding is excluded
    assert S.row_digest(row, exclude=("embedding",)) in snap["surreal"]["row_digests"]

    eq = S.row_digest(row, exclude=("embedding", "src_line"))
    assert eq in snap["surreal"]["row_digests_eq"]
    assert eq != S.row_digest(row, exclude=("embedding",))    # src_line is excluded


def test_spot_reports_three_matches(monkeypatch, tmp_path):
    nodes, edges = canon_v1_objects()
    fs, fd = prepare(monkeypatch, tmp_path, nodes, edges)
    snap = S.build_snapshot(spot=3, client=fs, driver=fd)
    for store in ("surreal", "neo4j"):
        agg = snap["spot"][store]
        assert agg["matched"] == 3 and agg["mismatched"] == 0
        assert len(agg["samples"]) == 3
        for smp in agg["samples"]:
            assert set(smp) == {"store", "table", "record_key", "src_line_id", "src_file",
                                "src_line", "canon_hash", "stored_hash", "match"}
            assert smp["match"] is True
            assert smp["canon_hash"] == smp["stored_hash"]
        keys = [(s["src_file"], s["record_key"]) for s in agg["samples"]]
        assert keys == sorted(keys)


def test_edited_canon_record_shows_up_as_a_hash_difference(monkeypatch, tmp_path):
    nodes, edges = canon_v1_objects()
    fs, fd = prepare(monkeypatch, tmp_path, nodes, edges)
    edited = [dict(n) for n in nodes]
    for n in edited:
        if n["id"] == "tech:fixture-b":
            n["props"] = dict(n["props"], summary="edited in place")
    write_canon(tmp_path, edited, edges)          # canon moves on, stores do not
    snap = S.build_snapshot(spot=10, client=fs, driver=fd)
    assert snap["surreal"]["content_hashes"] != snap["canon"]["content_hashes"]
    assert snap["spot"]["surreal"]["mismatched"] >= 1
    assert snap["spot"]["neo4j"]["mismatched"] >= 1


def test_snapshot_is_deterministic_across_two_runs(monkeypatch, tmp_path):
    nodes, edges = canon_v1_objects()
    fs, fd = prepare(monkeypatch, tmp_path, nodes, edges)
    fake_embed_stage(fs)
    a = S.build_snapshot(spot=3, client=fs, driver=fd)
    b = S.build_snapshot(spot=3, client=fs, driver=fd)
    a.pop("taken_at")
    b.pop("taken_at")
    assert a == b


def test_snapshot_never_writes_to_a_store(monkeypatch, tmp_path):
    nodes, edges = canon_v1_objects()
    fs, fd = prepare(monkeypatch, tmp_path, nodes, edges)
    fake_embed_stage(fs)
    fs.statements.clear()
    fd.statements.clear()
    S.build_snapshot(spot=3, client=fs, driver=fd)
    assert not [s for s in fs.statements if s.strip().startswith(WRITE_PREFIXES)]
    assert not [s for s in fd.statements
                if any(k in s for k in ("CREATE", "MERGE", "DELETE", "SET "))]


def test_canon_digest_tolerates_missing_roots_and_trips_on_merge_backup(tmp_path):
    tree = tmp_path / "tree"
    (tree / "graph" / "nodes").mkdir(parents=True)
    (tree / "graph" / "nodes" / "a.jsonl").write_text("{}\n", encoding="utf-8")
    d1 = S.canon_digest(tree)
    assert d1 == S.canon_digest(tree)
    assert S.canon_digest(tmp_path / "empty") == S.canon_digest(tmp_path / "empty")

    (tree / "dossiers").mkdir()
    (tree / "dossiers" / "x.md").write_text("d\n", encoding="utf-8")
    d2 = S.canon_digest(tree)
    assert d2 != d1

    (tree / "runtime" / "merge-backup").mkdir(parents=True)
    (tree / "runtime" / "merge-backup" / "b.jsonl").write_text("{}\n", encoding="utf-8")
    assert S.canon_digest(tree) != d2          # the merge_inbox tripwire fires


def test_rows_without_provenance_counts_a_predating_row(monkeypatch, tmp_path):
    nodes, edges = canon_v1_objects()
    fs, fd = prepare(monkeypatch, tmp_path, nodes, edges)
    fs.tables["pattern"]["legacy"] = {"key": "pat:legacy", "labels": ["Pattern"],
                                      "props": {}, "search_txt": "legacy"}
    snap = S.build_snapshot(client=fs, driver=fd)
    assert snap["surreal"]["rows_without_provenance"] == 1
    assert snap["surreal"]["documents"] == 4
