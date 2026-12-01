"""Keep-alive SurrealDB HTTP transport shared by loader callers (plan §3.0).

One thread-local http.client.HTTPConnection per process, headers byte-
equivalent to the legacy urllib request in load_graph.rpc; rpc_single keeps
load_graph.rpc's exact success/error contract; rpc_batch packs statements
into at most one POST per chunk (Surreal /sql returns one result object per
statement, in order — plan probes F1/F2), preserving per-statement semantics
for the callers' bookkeeping (ask.py warnings, kb_mcp counters, ui flags).

Config (URL, NS, DB, auth) is read from the load_graph module globals AT
CALL TIME — monkeypatching load_graph.NS/DB (scratch namespaces) or URL
(test stubs) redirects this client too, and auth re-resolves per call like
the legacy code did.

Retry policy: on connection-level failure (OSError family / http.client
exceptions) close, reconnect once, retry the whole POST once, then raise the
original exception — replaces urllib's fresh-connection-per-call while
keeping "server restarted between calls" working; all pipeline statements
are idempotent, so the retry is safe.
"""
import http.client
import json
import os
import threading
from urllib.parse import urlsplit

_CHUNK = 60          # max statements per POST (plan §3.0)
_TIMEOUT = 120       # legacy rpc timeout

_local = threading.local()


class _HttpRuntime(RuntimeError):
    """HTTP-status failure carrying the legacy-formatted message."""

    text = ""


def _cfg():
    """load_graph globals at call time (lazy import: no circular at load)."""
    import load_graph as LG
    return LG.URL, LG.NS, LG.DB, LG._basic()


def _conn(host, port):
    c = getattr(_local, "conn", None)
    if c is not None:
        if getattr(_local, "host", None) == host and \
           getattr(_local, "port", None) == port:
            return c
        try:
            c.close()
        except OSError:
            pass
    c = http.client.HTTPConnection(host, port, timeout=_TIMEOUT)
    _local.conn, _local.host, _local.port = c, host, port
    return c


def _drop_conn():
    c = getattr(_local, "conn", None)
    if c is not None:
        try:
            c.close()
        except OSError:
            pass
    _local.conn = None


def _post_once(queries):
    """Single POST attempt; returns the parsed statement envelope list."""
    url, ns, db, basic = _cfg()
    u = urlsplit(url)
    conn = _conn(u.hostname, u.port or 80)
    body = "\n".join(queries)
    conn.request("POST", "/sql", body=body.encode("utf-8"),
                 headers={"Authorization": "Basic " + basic,
                          "Surreal-NS": ns, "Surreal-DB": db,
                          "Accept": "application/json",
                          "Content-Type": "text/plain"})
    resp = conn.getresponse()
    raw = resp.read()
    if resp.status >= 400:
        raise _HttpRuntime(
            f"HTTP {resp.status}: {raw.decode(errors='replace')[:300]} "
            f":: {queries[0][:200]}")
    return json.loads(raw)


def _post_with_retry(queries):
    """POST with one reconnect+retry on connection-level failure."""
    last = None
    for _attempt in (1, 2):
        try:
            return _post_once(queries)
        except (ConnectionError, TimeoutError, OSError,
                http.client.HTTPException) as ex:
            last = ex
            _drop_conn()
    raise last


def rpc_single(query: str):
    """Legacy load_graph.rpc contract: envelope list for one statement,
    RuntimeError on HTTP error or the first ERR statement (same formats)."""
    out = _post_with_retry([query])
    for stmt in out:
        if stmt.get("status") == "ERR":
            raise RuntimeError(
                f"query error: {str(stmt['result'])[:200]} :: {query[:160]}")
    return out


def rpc_batch(queries, tolerate: bool = False, chunk: int = _CHUNK):
    """Many statements, one POST per <=chunk statements, order preserved.

    Returns a flat list aligned with `queries`:
      ("OK",  result)                 statement OK -> its `result` payload
      ("ERR", legacy_message_str)     statement ERR (or chunk-level HTTP
                                      error) -> exact legacy RuntimeError text
      ("CONNFAIL", original_exception) connection-level failure of the whole
                                      POST (after retry) -> one entry per
                                      statement of that chunk
    tolerate=False: raise on the first ERR / HTTP error (legacy RuntimeError)
    or on the connection failure (original OSError family) — abort semantics
    match the legacy per-call rpc.
    """
    if not queries:
        return []
    results = []
    for i in range(0, len(queries), chunk):
        cq = list(queries[i:i + chunk])
        try:
            out = _post_with_retry(cq)
        except _HttpRuntime as ex:
            if not tolerate:
                raise
            results.extend([("ERR", ex.text)] * len(cq))
            continue
        except (ConnectionError, TimeoutError, OSError,
                http.client.HTTPException) as ex:
            if not tolerate:
                raise
            results.extend([("CONNFAIL", ex)] * len(cq))
            continue
        for q, stmt in zip(cq, out):
            if stmt.get("status") == "ERR":
                payload = (f"query error: {str(stmt['result'])[:200]} "
                           f":: {q[:160]}")
                if not tolerate:
                    raise RuntimeError(payload)
                results.append(("ERR", payload))
            else:
                results.append(("OK", stmt["result"]))
    return results
