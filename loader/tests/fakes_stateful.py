"""Stateful in-memory fakes for the SurrealDB and Neo4j legs (plan WP4, D-5, D-7).

FakeSurreal interprets the small statement set that load_graph.py, snapshot.py
and reconcile.py issue; FakeDriver/FakeSession/FakeTx do the same for the Neo4j
statements of load_neo4j.py, snapshot.py and reconcile.py. Nothing here opens a
socket - these fakes exist so the autonomous tests never touch a real store.

The canon builders below carry the D5/N-1 fixture content (v1 -> v2) so the
WP4/WP5 tests share one definition; WP7 commits the same content as files
under loader/tests/fixtures/.
"""
import hashlib
import json
import re

import embed
import load_graph as LG

VECTOR_DIM = 768

NODE_KEYMAP = {"id": "id", "conf": "confidence", "name": "name", "summary": "summary",
               "stxt": "search_txt", "ev": "evidence", "kind": "kind",
               "src_file": "src_file", "src_line": "src_line",
               "content_hash": "content_hash", "src_line_id": "src_line_id"}
PROV_KEYS = ("src_file", "src_line", "content_hash", "src_line_id")


class StmtError(RuntimeError):
    """A statement the fake cannot interpret (stands in for a store ERR)."""


def _unesc(s):
    out, i = [], 0
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s):
            out.append({"n": "\n", "\\": "\\", "'": "'"}.get(s[i + 1], s[i + 1]))
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _deep_merge(old, new):
    out = dict(old)
    for k, v in new.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _split_top(body):
    parts, depth, cur, in_str = [], 0, [], False
    for ch in body:
        if ch == "'":
            in_str = not in_str
        if not in_str:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
            elif ch == "," and depth == 0:
                parts.append("".join(cur).strip())
                cur = []
                continue
        cur.append(ch)
    if cur:
        parts.append("".join(cur).strip())
    return [p for p in parts if p]


def _parse_value(raw):
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == "'" and raw[-1] == "'":
        return _unesc(raw[1:-1])
    try:
        return json.loads(raw)
    except Exception:
        return raw


