"""Tests for loader/surreal_client.py (plan §3.0, Stage 1 RED-first).

Stub-server based: in-process http.server on an ephemeral port; no network,
no live stack. load_graph URL/NS/DB/_basic are monkeypatched so the client's
lazy per-call lookups resolve to the stub (the client must follow the
load_graph globals at call time — that is what keeps scratch-ns redirection
and env changes working).
"""
import base64
import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest


# ------------------------------------------------------------------ stub

class StubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        # one TCP connection = one setup() call; keep-alive requests stay here
        self.server.stats["conns"] += 1

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n).decode("utf-8")
        self.server.stats["requests"] += 1
        self.server.stats["headers"] = dict(self.headers)
        s = self.server
        if (s.drop_first and s.stats["requests"] == 1) or s.drop_all:
            # kill the socket with no response -> client must reconnect+retry
            self.close_connection = True
            self.connection.close()
            return
        mode = self.server.mode
        if mode == "http500":
            raw = b'{"code":500,"description":"boom"}'
            self.send_response(500)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        stmts = [s for s in body.split(";") if s.strip()]
        out = self.server.results[:len(stmts)] if self.server.results else \
            [{"result": [], "status": "OK", "time": "0"}] * len(stmts)
        raw = json.dumps(out).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def make_stub(mode="ok", drop_first=False, drop_all=False, results=None):
    srv = HTTPServer(("127.0.0.1", 0), StubHandler)
    srv.mode = mode
    srv.drop_first = drop_first
    srv.drop_all = drop_all
    srv.results = results or []
    srv.stats = {"conns": 0, "requests": 0, "headers": {}}
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


@pytest.fixture()
def stub_env(monkeypatch):
    import load_graph as LG

    def install(**kw):
        srv = make_stub(**kw)
        fake = base64.b64encode(b"fake:pw").decode()
        monkeypatch.setattr(LG, "URL", f"http://127.0.0.1:{srv.server_port}")
        monkeypatch.setattr(LG, "NS", "kb")
        monkeypatch.setattr(LG, "DB", "kg")
        monkeypatch.setattr(LG, "_basic", lambda: fake)
        return srv
    yield install


# ------------------------------------------------------------------ tests

def test_two_calls_reuse_one_connection(stub_env, monkeypatch):
    """Test 1: two sequential calls ride ONE server-side connection."""
    import surreal_client
    srv = stub_env()
    surreal_client.rpc_single("SELECT count() FROM pattern GROUP ALL;")
    surreal_client.rpc_single("SELECT count() FROM project GROUP ALL;")
    assert srv.stats["requests"] == 2
    assert srv.stats["conns"] == 1  # keep-alive: no second TCP connection


def test_first_connection_drop_then_success_retried_once(stub_env):
    """Test 2: connection dropped under us -> reconnect once, retry the whole
    POST once, result correct (replaces urllib's fresh-connection behavior)."""
    import surreal_client
    srv = stub_env(drop_first=True)
    out = surreal_client.rpc_single("SELECT count() FROM pattern GROUP ALL;")
    assert out[0]["status"] == "OK"
    assert srv.stats["requests"] == 2  # 1 dropped attempt + 1 successful retry


def test_http_500_raises_runtime_error(stub_env):
    """Test 3: HTTP 500 -> RuntimeError with the legacy 'HTTP 500' message."""
    import surreal_client
    stub_env(mode="http500")
    with pytest.raises(RuntimeError) as ei:
        surreal_client.rpc_single("SELECT count() FROM pattern GROUP ALL;")
    assert "HTTP 500" in str(ei.value)


def test_multi_statement_order_and_err_handling(stub_env):
    """Test 4: batch results in statement order; ERR -> exact legacy message
    (raise under tolerate=False, per-statement entries under tolerate=True)."""
    import surreal_client
    q1 = "SELECT key FROM project LIMIT 10;"
    q2 = "SELECT key FROM tech LIMIT 10;"
    q3 = "SELECT key FROM asset LIMIT 10;"
    srv = stub_env(results=[
        {"result": [{"key": "p1"}], "status": "OK", "time": "0"},
        {"result": "no table tech", "status": "ERR", "time": "0"},
        {"result": [{"key": "a1"}], "status": "OK", "time": "0"},
    ])
    with pytest.raises(RuntimeError) as ei:
        surreal_client.rpc_batch([q1, q2, q3], tolerate=False)
    assert str(ei.value) == f"query error: no table tech :: {q2[:160]}"

    res = surreal_client.rpc_batch([q1, q2, q3], tolerate=True)
    assert res[0] == ("OK", [{"key": "p1"}])
    assert res[1] == ("ERR", f"query error: no table tech :: {q2[:160]}")
    assert res[2] == ("OK", [{"key": "a1"}])
    assert srv.stats["requests"] == 2  # one POST per rpc_batch invocation


def test_connfail_per_statement_when_tolerating(stub_env):
    """Test 4b (per-leg bookkeeping): connection-level failure under
    tolerate=True -> one CONNFAIL entry per statement of the failed POST,
    the original OSError-family exception preserved as payload."""
    import surreal_client
    qs = [f"SELECT key FROM t{i};" for i in range(3)]
    stub_env(drop_all=True)
    res = surreal_client.rpc_batch(qs, tolerate=True)
    assert len(res) == 3
    assert all(status == "CONNFAIL" for status, _ in res)
    payload = res[0][1]
    assert isinstance(payload, (OSError, http.client.HTTPException))
    # the same exception object is shared per failed POST (counted once per leg)
    assert res[1][1] is payload and res[2][1] is payload


def test_auth_ns_db_headers_present_and_equal(stub_env):
    """Test 5: auth/NS/DB headers present and equal to the values
    load_graph._basic()/NS/DB produce; content headers byte-equivalent."""
    import surreal_client
    import load_graph as LG
    srv = stub_env()
    surreal_client.rpc_single("SELECT count() FROM pattern GROUP ALL;")
    h = srv.stats["headers"]
    assert h["Authorization"] == "Basic " + LG._basic()
    assert h["Surreal-NS"] == LG.NS == "kb"
    assert h["Surreal-DB"] == LG.DB == "kg"
    assert h["Accept"] == "application/json"
    assert h["Content-Type"] == "text/plain"
