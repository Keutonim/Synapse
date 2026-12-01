"""Tests for the A3 fan-out collapse (plan §3.3, Stage 2 RED-first).

ask.py cmd_search and ui/server.py hybrid_search must pack the BM25/CONTAINS
legs into at most 60-statement POSTs over a keep-alive connection while their
client-side RRF scores, result order, warning lines, fallback marker and
[contains] flags stay byte-identical to the legacy per-leg loop.

Method: an in-process stub Surreal server serves canned per-statement results
(matched by statement substrings, one result object per statement in order —
probe F1). Parity = batched implementation output vs a verbatim copy of the
pre-A3 legacy loop (kept in this file) driven through the same stub. Collapse
= number of HTTP POSTs (12 legs -> 1 BM25 POST + 1 vector POST).
"""
import importlib.util
import json
import re
import socket
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

import embed as E
import load_graph as LG
from surreal_client import rpc_single

TABLES3 = ["project", "tech", "pattern"]
WORDS2 = ["w1", "w2"]

# canned rows (deterministic; keys chosen so no key collides across tables)
ROWS = {
    ("project", "search_txt", "w1"): [
        {"key": "p1", "name": "P one", "summary": "s p1"},
        {"key": "p2", "name": "P two", "summary": "s p2"}],
    ("project", "search_en", "w2"): [
        {"key": "p3", "name": "P three", "summary": "s p3"}],
    ("tech", "search_txt", "w1"): [
        {"key": "t1", "name": "T one", "summary": "s t1"}],
    ("tech", "search_en", "w2"): [
        {"key": "t2", "name": "T two", "summary": "s t2"},
        {"key": "t3", "name": "T three", "summary": "s t3"}],
    ("pattern", "search_txt", "w1"): [],
    ("pattern", "search_en", "w2"): [
        {"key": "kp1", "name": "K one", "summary": "s kp1"}],
}
KN_ROWS = [{"key": "kn1", "name": "KN one", "summary": "s kn1", "vdist": 0.1}]
CONTAINS_ROWS = {("pattern", "w1"): [{"key": "c1", "name": "C one", "summary": "s c1"}]}
ERR_MSG = "canned boom"


# ------------------------------------------------------------------ stub

class StubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n).decode("utf-8")
        self.server.stats["requests"] += 1
        if len([s for s in body.split(";") if s.strip()]) > 1:
            self.server.stats["multi_posts"] += 1
        out = []
        for stmt in (s for s in body.split(";") if s.strip()):
            out.append(self._answer(stmt))
        raw = json.dumps(out).encode("utf-8")
        if self.server.mode == "http500":
            raw = b'{"code":500,"description":"stub boom"}'
            self.send_response(500)
        else:
            self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _answer(self, stmt):
        srv = self.server
        if srv.mode == "err_all":
            return {"result": ERR_MSG, "status": "ERR", "time": "0"}
        if "vector::distance::knn" in stmt:
            return {"result": KN_ROWS, "status": "OK", "time": "0"}
        if "@@" in stmt:  # BM25 leg
            for (tbl, col, w), rows in ROWS.items():
                if f"FROM {tbl} " in stmt and f"{col} @@ \"{w}\"" in stmt:
                    if srv.err_leg == (tbl, col, w):
                        return {"result": ERR_MSG, "status": "ERR", "time": "0"}
                    return {"result": rows, "status": "OK", "time": "0"}
            return {"result": [], "status": "OK", "time": "0"}
        if "CONTAINS" in stmt:  # fallback leg
            for (tbl, w), rows in CONTAINS_ROWS.items():
                if f"FROM {tbl} " in stmt and f"CONTAINS \"{w}\"" in stmt:
                    return {"result": rows, "status": "OK", "time": "0"}
            return {"result": [], "status": "OK", "time": "0"}
        return {"result": [], "status": "OK", "time": "0"}


def make_stub(mode="ok", err_leg=None):
    srv = HTTPServer(("127.0.0.1", 0), StubHandler)
    srv.mode = mode
    srv.err_leg = err_leg
    srv.stats = {"requests": 0, "multi_posts": 0}
    import threading
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture()
def patched(monkeypatch):
    """Point loader modules at a fresh stub; pin tables + fake embed vector."""
    def install(err_leg=None, mode="ok"):
        srv = make_stub(mode=mode, err_leg=err_leg)
        monkeypatch.setattr(LG, "URL", f"http://127.0.0.1:{srv.server_port}")
        monkeypatch.setattr("ask.TABLES", list(TABLES3))
        monkeypatch.setattr(E, "embed", lambda text: [0.1, 0.2])
        return srv
    yield install