class FakeSurreal:
    """In-memory SurrealDB: tables[table][record_key] = row.

    merge_mode="replace" - UPSERT ... MERGE replaces every top-level key it
    carries (props included) and keeps keys the statement does not mention
    (the stored embedding). merge_mode="deep" merges nested objects key by
    key, so a prop removed from canon lingers (D-7).
    """

    def __init__(self, merge_mode="replace"):
        if merge_mode not in ("replace", "deep"):
            raise ValueError(f"bad merge_mode {merge_mode}")
        self.merge_mode = merge_mode
        self.tables = {}
        self.indexes = {}
        self.fields = {}
        self.statements = []

    # ---------------------------------------------------------- transport
    def rpc(self, query):
        self.statements.append(query)
        status, payload = self._exec(query)
        if status == "ERR":
            raise RuntimeError(payload)
        return [{"status": "OK", "result": payload}]

    def rpc_batch(self, queries, tolerate=False, chunk=60):
        out = []
        for q in queries:
            self.statements.append(q)
            try:
                status, payload = self._exec(q)
            except StmtError as ex:
                status, payload = "ERR", str(ex)
            if status == "ERR":
                if not tolerate:
                    raise RuntimeError(payload)
                out.append(("ERR", payload))
            else:
                out.append(("OK", payload))
        return out

    # ---------------------------------------------------------- dispatch
    def _exec(self, query):
        q = query.strip()
        if q.endswith(";"):
            q = q[:-1].strip()
        head = q.split(None, 1)[0].upper() if q else ""
        if head in ("DEFINE", "REMOVE"):
            return "OK", self._define(q)
        if q.startswith("INFO FOR DB"):
            return "OK", {"tables": {t: {} for t in sorted(self.tables)}}
        if q.startswith("INFO FOR TABLE"):
            t = q.split()[3]
            if t not in self.tables:
                raise StmtError(f"query error: no table {t}")
            # fields are reported too: reconcile proves table ownership from the
            # declared schema (S-1, Surreal half)
            return "OK", {"indexes": {i: {} for i in self.indexes.get(t, [])},
                          "fields": {f: {} for f in self.fields.get(t, {})}}
        if q.startswith("UPSERT"):
            return "OK", self._upsert(q)
        if q.startswith("RELATE"):
            return "OK", self._relate(q)
        if q.startswith("UPDATE"):
            return "OK", self._update(q)
        if q.startswith("SELECT"):
            return "OK", self._select(q)
        if q.startswith("DELETE"):
            return "OK", self._delete(q)
        raise StmtError(f"query error: unsupported statement :: {q[:160]}")

    def _define(self, q):
        # the loader's DDL aligns keywords with runs of spaces, so every gap is
        # matched as \s+ - a single-space pattern silently recorded nothing and
        # left INFO FOR TABLE without fields or indexes
        for m in re.finditer(r"DEFINE TABLE(?:\s+OVERWRITE)?\s+(\w+)", q):
            self.tables.setdefault(m.group(1), {})
        for m in re.finditer(r"DEFINE FIELD(?:\s+OVERWRITE)?\s+(\S+)\s+ON\s+(\w+)\s+TYPE\s+([^;]+)", q):
            self.fields.setdefault(m.group(2), {})[m.group(1)] = m.group(3).strip()
        for m in re.finditer(r"DEFINE INDEX(?:\s+OVERWRITE)?\s+(\w+)\s+ON\s+(\w+)", q):
            idx = self.indexes.setdefault(m.group(2), [])
            if m.group(1) not in idx:
                idx.append(m.group(1))
        for m in re.finditer(r"REMOVE TABLE IF EXISTS (\w+)", q):
            self.tables.pop(m.group(1), None)
            self.indexes.pop(m.group(1), None)
        for m in re.finditer(r"REMOVE INDEX IF EXISTS (\w+) ON (\w+)", q):
            idx = self.indexes.get(m.group(2), [])
            if m.group(1) in idx:
                idx.remove(m.group(1))
        return []

    def _upsert(self, q):
        m = re.match(r"^UPSERT\s+(\w+):`([^`]*)`\s+MERGE\s+(.*)$", q, re.S)
        if not m:
            raise StmtError(f"query error: bad UPSERT :: {q[:160]}")
        table, rec, raw = m.group(1), m.group(2), m.group(3)
        content = json.loads(raw)
        rows = self.tables.setdefault(table, {})
        old = rows.get(rec)
        if old is None:
            rows[rec] = dict(content)
        elif self.merge_mode == "replace":
            new = dict(old)
            new.update(content)
            rows[rec] = new
        else:
            rows[rec] = _deep_merge(old, content)
        return []

    def _relate(self, q):
        pat = (r"^RELATE OR UPDATE\s+(\w+):`([^`]*)`->(\w+):`([^`]*)`"
               r"->(\w+):`([^`]*)`\s+CONTENT\s+(.*)$")
        m = re.match(pat, q, re.S)
        if not m:
            raise StmtError(f"query error: bad RELATE :: {q[:160]}")
        rel_table, edge_key = m.group(3), m.group(4)
        content = json.loads(m.group(7))
        self.tables.setdefault(rel_table, {})[edge_key] = dict(content)
        return []

    def _update(self, q):
        m = re.match(r"^UPDATE\s+(\w+):`([^`]*)`\s+SET\s+(.*)$", q, re.S)
        if not m:
            raise StmtError(f"query error: bad UPDATE :: {q[:160]}")
        table, rec, body = m.group(1), m.group(2), m.group(3)
        rows = self.tables.get(table)
        if rows is None or rec not in rows:
            raise StmtError(f"query error: no record {table}:{rec}")
        for part in _split_top(body):
            name, _, raw = part.partition("=")
            rows[rec][name.strip()] = _parse_value(raw)
        return []

    def _select(self, q):
        m = re.match(r"^SELECT\s+(.*?)\s+FROM\s+(\w+)(?:\s+WHERE\s+(.*))?$", q, re.S)
        if not m:
            raise StmtError(f"query error: bad SELECT :: {q[:160]}")
        fields, table, where = m.group(1).strip(), m.group(2), m.group(3)
        if table not in self.tables:
            raise StmtError(f"query error: no table {table}")
        rows = [dict(r) for r in self.tables[table].values()]
        if where:
            w = where.strip()
            if w == "embedding IS NOT NULL":
                rows = [r for r in rows if r.get("embedding") is not None]
            elif w == "search_txt != ''":
                rows = [r for r in rows if r.get("search_txt", "") != ""]
            else:
                raise StmtError(f"query error: unsupported WHERE {w[:80]}")
        if fields == "*":
            return rows
        if "count()" in fields:
            return [{"count": len(rows)}]
        cols = [c.strip() for c in fields.split(",") if c.strip()]
        return [{c: r[c] for c in cols if c in r} for r in rows]

    def _delete(self, q):
        m = re.match(r"^DELETE FROM\s+(\w+)\s+WHERE\s+key\s+IN\s+\[(.*)\]$", q, re.S)
        if not m:
            raise StmtError(f"query error: bad DELETE :: {q[:160]}")
        table, body = m.group(1), m.group(2)
        if table not in self.tables:
            raise StmtError(f"query error: no table {table}")
        keys = [_unesc(k) for k in re.findall(r"'((?:[^'\\]|\\.)*)'", body)]
        rows = self.tables[table]
        for rec in [rec for rec, r in rows.items() if r.get("key") in keys]:
            del rows[rec]
        return []


