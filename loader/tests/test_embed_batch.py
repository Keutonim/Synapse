"""Tests for the A1 batch embed path (plan §3.1, Stage 3 RED-first).

embed_batch() posts ONE /api/embed request per chunk of texts; main() keeps
its selection logic, doc prefix, per-text model-aware vec_sha, the exact
legacy UPDATE statement formatting, progress prints and the untouched single
query embed(). Stub HTTP servers for Ollama + Surreal; no network, no DB.

Test 5 note: "zero stale rows -> no HTTP calls" means no Ollama calls and no
UPDATE statements; the staleness SELECT itself must still run (that is how
staleness is determined).
"""
import json
import math
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import embed as E
import load_graph as LG

VEC = [0.5] * 768


def _rows(n):
    return [{"key": f"pat:k{i:03d}", "search_txt": f"text number {i:03d}",
             "embedding": None, "embedding_sha": None} for i in range(n)]


class OllamaStub(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n))
        self.server.bodies.append(body)
        self.server.requests += 1
        if self.server.mode == "wrong_dim":
            vecs = [[0.5] * 767 for _ in body["input"]]
        elif self.server.mode == "nan":
            vecs = [[math.nan] + [0.5] * 767 for _ in body["input"]]
        else:
            vecs = [list(VEC) for _ in body["input"]]
        raw = json.dumps({"embeddings": vecs}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class SurrealStub(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n).decode("utf-8")
        self.server.bodies.append(body)
        self.server.requests += 1
        out = []
        for stmt in (s for s in body.split("\n") if s.strip()):
            if "SELECT key, search_txt" in stmt:
                out.append({"result": self.server.rows, "status": "OK", "time": "0"})
            else:  # UPDATE ...
                out.append({"result": [], "status": "OK", "time": "0"})
        raw = json.dumps(out).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def make_stubs(monkeypatch, rows, mode="ok"):
    ollama = HTTPServer(("127.0.0.1", 0), OllamaStub)
    ollama.bodies, ollama.requests, ollama.mode = [], 0, mode
    surreal = HTTPServer(("127.0.0.1", 0), SurrealStub)
    surreal.bodies, surreal.requests, surreal.rows = [], 0, rows
    for srv in (ollama, surreal):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(E, "OLLAMA", f"http://127.0.0.1:{ollama.server_port}")
    monkeypatch.setattr(LG, "URL", f"http://127.0.0.1:{surreal.server_port}")
    return ollama, surreal


def all_update_stmts(surreal):
    stmts = []
    for body in surreal.bodies:
        for s in body.split("\n"):
            if s.strip().startswith("UPDATE"):
                stmts.append(s.strip())
    return stmts


def expected_stmts(rows, doc_prefix):
    """Legacy per-row UPDATE formatting (embed.py L93 verbatim)."""
    return [f"UPDATE {LG.rid(r['key'])} SET embedding = {LG.esc(list(VEC))}, "
            f"embedding_sha = {LG.esc(E.vec_sha(E.MODEL, r['search_txt'][:2000]))};"
            for r in rows]


def run_main(capsys):
    E.main()
    return capsys.readouterr().out


def test_one_ollama_post_per_chunk(monkeypatch, capsys):
    """Test 1: N=70 rows, chunk=32 -> Ollama calls of 32/32/6, exact body."""
    ollama, surreal = make_stubs(monkeypatch, _rows(70))
    out = run_main(capsys)
    assert out.startswith("patterns to embed: 70\n")
    assert ollama.requests == 3
    assert [len(b["input"]) for b in ollama.bodies] == [32, 32, 6]
    _, doc_prefix = E.prefixes(E.MODEL)
    all_txts = [doc_prefix + r["search_txt"] for r in _rows(70)]
    assert ollama.bodies[0]["input"] == all_txts[:32]
    assert ollama.bodies[1]["input"] == all_txts[32:64]
    assert ollama.bodies[2]["input"] == all_txts[64:]
    assert ollama.bodies[0]["model"] == E.MODEL
    assert "prompt" not in ollama.bodies[0]     # batch shape, not /api/embeddings


def test_doc_prefix_and_model_aware_sha_per_row(monkeypatch, capsys):
    """Test 2: prefix on every input text; stored embedding_sha equals
    vec_sha(MODEL, txt) for each row (legacy statement formatting)."""
    rows = _rows(5)
    ollama, surreal = make_stubs(monkeypatch, rows)
    run_main(capsys)
    _, doc_prefix = E.prefixes(E.MODEL)
    assert ollama.bodies[0]["input"] == [doc_prefix + r["search_txt"] for r in rows]
    assert all_update_stmts(surreal) == expected_stmts(rows, doc_prefix)


def test_validation_wrong_dim_and_nan(monkeypatch, capsys):
    """Test 3: wrong-dim / NaN vectors from the stub -> RuntimeError with the
    exact legacy _validate_vector messages."""
    ollama, surreal = make_stubs(monkeypatch, _rows(2), mode="wrong_dim")
    with pytest.raises(RuntimeError, match=r"unexpected embedding dim 767"):
        run_main(capsys)
    ollama, surreal = make_stubs(monkeypatch, _rows(2), mode="nan")
    with pytest.raises(RuntimeError,
                       match="embedding vector has non-finite values"):
        run_main(capsys)


def test_batched_update_bodies_legacy_format(monkeypatch, capsys):
    """Test 4: Surreal receives multi-statement UPDATE bodies; per-row
    statements identical to the legacy formatting, rows in order."""
    rows = _rows(3)
    ollama, surreal = make_stubs(monkeypatch, rows)
    run_main(capsys)
    stmts = all_update_stmts(surreal)
    assert stmts == expected_stmts(rows, None)
    assert any("\nUPDATE" in b or b.count("UPDATE") >= 2
               for b in surreal.bodies)        # multi-statement body, not per-row POSTs
    assert surreal.requests == 1 + 1           # SELECT + one batched UPDATE POST


def test_zero_stale_rows_no_calls(monkeypatch, capsys):
    """Test 5: zero stale rows -> no Ollama calls, no UPDATE statements,
    stdout exactly 'patterns to embed: 0\\nembeddings done\\n'."""
    rows = [{"key": "k0", "search_txt": "t",
             "embedding": [0.1] * 768,
             "embedding_sha": E.vec_sha(E.MODEL, "t")}]  # fresh row
    ollama, surreal = make_stubs(monkeypatch, rows)
    out = run_main(capsys)
    assert out == "patterns to embed: 0\nembeddings done\n"
    assert ollama.requests == 0
    assert all_update_stmts(surreal) == []
    assert surreal.requests == 1               # only the staleness SELECT


def test_progress_lines_every_20(monkeypatch, capsys):
    """Test 6: rows=70 -> progress lines '  20/70', '  40/70', '  60/70'."""
    ollama, surreal = make_stubs(monkeypatch, _rows(70))
    out = run_main(capsys)
    assert "  20/70" in out and "  40/70" in out and "  60/70" in out
    assert "  70/70" not in out
    lines = out.splitlines()
    assert lines[0] == "patterns to embed: 70"
    assert lines[-1] == "embeddings done"
