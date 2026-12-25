"""WP1 unit tests: provenance identity/hash helpers and failpoint injection.

Contract (plan D1/D2/D5, WP1): canonical-JSON sha256 content hash that is stable
under key order and re-serialisation, a line-number-independent src_line_id,
an upper-cased edge record key, canon-relative POSIX paths that never leak an
absolute path, and an inert-unless-armed crash injector.
"""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import failpoints
import provenance as P

LOADER_DIR = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------------ provenance

def test_hash_algo_constant():
    assert P.HASH_ALGO == "sha256-canonjson-v1"


def test_canonical_json_is_sorted_compact_and_unescaped():
    obj = {"b": 1, "a": {"d": 2, "c": 3}}
    assert P.canonical_json(obj) == '{"a":{"c":3,"d":2},"b":1}'


def test_hash_is_identical_for_key_order_and_whitespace_changes():
    a = {"id": "pat:fixture-a", "labels": ["Pattern"], "props": {"name": "A", "n": 1}}
    b = {"props": {"n": 1, "name": "A"}, "labels": ["Pattern"], "id": "pat:fixture-a"}
    assert P.content_hash(a) == P.content_hash(b)
    # re-serialised with different whitespace / key order -> same hash
    assert P.content_hash(json.loads(json.dumps(a, indent=4))) == P.content_hash(a)


def test_hash_differs_when_any_value_changes():
    a = {"id": "pat:fixture-a", "props": {"name": "A"}}
    b = {"id": "pat:fixture-a", "props": {"name": "B"}}
    c = {"id": "pat:fixture-a", "props": {"name": "A"}, "extra": 1}
    assert len({P.content_hash(a), P.content_hash(b), P.content_hash(c)}) == 3


def test_russian_text_hashes_as_utf8_without_escaping():
    obj = {"props": {"summary": "привязка лицензии"}}
    canon = P.canonical_json(obj)
    assert "привязка лицензии" in canon
    assert "\\u" not in canon
    assert P.content_hash(obj) == hashlib.sha256(canon.encode("utf-8")).hexdigest()


def test_content_hash_is_64_lowercase_hex():
    h = P.content_hash({"id": "pat:fixture-a"})
    assert len(h) == 64
    assert h == h.lower()
    assert all(ch in "0123456789abcdef" for ch in h)


def test_src_line_id_ignores_line_number_but_tracks_content():
    h1 = P.content_hash({"id": "pat:fixture-a"})
    h2 = P.content_hash({"id": "pat:fixture-a", "props": {"name": "changed"}})
    sid = P.src_line_id("graph/nodes/demo.jsonl", "pat:fixture-a", h1)
    assert sid == f"graph/nodes/demo.jsonl#pat:fixture-a@{h1[:16]}"
    # same content, different canon line -> identical id (D1)
    assert sid == P.src_line_id("graph/nodes/demo.jsonl", "pat:fixture-a", h1)
    # changed content -> different id
    assert sid != P.src_line_id("graph/nodes/demo.jsonl", "pat:fixture-a", h2)


def test_edge_record_key_uppercases_type():
    assert P.edge_record_key("a", "solves", "b") == "a|SOLVES|b"
    assert P.edge_record_key("pat:fixture-a", "IMPLEMENTED_BY", "tech:fixture-b") == \
        "pat:fixture-a|IMPLEMENTED_BY|tech:fixture-b"


def test_canon_relpath_never_returns_absolute_path(tmp_path):
    root = tmp_path / "tree"
    inside = root / "graph" / "nodes"
    inside.mkdir(parents=True)
    rel = P.canon_relpath(inside, "demo.jsonl", root)
    assert rel == "graph/nodes/demo.jsonl"
    assert ":" not in rel and "\\" not in rel

    outside = tmp_path / "elsewhere" / "nodes"
    outside.mkdir(parents=True)
    rel2 = P.canon_relpath(outside, "collected.jsonl", root)
    assert rel2 == "nodes/collected.jsonl"
    assert ":" not in rel2 and "\\" not in rel2


def test_stamp_returns_exactly_the_four_keys():
    obj = {"id": "pat:fixture-a", "labels": ["Pattern"]}
    s = P.stamp("graph/nodes/demo.jsonl", 7, "pat:fixture-a", obj)
    assert set(s) == {"src_file", "src_line", "content_hash", "src_line_id"}
    assert s["src_file"] == "graph/nodes/demo.jsonl"
    assert s["src_line"] == 7 and isinstance(s["src_line"], int)
    assert s["content_hash"] == P.content_hash(obj)
    assert s["src_line_id"] == P.src_line_id("graph/nodes/demo.jsonl",
                                             "pat:fixture-a", s["content_hash"])


def test_stamp_survives_a_canon_line_move():
    obj = {"id": "pat:fixture-a", "labels": ["Pattern"]}
    moved = P.stamp("graph/nodes/demo.jsonl", 5, "pat:fixture-a", obj)
    original = P.stamp("graph/nodes/demo.jsonl", 2, "pat:fixture-a", obj)
    assert moved["src_line_id"] == original["src_line_id"]
    assert moved["content_hash"] == original["content_hash"]
    assert moved["src_line"] != original["src_line"]


# ------------------------------------------------------------------ failpoints

def test_failpoint_is_inert_when_unset_or_different(monkeypatch):
    monkeypatch.delenv(failpoints.ENV, raising=False)
    calls = []
    failpoints.failpoint("before-neo4j", on_hit=lambda: calls.append(1))
    assert calls == []
    assert not failpoints.enabled("before-neo4j")

    monkeypatch.setenv(failpoints.ENV, "before-purge")
    failpoints.failpoint("before-neo4j", on_hit=lambda: calls.append(1))
    assert calls == []
    assert failpoints.enabled("before-purge")
    assert not failpoints.enabled("before-neo4j")


def test_failpoint_calls_on_hit_exactly_once(monkeypatch, capsys):
    monkeypatch.setenv(failpoints.ENV, "before-neo4j")
    calls = []
    failpoints.failpoint("before-neo4j", on_hit=lambda: calls.append(1))
    assert calls == [1]
    assert "FAILPOINT before-neo4j" in capsys.readouterr().out


def test_crash_injected_is_a_base_exception():
    assert issubclass(failpoints.CrashInjected, BaseException)


def test_default_abort_exits_137_with_only_the_marker_line():
    env = dict(os.environ)
    env[failpoints.ENV] = "x"
    r = subprocess.run(
        [sys.executable, "-c", "import failpoints; failpoints.failpoint('x')"],
        cwd=str(LOADER_DIR), env=env, capture_output=True, text=True,
        encoding="utf-8")
    assert r.returncode == 137
    assert r.stdout.strip() == "FAILPOINT x"