# ------------------------------------------------------------------ Neo4j

def _ret_value(expr, ctx):
    if expr.startswith("properties("):
        return ctx["props"]
    if expr.startswith("labels("):
        return ctx["labels"]
    if expr == "type(r)":
        return ctx["type"]
    m = re.match(r"^(\w+)\.(\w+)$", expr)
    if m:
        var, prop = m.groups()
        return (ctx["vars"].get(var) or {}).get(prop)
    raise StmtError(f"unsupported RETURN expression {expr}")


class FakeTx:
    def __init__(self, driver):
        self.driver = driver

    def run(self, query, **kw):
        return self.driver._run(query, kw)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if exc[0] is None:
            self.driver.commits += 1
        return False


class FakeSession:
    def __init__(self, driver):
        self.driver = driver

    def run(self, query, **kw):
        return self.driver._run(query, kw)

    def begin_transaction(self):
        return FakeTx(self.driver)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeDriver:
    """In-memory Neo4j: nodes[id] = props, edges[(src, TYPE, dst)] = props.

    foreign_nodes / foreign_edges hold instances that are NOT keyed by the id
    dict - they exist so a test can represent a node or relationship whose id
    property (or id triple) COLLIDES with a loader-owned one. The delete
    branches evaluate the statement's label predicate generically over both
    collections, so an unscoped `MATCH (n {id: ...}) DETACH DELETE n` deletes
    the colliding foreign instance while the label-scoped form does not.
    """

    def __init__(self):
        self.nodes = {}
        self.node_labels = {}
        self.edges = {}
        self.foreign_nodes = {}
        self.foreign_edges = {}
        self.statements = []
        self.commits = 0

    def verify_connectivity(self):
        return None

    def session(self, database=None):
        return FakeSession(self)

    def close(self):
        return None

    def _project(self, q, ctx):
        m = re.search(r"RETURN\s+(.*)$", q)
        rec = {}
        for item in _split_top(m.group(1)):
            expr, _, alias = item.partition(" AS ")
            rec[(alias or expr).strip()] = _ret_value(expr.strip(), ctx)
        return rec

    def _run(self, query, kw):
        self.statements.append(query)
        q = " ".join(query.split())
        rows = kw.get("rows") or []
        labels = kw.get("labels") or []
        # a delete statement that carries the label predicate is scoped to the
        # loader's own labels; one without it matches every node with that id
        scoped = "labels(" in q
        wanted = labels if scoped else None
        if "UNWIND $rows AS row CREATE" in q:
            clause = re.search(r"CREATE \(n:(.*?)\) SET", q).group(1)
            created_labels = re.findall(r"`([^`]*)`", clause)
            for row in rows:
                props = dict(row.get("props") or {})
                for src_key, dst_key in NODE_KEYMAP.items():
                    if src_key in row:
                        props[dst_key] = row[src_key]
                self.nodes[row["id"]] = props
                self.node_labels[row["id"]] = created_labels
            return []
        if "MERGE (a)-[r:" in q and "UNWIND" in q:
            etype = re.search(r"MERGE \(a\)-\[r:`([^`]*)`\]->\(b\)", q).group(1)
            for row in rows:
                props = dict(row.get("props") or {})
                if "ev" in row:
                    props["evidence"] = row["ev"]
                for k in PROV_KEYS:
                    if k in row:
                        props[k] = row[k]
                self.edges[(row["src"], etype, row["dst"])] = props
            return []
        if "DELETE r" in q and "UNWIND" in q:
            for row in rows:
                self._drop_edge(row["src"], row["type"], row["dst"], wanted)
            return []
        if "DETACH DELETE n" in q and "UNWIND" in q:
            for row in rows:
                self._drop_node_by_id(row["id"], wanted)
            return []
        if q.startswith("MATCH (n:`") and "DETACH DELETE n" in q:
            label = re.search(r"MATCH \(n:`([^`]*)`\)", q).group(1)
            for nid in [i for i, ls in self.node_labels.items() if label in ls]:
                self._drop_node(nid)
            return []
        if (q.startswith("CREATE CONSTRAINT") or q.startswith("CREATE FULLTEXT INDEX")
                or q.startswith("CALL db.awaitIndex")):
            return []
        if q.startswith("MATCH (n) WHERE"):
            out = []
            for props, labels_of in self._all_nodes():
                if not any(l in labels for l in labels_of):
                    continue
                ctx = {"props": dict(props), "labels": list(labels_of),
                       "type": None, "vars": {"n": props}}
                out.append(self._project(q, ctx))
            return out
        if q.startswith("MATCH (a)-[r]->(b) WHERE"):
            out = []
            for (src, etype, dst), props in self.edges.items():
                if not (any(l in labels for l in self.node_labels.get(src, []))
                        and any(l in labels for l in self.node_labels.get(dst, []))):
                    continue
                ctx = {"props": dict(props), "labels": None, "type": etype,
                       "vars": {"a": self.nodes.get(src, {}), "b": self.nodes.get(dst, {}),
                                "r": props}}
                out.append(self._project(q, ctx))
            for rec in self.foreign_edges.values():
                if not (any(l in labels for l in rec["src_labels"])
                        and any(l in labels for l in rec["dst_labels"])):
                    continue
                ctx = {"props": dict(rec["props"]), "labels": None, "type": rec["type"],
                       "vars": {"a": {"id": rec["src"]}, "b": {"id": rec["dst"]},
                                "r": rec["props"]}}
                out.append(self._project(q, ctx))
            return out
        raise StmtError(f"unsupported neo4j statement :: {q[:160]}")

    def _all_nodes(self):
        for nid, props in self.nodes.items():
            yield props, self.node_labels.get(nid, [])
        for rec in self.foreign_nodes.values():
            yield rec["props"], rec["labels"]

    @staticmethod
    def _owned(labels_of, wanted):
        """True when the instance is in scope: no predicate -> everything;
        a predicate -> at least one of its labels is wanted."""
        return wanted is None or any(l in wanted for l in labels_of)

    def _drop_node(self, nid):
        self.nodes.pop(nid, None)
        self.node_labels.pop(nid, None)
        for key in [k for k in self.edges if nid in (k[0], k[2])]:
            del self.edges[key]

    def _drop_node_by_id(self, nid, wanted=None):
        """DETACH DELETE every node whose id property matches, restricted to the
        wanted labels when the statement carried the label predicate."""
        if nid in self.nodes and self._owned(self.node_labels.get(nid, []), wanted):
            self._drop_node(nid)
        for key in [k for k, rec in self.foreign_nodes.items()
                    if rec["props"].get("id") == nid and self._owned(rec["labels"], wanted)]:
            del self.foreign_nodes[key]
            for ekey in [k for k, rec in self.foreign_edges.items()
                         if nid in (rec["src"], rec["dst"])]:
                del self.foreign_edges[ekey]

    def _drop_edge(self, src, etype, dst, wanted=None):
        triple = (src, etype, dst)
        if triple in self.edges and (
                wanted is None
                or (self._owned(self.node_labels.get(src, []), wanted)
                    and self._owned(self.node_labels.get(dst, []), wanted))):
            del self.edges[triple]
        for key in [k for k, rec in self.foreign_edges.items()
                    if (rec["src"], rec["type"], rec["dst"]) == triple
                    and (wanted is None
                         or (self._owned(rec["src_labels"], wanted)
                             and self._owned(rec["dst_labels"], wanted)))]:
            del self.foreign_edges[key]


