"""Contract tests for loader/kb_mcp.py (plan Phase 3, steps 3.1-3.2).

RED-first: these tests pin the MCP connector contract BEFORE the implementation
exists. They are integration tests against the live loopback stores (SurrealDB
:8123, Neo4j :7687) plus the canonical JSONL, mirroring the brief's contract:

  kb_search   RU+EN parity with ask.py cmd_search (baseline captured in-process,
              RU never via shell argv -- analyst edge case 7)
  kb_node     full props + evidence[] + confidence, equal to canon, plus the
              four provenance fields and the top-level provenance object (D7)
  kb_neighbors in/out edges separated by direction and type (A1-corrected)
  kb_stats    counts == canon JSONL parsed counts (labels/confidence/edge-types)
  kb_neo      A13 read-only guard incl. newline/tab/CALL-with-writes bypasses
  store-down  {"error":"store_unavailable","hint":"tools/start-all.ps1 start (Windows) | tools/start-all.sh (Linux)"}
  stdio       MCP initialize/tools/list/tools/call + RU UTF-8 roundtrip as data

kb_mcp is imported lazily inside each test so the RED run shows per-test
FAILURES (feature missing) rather than a collection error.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

LOADER = Path(__file__).resolve().parents[1]
ROOT = LOADER.parent


def _mcp():
    """Lazy import so RED fails per test with ModuleNotFoundError."""
    import kb_mcp
    return kb_mcp


# ---------------------------------------------------------------- canon fixture

@pytest.fixture(scope="function")
def canon():
    """Parse canonical JSONL exactly like the loader does (collected.jsonl
    preferred, comments/blank lines skipped). Edge counts mirror loader
    semantics: dangling edges (endpoint not in node ids) are skipped.

    Function-scoped: canon is parsed immediately before each store query, so
    an external rebuild landing mid-suite cannot stale the fixture
    (rebuilds change node counts mid-run; parsing late avoids stale expectations)."""
    return _parse_canon()


def _parse_canon() -> dict:
    from load_graph import NODES_DIR, EDGES_DIR, read_jsonl

    nodes = [o for _, _, o in read_jsonl(NODES_DIR)]
    ids = {o["id"] for o in nodes}
    labels: dict[str, int] = {}
    confidence: dict[str, int] = {}
    for o in nodes:
        conf = o.get("confidence", "verified")
        for lab in o["labels"]:
            t = lab.lower()
            labels[t] = labels.get(t, 0) + 1
            confidence[conf] = confidence.get(conf, 0) + 1
    edge_types: dict[str, int] = {}
    edges = []
    for _, _, o in read_jsonl(EDGES_DIR):
        if o["src"] not in ids or o["dst"] not in ids:
            continue
        t = o["type"].lower()
        edge_types[t] = edge_types.get(t, 0) + 1
        edges.append(o)
    return {"nodes": nodes, "ids": ids, "labels": labels,
            "confidence": confidence, "edge_types": edge_types, "edges": edges}


@pytest.fixture(scope="session")
def stores_up():
    """Both loopback stores must be reachable (ops: tools/start-all.ps1)."""
    from load_graph import rpc
    rpc("SELECT count() FROM pattern GROUP ALL;")
    from neo4j import GraphDatabase
    pw = (ROOT / "runtime" / "neo4j.pass").read_text(encoding="utf-8").strip()
    drv = GraphDatabase.driver(os.environ.get("NEO4J_URI", "bolt://127.0.0.1:7687"),
                               auth=("neo4j", pw))
    drv.verify_connectivity()
    drv.close()
    return True


def _ask_search_keys(text: str) -> list[str]:
    """Baseline: ask.py cmd_search stdout, parsed to ordered canonical keys.
    In-process capture -- RU text is Python data, never shell argv."""
    import contextlib
    import io
    import ask
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ask.cmd_search(text)
    keys = []
    for line in buf.getvalue().splitlines():
        if line.startswith("- "):
            tok = line[2:].split()[0]
            keys.append(tok.replace(" [contains]", ""))
    return keys


RU_QUERY = "привязка"          # privyazka
RU_HARD_QUERY = "заявка"       # zayavka (known-hard kb_ru stemming form)
EN_QUERY = "license protection token"


# ---------------------------------------------------------------- kb_search

@pytest.mark.parametrize("query", [RU_QUERY, RU_HARD_QUERY, EN_QUERY])
def test_kb_search_parity_with_ask(query, stores_up):
    m = _mcp()
    baseline = _ask_search_keys(query)
    assert baseline, "ask.py baseline must not be empty for the parity query"
    res = m.kb_search(query)
    assert isinstance(res, dict) and "results" in res
    got = [r["id"] for r in res["results"]]
    assert got == baseline, f"kb_search order/keys diverge from ask.py for {query!r}"
    for r in res["results"]:
        assert set(r) >= {"id", "label", "name", "score", "snippet", "provenance"}
        assert isinstance(r["score"], (int, float))
        assert set(r["provenance"]) == {"src_line_id", "src_file", "src_line",
                                        "content_hash"}
    assert isinstance(res["contains_used"], bool)


def test_kb_search_limit(stores_up):
    m = _mcp()
    full = m.kb_search(RU_QUERY)["results"]
    short = m.kb_search(RU_QUERY, limit=3)["results"]
    assert len(short) == min(3, len(full))
    assert short == full[:3]


# ---------------------------------------------------------------- kb_node

def test_kb_node_full_props_evidence_confidence(canon, stores_up):
    m = _mcp()
    node = next(o for o in canon["nodes"]
                if o["labels"] == ["Pattern"] and o.get("evidence"))
    res = m.kb_node(node["id"])
    assert res["key"] == node["id"]
    assert res["props"] == node.get("props", {})
    assert res["evidence"] == node.get("evidence", [])
    assert res["confidence"] == node.get("confidence", "verified")
    assert "embedding" not in res
    # D7: the row carries the four fields and a uniform provenance object;
    # the row is otherwise unchanged, so the canon comparison above still holds
    assert set(res["provenance"]) == {"src_line_id", "src_file", "src_line",
                                      "content_hash"}
    for f in ("src_file", "src_line", "content_hash", "src_line_id"):
        assert res[f] == res["provenance"][f]
    assert res["src_line_id"].startswith(f"{res['src_file']}#{node['id']}@")


def test_kb_node_not_found(stores_up):
    m = _mcp()
    res = m.kb_node("pat:no-such-node-kbmcp-test")
    assert res.get("error") == "not_found"


# ---------------------------------------------------------------- kb_neighbors

def test_kb_neighbors_directions_and_types(canon, stores_up):
    m = _mcp()
    nid = "proj:aurora-notes"
    assert nid in canon["ids"]
    exp_out: dict[str, list[str]] = {}
    exp_in: dict[str, list[str]] = {}
    for e in canon["edges"]:
        t = e["type"].lower()
        if e["src"] == nid:
            exp_out.setdefault(t, []).append(e["dst"])
        if e["dst"] == nid:
            exp_in.setdefault(t, []).append(e["src"])
    res = m.kb_neighbors(nid)
    assert res["id"] == nid
    assert {t: sorted(v) for t, v in res["out"].items()} == \
           {t: sorted(v) for t, v in exp_out.items()}
    assert {t: sorted(v) for t, v in res["in"].items()} == \
           {t: sorted(v) for t, v in exp_in.items()}
    assert exp_out and exp_in, "fixture node must have both directions"
    # D7: the new sibling key; out/in above must stay exactly as they were
    keys = [(e["direction"], e["type"], e["src"], e["dst"]) for e in res["edges"]]
    assert keys == sorted(keys)
    for e in res["edges"]:
        assert set(e) == {"type", "direction", "src", "dst", "provenance"}
        assert set(e["provenance"]) == {"src_line_id", "src_file", "src_line",
                                        "content_hash"}


# ---------------------------------------------------------------- kb_stats

def test_kb_stats_matches_canon(canon, stores_up):
    m = _mcp()
    res = m.kb_stats()
    if (res.get("labels") != canon["labels"]
            or res.get("confidence") != canon["confidence"]
            or res.get("edge_types") != canon["edge_types"]):
        # An external rebuild writes canon BEFORE loading the stores; if one
        # lands in this window, re-parse + re-query once, then enforce strict
        # parity (no weakening of the contract).
        import time
        time.sleep(3)
        canon = _parse_canon()
        res = m.kb_stats()
    assert res["labels"] == canon["labels"]
    assert res["confidence"] == canon["confidence"]
    assert res["edge_types"] == canon["edge_types"]
    assert res["health"] == {"surreal": "ok", "neo4j": "ok"}


# ---------------------------------------------------------------- kb_neo guard

MUTATIONS = [
    "MATCH (n) SET n.x=1 RETURN n",
    "MATCH (n) DELETE n",
    "MATCH (n) DETACH DELETE n",
    "CREATE (n:KbMcpTest {id:'x'})",
    "MERGE (n:KbMcpTest {id:'x'})",
    "DROP INDEX pattern_ftx",
    "MATCH (n) REMOVE n.x",
    "MATCH (n)\nSET n.x=1 RETURN n",          # newline bypass (A13)
    "MATCH (n)\tSET n.x=1 RETURN n",          # tab bypass
    "MATCH (n) SeT n.x=1 RETURN n",           # mixed case
    "CALL db.createLabel('KbMcpTest')",       # CALL-with-writes
    "CALL apoc.create.node(['KbMcpTest'], {})",
    "CALL apoc.merge.node(['KbMcpTest'], {id:'x'}, {})",
]


@pytest.mark.parametrize("cypher", MUTATIONS)
def test_kb_neo_guard_rejects_mutations(cypher):
    m = _mcp()
    assert m.is_readonly_cypher(cypher) is False


@pytest.mark.parametrize("cypher", [
    "MATCH (n) RETURN count(n) AS c",
    "MATCH (n) WHERE n.name CONTAINS 'remove' RETURN n LIMIT 1",
    "MATCH (n) WHERE n.summary CONTAINS 'SET' RETURN n LIMIT 1",
    "CALL db.index.fulltext.queryNodes('pattern_ftx', 'привязка') "
    "YIELD node, score RETURN node.id AS id, score LIMIT 3",
])
def test_kb_neo_guard_allows_reads(cypher):
    m = _mcp()
    assert m.is_readonly_cypher(cypher) is True


@pytest.mark.parametrize("cypher", MUTATIONS)
def test_kb_neo_tool_rejects_mutations(stores_up, cypher):
    m = _mcp()
    res = m.kb_neo(cypher)
    assert res.get("error") == "read_only", f"mutation not rejected: {cypher!r}"


def test_kb_neo_read_count(canon, stores_up):
    m = _mcp()
    res = m.kb_neo("MATCH (n) RETURN count(n) AS c")
    assert res["rows"] == [{"c": len(canon["nodes"])}]


def test_kb_neo_read_with_write_literal(stores_up):
    m = _mcp()
    res = m.kb_neo("MATCH (n) WHERE n.name CONTAINS 'remove' RETURN n.id AS id LIMIT 1")
    assert "rows" in res and "error" not in res


# ---------------------------------------------------------------- store-down

DEAD_SURREAL = "http://127.0.0.1:1"          # reserved port, instant refusal
DEAD_NEO = "bolt://127.0.0.1:1"
STORE_DOWN = {"error": "store_unavailable",
              "hint": "tools/start-all.ps1 start (Windows) | tools/start-all.sh (Linux)"}


def test_store_down_surreal(monkeypatch):
    m = _mcp()
    import load_graph
    monkeypatch.setattr(load_graph, "URL", DEAD_SURREAL)
    for res in (m.kb_search(RU_QUERY), m.kb_node("pat:demo-hwid-guard"),
                m.kb_neighbors("proj:aurora-notes"), m.kb_stats()):
        assert res.get("error") == STORE_DOWN["error"]
        assert res.get("hint") == STORE_DOWN["hint"]


def test_store_down_neo4j(monkeypatch):
    m = _mcp()
    monkeypatch.setenv("NEO4J_URI", DEAD_NEO)
    monkeypatch.setenv("KB_NEO_TIMEOUT", "1")
    res = m.kb_neo("MATCH (n) RETURN count(n) AS c")
    assert res.get("error") == STORE_DOWN["error"]
    assert res.get("hint") == STORE_DOWN["hint"]


# ---------------------------------------------------------------- stdio wire

def _stdio_session(requests: list[dict], timeout: int = 120):
    """Spawn kb_mcp.py, feed newline-delimited JSON-RPC as UTF-8 bytes, collect
    responses. RU strings travel as JSON data, never as shell argv.

    stdin stays OPEN until every expected response arrives: closing it early
    lets the server exit on EOF before the last request completes (observed
    with FastMCP during the U6 probe). A watchdog kills a hung server."""
    import threading
    import time
    payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in requests)
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(LOADER / "kb_mcp.py")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=str(LOADER), env=env)
    watchdog = threading.Timer(timeout, proc.kill)
    watchdog.start()
    try:
        proc.stdin.write(payload.encode("utf-8"))
        proc.stdin.flush()
        want = {r["id"] for r in requests if "id" in r}
        seen: dict[int, dict] = {}
        msgs = []
        for raw in proc.stdout:
            line = raw.decode("utf-8").strip()
            if not line:
                continue
            m = json.loads(line)   # every stdout line must be valid JSON-RPC
            msgs.append(m)
            if m.get("id") in want:
                seen[m["id"]] = m
            if want <= seen.keys():
                break
        proc.stdin.close()
        proc.wait(timeout=15)
        err = proc.stderr.read().decode("utf-8", errors="replace")
    finally:
        watchdog.cancel()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert proc.returncode == 0, f"server exit {proc.returncode}: {err[-800:]!r}"
    assert want <= seen.keys(), f"missing responses {want - seen.keys()}: {err[-800:]!r}"
    return seen, msgs


def test_stdio_handshake_tools_and_utf8_roundtrip(canon, stores_up):
    m = _mcp()
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                       "clientInfo": {"name": "pytest", "version": "0"}}}
    initialized = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    list_tools = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    search = {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
              "params": {"name": "kb_search", "arguments": {"text": RU_QUERY}}}
    mutate = {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
              "params": {"name": "kb_neo",
                         "arguments": {"cypher": "MATCH (n) SET n.x=1 RETURN n"}}}
    count = {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
             "params": {"name": "kb_neo",
                        "arguments": {"cypher": "MATCH (n) RETURN count(n) AS c"}}}
    by_id, msgs = _stdio_session([init, initialized, list_tools, search, mutate, count])

    # initialize handshake
    res = by_id[1]["result"]
    assert isinstance(res["protocolVersion"], str)
    assert "tools" in res["capabilities"]
    assert res["serverInfo"]["name"] == "kb-mcp"

    # tool surface: exactly the five read-only tools, no kb_sql, no mutation tools
    tools = by_id[2]["result"]["tools"]
    names = {t["name"] for t in tools}
    assert names == {"kb_search", "kb_node", "kb_neighbors", "kb_stats", "kb_neo"}
    for t in tools:
        assert t["inputSchema"]["type"] == "object"

    # RU UTF-8 roundtrip: wire results identical to the in-process contract call
    content = by_id[3]["result"]["content"]
    assert content[0]["type"] == "text"
    wire_search = json.loads(content[0]["text"])
    assert wire_search["results"] == m.kb_search(RU_QUERY)["results"]
    assert [r["id"] for r in wire_search["results"]] == _ask_search_keys(RU_QUERY)

    # mutation rejected over the wire
    wire_mut = json.loads(by_id[4]["result"]["content"][0]["text"])
    assert wire_mut.get("error") == "read_only"

    # read-only cypher works over the wire
    wire_count = json.loads(by_id[5]["result"]["content"][0]["text"])
    assert wire_count["rows"] == [{"c": len(canon["nodes"])}]

    # no stray non-JSON stdout (protocol channel purity)
    assert all("jsonrpc" in msg for msg in msgs)