@pytest.fixture()
def ui(monkeypatch, patched):
    """ui/server.py loaded by path, wired to the SAME stub install."""
    spec = importlib.util.spec_from_file_location(
        "ui_server_under_test_a3", Path(__file__).resolve().parents[2] / "ui" / "server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def install(err_leg=None, mode="ok"):
        srv = patched(err_leg=err_leg, mode=mode)
        monkeypatch.setattr(mod, "SURREAL_URL", f"http://127.0.0.1:{srv.server_port}")
        monkeypatch.setattr(mod, "SURREAL_AUTH", "Basic fake")
        monkeypatch.setattr(mod, "TABLES", list(TABLES3))
        monkeypatch.setattr(mod, "embed", lambda text: [0.1, 0.2])
        return srv

    yield mod, install


# ------------------------------------------------- legacy reference (verbatim)

def _legacy_search():
    """Verbatim pre-A3 ask.py cmd_search loop (per-leg rpc, client-side RRF).
    Returns (ranked, contains_used, warnings)."""
    scores = {}
    ft_hits = 0
    warnings = []
    for tbl in TABLES3:
        for col in ("search_txt", "search_en"):
            for w in WORDS2:
                try:
                    ft = rpc_single(f"SELECT key, name, summary FROM {tbl} "
                                    f"WHERE {col} @@ {json.dumps(w)} LIMIT 10;")[0]["result"]
                    ft_hits += len(ft)
                    for rank, row in enumerate(ft):
                        e = scores.setdefault(row["key"], [row, 0.0, 0.0])
                        e[1] += 1.0 / (60 + rank)
                except Exception as ex:
                    warnings.append(f"BM25 leg failed on {tbl}/{w}: {str(ex)[:100]}")
    contains_used = False
    if ft_hits == 0:
        contains_used = True
        for tbl in TABLES3:
            for w in WORDS2:
                try:
                    rows = rpc_single(f"SELECT key, name, summary FROM {tbl} "
                                      f"WHERE string::lowercase(search_txt) CONTAINS "
                                      f"{json.dumps(w.lower())} LIMIT 10;")[0]["result"]
                    for rank, row in enumerate(rows):
                        e = scores.setdefault(row["key"], [row, 0.0, 0.0])
                        e[1] += 1.0 / (60 + rank)
                except Exception as ex:
                    warnings.append(f"CONTAINS leg failed on {tbl}/{w}: {str(ex)[:100]}")
    vs = ",".join(f"{x:.6f}" for x in [0.1, 0.2])
    kn = rpc_single(f"SELECT key, name, summary, vector::distance::knn() AS vdist FROM pattern "
                    f"WHERE embedding <|15,200|> [{vs}];")[0]["result"]
    for rank, row in enumerate(kn):
        k = row["key"]
        entry = scores.setdefault(k, [row, 0.0, 1.0 / (60 + rank)])
        entry[2] = 1.0 / (60 + rank)
    ranked = sorted(scores.values(), key=lambda x: -(x[1] + x[2]))[:12]
    return ranked, contains_used, warnings


RESULT_RE = re.compile(r"^- (\S+)( \[contains\])?  ft=([\d.]+) vec=([\d.]+)  (.*)$")


def _parse_stdout(captured):
    """Parse ask.py cmd_search stdout into (marker, results, warnings)."""
    marker = None
    results = []
    warnings = []
    for line in captured.splitlines():
        if line.startswith("(BM25"):
            marker = line
        elif line.startswith("BM25 leg failed") or line.startswith("CONTAINS leg failed"):
            warnings.append(line)
        elif line.startswith("- "):
            m = RESULT_RE.match(line)
            assert m, f"unparsable result line: {line!r}"
            results.append((m.group(1), bool(m.group(2)), float(m.group(3)),
                            float(m.group(4)), m.group(5)))
    return marker, results, warnings


def _expected(ranked, contains_used):
    return [(r[0]["key"], contains_used, round(r[1], 4), round(r[2], 4),
             r[0].get("name")) for r in ranked]


# ------------------------------------------------------------------ tests

def test_reference_parity_and_post_collapse(patched, capsys):
    """Test 1: batched scores+order == verbatim legacy loop scores+order on
    the same stub; the 12 BM25 legs ride ONE POST (+1 vector leg POST)."""
    import ask

    patched()                   # reference loop's own stub (LG.URL -> stub A)
    ranked, cu, _ = _legacy_search()

    srv = patched()             # fresh stub B for the batched implementation
    ask.cmd_search("w1 w2")
    out = capsys.readouterr().out
    marker, results, warnings = _parse_stdout(out)
    assert results == _expected(ranked, False)
    assert marker is None and warnings == []
    assert srv.stats["requests"] == 2          # 12 legs + kNN = 2 POSTs
    assert srv.stats["multi_posts"] == 1       # the BM25 POST carries 12 stmts


def test_warning_parity_on_err_leg(patched, capsys):
    """Test 2: ERR on leg (tech/search_en/w2) -> the identical legacy warning
    line; scores accounting identical; POSTs collapsed."""
    import ask

    patched(err_leg=("tech", "search_en", "w2"))
    ranked, cu, ref_warnings = _legacy_search()

    srv = patched(err_leg=("tech", "search_en", "w2"))
    ask.cmd_search("w1 w2")
    out = capsys.readouterr().out
    marker, results, warnings = _parse_stdout(out)
    assert results == _expected(ranked, False)
    assert warnings == ref_warnings
    assert srv.stats["requests"] == 2
    assert srv.stats["multi_posts"] == 1


def test_fallback_parity(patched, capsys):
    """Test 3: 0 BM25 hits everywhere -> fallback marker + CONTAINS legs in
    one POST; [contains] flag on every result line exactly like legacy."""
    import ask
    empty_rows = {k: [] for k in ROWS}
    saved_rows = dict(ROWS)
    ROWS.clear()
    ROWS.update(empty_rows)
    try:
        patched()
        ranked, cu, ref_warnings = _legacy_search()

        srv = patched()
        ask.cmd_search("w1 w2")
        out = capsys.readouterr().out
    finally:
        ROWS.clear()
        ROWS.update(saved_rows)
    marker, results, warnings = _parse_stdout(out)
    assert marker == ("(BM25 дал 0 совпадений — fallback-нога CONTAINS; "
                      "RU-стемминг kb_ru нестабилен)")
    assert results == _expected(ranked, True)
    assert all(r[1] for r in results)          # [contains] tag on every line
    assert warnings == []
    assert srv.stats["requests"] == 3          # BM25 + CONTAINS + kNN
    assert srv.stats["multi_posts"] == 2


def test_ui_hybrid_parity_collapse_and_exception_mapping(ui):
    """Test 4: ui hybrid_search parity + collapse; exception mapping keeps
    backend_error_code semantics (HTTPError->502, surreal error->502,
    refused connection->503)."""
    ui_mod, install = ui
    patched_stub = install()    # reference loop's stub (LG.URL -> stub A)
    ranked, cu, _ = _legacy_search()

    srv = install()
    res = ui_mod.hybrid_search("w1 w2")
    got = [(r["id"], r["contains"], r["ft"], r["vec"], r["name"])
           for r in res["results"]]
    exp = [(r[0]["key"], False, round(r[1], 4), round(r[2], 4), r[0].get("name"))
           for r in ranked]
    assert got == exp
    assert res["contains_fallback"] is False
    assert srv.stats["requests"] == 2
    assert srv.stats["multi_posts"] == 1

    # HTTP 500 -> HTTPError -> 502
    srv5 = install(mode="http500")
    with pytest.raises(urllib.error.HTTPError) as ei:
        ui_mod.surreal("SELECT count() FROM pattern GROUP ALL;")
    assert ui_mod.backend_error_code(ei.value) == 502

    # statement ERR -> RuntimeError("surreal error: ...") -> 502
    srve = install(mode="err_all")
    with pytest.raises(RuntimeError) as er:
        ui_mod.surreal("SELECT count() FROM pattern GROUP ALL;")
    assert str(er.value).startswith("surreal error:")
    assert ui_mod.backend_error_code(er.value) == 502

    # refused connection -> OSError family -> 503
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    closed_port = s.getsockname()[1]
    s.close()
    ui_mod.SURREAL_URL = f"http://127.0.0.1:{closed_port}"
    with pytest.raises(OSError) as eo:
        ui_mod.surreal("SELECT count() FROM pattern GROUP ALL;")
    assert ui_mod.backend_error_code(eo.value) == 503