# ------------------------------------------------------------------ D-5 embed

def _fake_vector(sha, dim=VECTOR_DIM):
    out = []
    for i in range(dim):
        h = hashlib.sha256(f"{sha}:{i}".encode("utf-8")).hexdigest()
        out.append(round(int(h[:8], 16) / 0xFFFFFFFF * 2 - 1, 6))
    return out


def fake_embed_stage(fake_surreal, model="fake-embed-v1"):
    """Deterministic stand-in for embed.main() against a FakeSurreal (D-5).

    Mirrors embed.py's statement shape: select pattern rows with a non-empty
    search_txt, take the first 2000 chars, hash model+text, then UPDATE the row
    with a 768-float vector derived from that hash.
    """
    out = fake_surreal.rpc(
        "SELECT key, search_txt, embedding, embedding_sha FROM pattern WHERE search_txt != '';")
    rows = out[0]["result"]
    stmts = []
    for r in rows:
        txt = r["search_txt"][:2000]
        sha = embed.vec_sha(model, txt)
        vec = _fake_vector(sha)
        stmts.append(f"UPDATE {LG.rid(r['key'])} SET embedding = {LG.esc(vec)}, "
                     f"embedding_sha = {LG.esc(sha)};")
    if stmts:
        fake_surreal.rpc_batch(stmts, tolerate=False, chunk=40)
    return len(stmts)


