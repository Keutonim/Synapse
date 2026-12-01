"""Synapse UI server — stdlib-only Python (no third-party deps).

Run:  uv run --no-project python ui/server.py        (from repo root)
      port 8321, bind 127.0.0.1.

API:
  GET /                      static SPA from ui/static/
  GET /api/search?q=...      hybrid BM25 (RU+EN) + kNN (Ollama) + CONTAINS fallback
                             (logic ported from loader/ask.py cmd_search)
  GET /api/node?id=...       full node record from SurrealDB
  GET /api/neighbors?id=..&depth=1|2   graph neighborhood via Neo4j HTTP (read-only MATCH)
  GET /api/graph             whole graph (nodes+edges) via Neo4j HTTP (read-only)
  GET /api/stats             counts from both stores

Passwords are read from runtime/*.pass at startup and never sent to clients
or written to logs. Neo4j access is strictly read-only (MATCH-only whitelist).
"""
import base64
import http.client
import io
import json
import math
import os
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC = Path(__file__).resolve().parent / "static"
HOST, PORT = "127.0.0.1", int(os.environ.get("UI_PORT", "8321"))

SURREAL_URL = os.environ.get("SURREAL_URL", "http://127.0.0.1:8123")
NEO4J_URL = os.environ.get("NEO4J_HTTP", "http://127.0.0.1:7474")
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
EMBED_MODEL = os.environ.get("EMBED_MODEL", "embeddinggemma:300m")
NS, DB = "kb", "kg"

LABELS = ["Project", "Server", "Component", "Tech", "Pattern",
          "Dossier", "Finding", "Asset", "Runbook"]
TABLES = [l.lower() for l in LABELS]

# ---------------------------------------------------------------- secrets
def _read_pass(name):
    f = ROOT / "runtime" / name
    if not f.exists():
        sys.exit(f"missing {f} — start services first (tools/start-all.ps1 on Windows, tools/start-all.sh on Linux)")
    return f.read_text(encoding="utf-8").strip()

SURREAL_AUTH = None   # set in main(); basic-auth header value
NEO4J_AUTH = None


# ---------------------------------------------------------------- surreal
# A3: one keep-alive connection per request thread (ThreadingHTTPServer =>
# thread-local, not a shared socket); error mapping matches the legacy
# urllib transport: HTTP >=400 -> HTTPError, statement ERR ->
# RuntimeError("surreal error: ..."), connect/timeout -> OSError family
# (backend_error_code keeps 502/503 semantics).
_ui_local = threading.local()


def _surreal_conn():
    u = urllib.parse.urlsplit(SURREAL_URL)
    c = getattr(_ui_local, "conn", None)
    if c is not None and getattr(_ui_local, "host", None) == u.hostname and \
            getattr(_ui_local, "port", None) == (u.port or 80):
        return c
    if c is not None:
        try:
            c.close()
        except OSError:
            pass
    c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=60)
    _ui_local.conn, _ui_local.host, _ui_local.port = c, u.hostname, u.port or 80
    return c


def _surreal_post(body):
    """One POST over the thread-local connection; one reconnect+retry on
    connection-level failure (all Surreal writes here are reads — retry safe)."""
    conn = _surreal_conn()
    last = None
    for _attempt in (1, 2):
        try:
            conn.request("POST", "/sql", body=body.encode("utf-8"),
                         headers={"Authorization": SURREAL_AUTH,
                                  "Surreal-NS": NS, "Surreal-DB": DB,
                                  "Accept": "application/json",
                                  "Content-Type": "text/plain"})
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status >= 400:
                raise urllib.error.HTTPError(f"{SURREAL_URL}/sql", resp.status,
                                             resp.reason, resp.headers,
                                             io.BytesIO(raw))
            return json.loads(raw)
        except urllib.error.HTTPError:
            raise
        except (ConnectionError, TimeoutError, OSError,
                http.client.HTTPException) as ex:
            last = ex
            try:
                conn.close()
            except OSError:
                pass
            _ui_local.conn = None
            conn = _surreal_conn()
    raise last


def surreal(query, timeout=60):
    out = _surreal_post(query)
    for stmt in out:
        if stmt.get("status") == "ERR":
            raise RuntimeError(f"surreal error: {str(stmt.get('result'))[:200]}")
    return out


def surreal_batch(queries):
    """A3: many statements in one POST; returns the raw envelope list
    (one result object per statement, in order). Callers preserve per-leg
    semantics by walking the statements in order."""
    return _surreal_post("\n".join(queries))


def rid(node_id):
    kind, _, key = node_id.partition(":")
    return f"{kind}:`{key.replace(chr(96), '_')}`" if kind in (
        "project", "server", "component", "tech", "pattern", "dossier",
        "finding", "asset", "runbook") else None