# ------------------------------------------------------------------ canon D5/N-1

def canon_v1_objects():
    """v1: 3 nodes and 3 edges, no owner data, one RU string."""
    nodes = [
        {"id": "pat:fixture-a", "labels": ["Pattern"],
         "props": {"name": "Fixture A", "kind": "backend",
                   "summary": "привязка лицензии к устройству",
                   "problem": "fixture problem", "solution": "fixture solution"},
         "evidence": [{"src": "demo/fixture/a.py"}], "confidence": "verified"},
        {"id": "tech:fixture-b", "labels": ["Tech"],
         "props": {"name": "Fixture B", "category": "db", "summary": "original summary"},
         "evidence": [{"src": "demo/fixture/b.py"}], "confidence": "verified"},
        {"id": "proj:fixture-c", "labels": ["Project"],
         "props": {"name": "Fixture C", "caveats": "dropped in v2"},
         "evidence": [{"src": "demo/fixture/c.py"}], "confidence": "verified"},
    ]
    edges = [
        {"src": "proj:fixture-c", "type": "USES", "dst": "tech:fixture-b",
         "evidence": [{"src": "demo/fixture/e1.py"}], "confidence": "verified"},
        {"src": "pat:fixture-a", "type": "IMPLEMENTED_BY", "dst": "tech:fixture-b",
         "evidence": [{"src": "demo/fixture/e2.py"}], "confidence": "verified"},
        {"src": "tech:fixture-b", "type": "IMPLEMENTED_BY", "dst": "proj:fixture-c",
         "evidence": [{"src": "demo/fixture/e3.py"}], "confidence": "verified"},
    ]
    return nodes, edges


def canon_v2_objects():
    """v2 = v1 minus pat:fixture-a and its IMPLEMENTED_BY edge, plus pat:fixture-d
    and a SOLVES edge, with tech:fixture-b.summary edited and prop caveats
    removed from proj:fixture-c (N-1/N-4)."""
    nodes, edges = canon_v1_objects()
    nodes = [dict(n) for n in nodes if n["id"] != "pat:fixture-a"]
    edges = [dict(e) for e in edges
             if not (e["src"] == "pat:fixture-a" and e["type"] == "IMPLEMENTED_BY")]
    for n in nodes:
        n["props"] = dict(n["props"])
        if n["id"] == "tech:fixture-b":
            n["props"]["summary"] = "edited in v2"
        if n["id"] == "proj:fixture-c":
            n["props"].pop("caveats", None)
    nodes.append({"id": "pat:fixture-d", "labels": ["Pattern"],
                  "props": {"name": "Fixture D", "kind": "backend"},
                  "evidence": [{"src": "demo/fixture/d.py"}], "confidence": "verified"})
    edges.append({"src": "pat:fixture-d", "type": "SOLVES", "dst": "tech:fixture-b",
                  "evidence": [{"src": "demo/fixture/e4.py"}], "confidence": "verified"})
    return nodes, edges


def write_canon(root, nodes, edges):
    """Write a canon root (nodes/ + edges/, collected.jsonl) and return it."""
    from pathlib import Path
    root = Path(root)
    nd, ed = root / "nodes", root / "edges"
    nd.mkdir(parents=True, exist_ok=True)
    ed.mkdir(parents=True, exist_ok=True)
    (nd / "collected.jsonl").write_text(
        "\n".join(json.dumps(o, ensure_ascii=False) for o in nodes), encoding="utf-8")
    (ed / "collected.jsonl").write_text(
        "\n".join(json.dumps(o, ensure_ascii=False) for o in edges), encoding="utf-8")
    return root