_PREFIX_TABLE = {"proj": "project", "srv": "server", "comp": "component",
                 "tech": "tech", "pat": "pattern", "dos": "dossier",
                 "find": "finding", "asset": "asset", "rb": "runbook", "domain": "asset"}


def canon_rid(node_id):
    kind, _, key = node_id.partition(":")
    table = _PREFIX_TABLE.get(kind)
    if table is None:
        return None
    return f"{table}:`{key.replace(chr(96), '_')}`"


# ---------------------------------------------------------------- neo4j (read-only)
_READONLY = re.compile(r"^\s*(match|with|return|unwind|optional|where|call\s+db\.index|limit|order|union)\b", re.I)
_FORBIDDEN = re.compile(r"\b(create|merge|delete|detach|set|remove|drop|load\s+csv|call\s*\{)", re.I)


def neo4j(cypher, params=None):
    low = cypher.strip()
    if _FORBIDDEN.search(low) or not _READONLY.match(low):
        raise RuntimeError("only read-only MATCH queries are allowed")
    body = json.dumps({"statements": [{"statement": cypher,
                                       "parameters": params or {}}]}).encode()
    req = urllib.request.Request(
        f"{NEO4J_URL}/db/neo4j/tx/commit", data=body,
        headers={"Authorization": NEO4J_AUTH, "Content-Type": "application/json",
                 "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        out = json.loads(r.read())
    if out.get("errors"):
        raise RuntimeError(f"neo4j error: {out['errors'][0].get('message', '')[:200]}")
    res = out["results"][0]
    return [dict(zip(res["columns"], row)) for row in
            (d["row"] for d in res["data"])]


# ---------------------------------------------------------------- ollama
GEMMA_QUERY_PREFIX = "task: search result | query: "
GEMMA_DOC_PREFIX = "title: none | text: "
NOMIC_QUERY_PREFIX = "search_query: "
NOMIC_DOC_PREFIX = "search_document: "


def prefixes(model):
    """Model-aware prompt prefixes: (query_prefix, doc_prefix). Byte-identical copy
    of loader/embed.prefixes (the UI is a standalone stdlib-only process and cannot
    import the loader package); loader/tests/test_embed_swap.py pins their equality."""
    if model.startswith("embeddinggemma"):
        return GEMMA_QUERY_PREFIX, GEMMA_DOC_PREFIX
    if model.startswith("nomic-embed-text"):
        return NOMIC_QUERY_PREFIX, NOMIC_DOC_PREFIX
    return "", ""


def embed(text):
    body = json.dumps({"model": EMBED_MODEL, "prompt": text}).encode()
    req = urllib.request.Request(f"{OLLAMA_URL}/api/embeddings", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        vec = json.loads(r.read())["embedding"]
    if not vec or len(vec) != 768:
        raise RuntimeError(f"unexpected embedding dim {len(vec) if vec else 0}")
    if not all(math.isfinite(x) for x in vec):
        raise RuntimeError("embedding vector has non-finite values (NaN/inf)")
    return vec


# ---------------------------------------------------------------- search
STOPWORDS = set("""и в не что он на я с со как а то все она так его но да ты к у же вы за бы по только ее мне было вот от меня еще нет о из ему теперь когда даже ну вдруг ли если уже или ни быть был него до вас нибудь опять нас про всего их тоже себя где
the a an and or but if then else of to in on at by for with without from is are was were be been being this that these those it its as not no yes all any can will just he she they we you i me my""".split())


def clean_query(text):
    toks = re.findall(r"[A-Za-zА-Яа-яЁё0-9_\-]{3,}", text.lower())
    kept = [t for t in toks if t not in STOPWORDS]
    return " ".join(kept) if kept else text.lower()


def hybrid_search(text):
    """Port of loader/ask.py cmd_search: BM25 (RU+EN) + kNN, RRF; CONTAINS fallback.
    A3: the BM25/CONTAINS legs keep their exact statement texts and ride one
    POST each; per-statement walk order == legacy loop order (silent per-leg
    skip and the e[3] contains flag preserved)."""
    words = list(dict.fromkeys(clean_query(text).split()))[:6]
    scores = {}
    ft_hits = 0
    legs = []
    for tbl in TABLES:
        for col in ("search_txt", "search_en"):
            for w in words:
                legs.append((tbl, w, f"SELECT key, name, summary, labels, confidence "
                                     f"FROM {tbl} WHERE {col} @@ {json.dumps(w)} LIMIT 10;"))
    try:
        out = surreal_batch([q for _tbl, _w, q in legs])
    except Exception:
        out = []
    for (_tbl, _w, _q), stmt in zip(legs, out):
        try:
            if stmt.get("status") != "OK":
                continue
            rows = stmt["result"]
            ft_hits += len(rows)
            for rank, row in enumerate(rows):
                e = scores.setdefault(row["key"], [row, 0.0, 0.0, False])
                e[1] += 1.0 / (60 + rank)
        except Exception:
            pass
    contains_used = False
    if ft_hits == 0:
        contains_used = True
        legs = []
        for tbl in TABLES:
            for w in words:
                legs.append((tbl, w, f"SELECT key, name, summary, labels, confidence "
                                     f"FROM {tbl} WHERE string::lowercase(search_txt) "
                                     f"CONTAINS {json.dumps(w.lower())} LIMIT 10;"))
        try:
            out = surreal_batch([q for _tbl, _w, q in legs])
        except Exception:
            out = []
        for (_tbl, _w, _q), stmt in zip(legs, out):
            try:
                if stmt.get("status") != "OK":
                    continue
                rows = stmt["result"]
                for rank, row in enumerate(rows):
                    e = scores.setdefault(row["key"], [row, 0.0, 0.0, True])
                    e[1] += 1.0 / (60 + rank)
                    e[3] = True
            except Exception:
                pass
    try:
        q_prefix, _ = prefixes(EMBED_MODEL)
        vec = embed(q_prefix + text)
        vs = ",".join(f"{x:.6f}" for x in vec)
        rows = surreal("SELECT key, name, summary, labels, confidence, vector::distance::knn() AS vdist "
                       f"FROM pattern WHERE embedding <|15,200|> [{vs}];")[0]["result"]
        for rank, row in enumerate(rows):
            e = scores.setdefault(row["key"], [row, 0.0, 0.0, False])
            e[2] = 1.0 / (60 + rank)
    except Exception as ex:
        # degrade to BM25-only, but make the vector-leg failure visible (was: silent pass)
        sys.stderr.write(f"ui vector leg failed (model={EMBED_MODEL}): {str(ex)[:160]}\n")
    ranked = sorted(scores.values(), key=lambda x: -(x[1] + x[2]))[:15]
    return {"contains_fallback": contains_used,
            "results": [{"id": r["key"], "name": r.get("name"), "summary": r.get("summary"),
                         "type": (r.get("labels") or ["?"])[0], "confidence": r.get("confidence"),
                         "ft": round(sft, 4), "vec": round(svn, 4), "contains": via_c}
                        for r, sft, svn, via_c in ranked]}


# ---------------------------------------------------------------- graph queries
def neighbors(node_id, depth=1):
    depth = 1 if str(depth) != "2" else 2
    node_rows = neo4j("MATCH (n {id: $id}) RETURN n.id AS id, labels(n) AS labels, "
                      "n.name AS name, n.summary AS summary, n.confidence AS confidence "
                      "LIMIT 1", {"id": node_id})
    if not node_rows:
        return {"nodes": [], "edges": []}
    nodes = {}
    edges = {}

    def add_node(row):
        if row.get("id"):
            nodes[row["id"]] = {"id": row["id"],
                                "type": next((l for l in (row.get("labels") or []) if l != "KB" and not l.startswith("KB:")), "?"),
                                "name": row.get("name"), "summary": row.get("summary"),
                                "confidence": row.get("confidence")}

    add_node(node_rows[0])
    frontier = [node_id]
    for _ in range(depth):
        rows = neo4j(
            "UNWIND $ids AS fid "
            "MATCH (a {id: fid})-[r]-(b) "
            "RETURN a.id AS aid, startNode(r).id AS src, type(r) AS rel, endNode(r).id AS dst, "
            "b.id AS bid, labels(b) AS blabels, b.name AS bname, b.summary AS bsummary, "
            "b.confidence AS bconf",
            {"ids": frontier})
        nxt = []
        for row in rows:
            edges[(row["src"], row["rel"], row["dst"])] = {"src": row["src"], "type": row["rel"], "dst": row["dst"]}
            add_node({"id": row["bid"], "labels": row["blabels"], "name": row["bname"],
                      "summary": row["bsummary"], "confidence": row["bconf"]})
            if row["bid"] not in frontier:
                nxt.append(row["bid"])
        frontier = nxt
        if not frontier:
            break
    return {"nodes": list(nodes.values()), "edges": list(edges.values())}


def full_graph():
    n = neo4j("MATCH (x) RETURN x.id AS id, labels(x) AS labels, x.name AS name, "
              "x.summary AS summary, x.confidence AS confidence")
    e = neo4j("MATCH (a)-[r]->(b) RETURN startNode(r).id AS src, type(r) AS rel, endNode(r).id AS dst")
    nodes = [{"id": r["id"],
              "type": next((l for l in (r.get("labels") or []) if l != "KB" and not l.startswith("KB:")), "?"),
              "name": r.get("name"), "summary": r.get("summary"), "confidence": r.get("confidence")}
             for r in n if r.get("id")]
    return {"nodes": nodes, "edges": [{"src": r["src"], "type": r["rel"], "dst": r["dst"]} for r in e]}


def stats():
    out = {"surreal": {}, "neo4j": {}, "ollama": None}
    for t in TABLES:
        try:
            r = surreal(f"SELECT count() FROM {t} GROUP ALL;")[0]["result"]
            out["surreal"][t] = r[0]["count"] if r else 0
        except Exception:
            out["surreal"][t] = None
    try:
        r = neo4j("MATCH (n) WITH count(n) AS c MATCH ()-[e]->() RETURN c AS nodes, count(e) AS edges")
        out["neo4j"] = {"nodes": r[0]["nodes"], "edges": r[0]["edges"]}
    except Exception as ex:
        out["neo4j"] = {"error": str(ex)[:120]}
    try:
        with urllib.request.urlopen(f"{OLLAMA_URL}/api/tags", timeout=5) as resp:
            tags = json.loads(resp.read())
        out["ollama"] = model_available(
            [m.get("name", "") for m in tags.get("models", [])], EMBED_MODEL)
    except Exception:
        out["ollama"] = False
    return out


def model_available(model_names, model):
    """Health check: Ollama /api/tags lists full tags like 'embeddinggemma-2:270m';
    prefix matching also accepts a family-only EMBED_MODEL (e.g. 'embeddinggemma-2')."""
    return any(n.startswith(model) for n in model_names)


def node_full(node_id):
    rec = canon_rid(node_id)
    if rec is None:
        raise RuntimeError(f"unknown id namespace: {node_id}")
    rows = surreal(f"SELECT * OMIT embedding FROM {rec};")[0]["result"]
    if not rows:
        return None
    n = rows[0]
    try:
        g = neighbors(node_id, 1)
    except Exception:
        g = {"nodes": [], "edges": []}
    return {"node": n, "neighbors": g}


# ---------------------------------------------------------------- errors
def backend_error_code(ex):
    """Map backend failures to proper gateway codes (502 = backend answered with an
    error, 503 = backend unreachable/timeout) instead of a bare 500."""
    if isinstance(ex, urllib.error.HTTPError):
        return 502
    if isinstance(ex, RuntimeError) and ("surreal error" in str(ex) or "neo4j error" in str(ex)):
        return 502
    if isinstance(ex, (urllib.error.URLError, ConnectionError, TimeoutError, OSError)):
        return 503
    return 500


# ---------------------------------------------------------------- http handler
MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8", ".json": "application/json",
        ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon"}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(STATIC), **kw)

    def log_message(self, fmt, *args):
        sys.stderr.write("ui %s\n" % (fmt % args))

    def end_headers(self):
        # UI обновляется точечно: без no-store браузеры держат старый app.js/style.css по эвристической свежести
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path, qs = parsed.path, urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/api/search":
                q = (qs.get("q") or [""])[0].strip()
                if not q:
                    return self._json({"error": "q required"}, 400)
                return self._json(hybrid_search(q))
            if path == "/api/node":
                nid = (qs.get("id") or [""])[0].strip()
                if not nid:
                    return self._json({"error": "id required"}, 400)
                try:
                    data = node_full(nid)
                except RuntimeError as ex:
                    if "unknown id" in str(ex):
                        return self._json({"error": str(ex)[:300]}, 400)
                    return self._json({"error": str(ex)[:300]}, backend_error_code(ex))
                except Exception as ex:
                    return self._json({"error": str(ex)[:300]}, backend_error_code(ex))
                return self._json(data if data else {"error": "not found"}, 200 if data else 404)
            if path == "/api/neighbors":
                nid = (qs.get("id") or [""])[0].strip()
                depth = (qs.get("depth") or ["1"])[0]
                if not nid:
                    return self._json({"error": "id required"}, 400)
                return self._json(neighbors(nid, depth))
            if path == "/api/graph":
                return self._json(full_graph())
            if path == "/api/stats":
                return self._json(stats())
        except Exception as ex:
            return self._json({"error": str(ex)[:300]}, 500)
        return super().do_GET()

    def translate_path(self, path):
        p = super().translate_path(path)
        # never serve anything outside ui/static (defense in depth)
        if not Path(p).resolve().is_relative_to(STATIC.resolve()):
            return str(STATIC / "index.html")
        return p


def main():
    global SURREAL_AUTH, NEO4J_AUTH
    spw = os.environ.get("SURREAL_PASS") or _read_pass("surreal.pass")
    npw = os.environ.get("NEO4J_PASS") or _read_pass("neo4j.pass")
    SURREAL_AUTH = "Basic " + base64.b64encode(f"root:{spw}".encode()).decode()
    NEO4J_AUTH = "Basic " + base64.b64encode(f"neo4j:{npw}".encode()).decode()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Synapse UI on http://{HOST}:{PORT} (surreal/neo4j/ollama backends)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
