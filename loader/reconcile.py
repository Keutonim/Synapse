"""Canon-driven reconciliation of the derived stores (plan D4, WP5).

Dry-run by default. --apply removes ORPHANS ONLY (edges before nodes) and is
all-or-nothing: if a guard fires nothing is deleted anywhere and the run exits
2 with a REFUSED block. The canon decides - there is no store-to-store
comparison, no healing, no canon write, and tools/merge_inbox.py is never run.

Guards (N-2):
  G-1  a table that has orphans AND misplaced rows proves the table derivation
       disagrees with the canon -> refuse.
  G-2  any canon record that fails to derive makes the expectation set
       incomplete -> refuse.
missing / stale / misplaced never block orphan removal.

Scope of the destructive leg (S-1): the Surreal read is limited to the nine node
tables plus relation tables that declare the loader's relation schema, and the
Neo4j deletes carry the loader's label predicate - so `--apply` can never touch
a table, node or relationship the loader does not own.

W1d ruling: a canon-present row is never an orphan and never deleted. It is
stale (report-only) with a reason in the additive stale_reasons map:
provenance_missing / hash_mismatch / provenance_mispointed. src_line is
revision-scoped: it is never compared for equality, only resolved against the
current canon file.
"""
import argparse
import json
import os
import re
import sys
from pathlib import Path

import embed
import load_graph as LG
import provenance as P

FOUR = ("src_file", "src_line", "content_hash", "src_line_id")
NODE_TABLES = list(LG.TABLE.values())
SAFE_TYPE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")

NODE_READ = ("MATCH (n) WHERE any(l IN labels(n) WHERE l IN $labels) "
             "RETURN n.id AS id, n.src_file AS src_file, n.src_line AS src_line, "
             "n.content_hash AS content_hash, n.src_line_id AS src_line_id, labels(n) AS labels")
EDGE_READ = ("MATCH (a)-[r]->(b) WHERE any(l IN labels(a) WHERE l IN $labels) "
             "AND any(l IN labels(b) WHERE l IN $labels) "
             "RETURN a.id AS src, type(r) AS type, b.id AS dst, "
             "r.src_file AS src_file, r.src_line AS src_line, "
             "r.content_hash AS content_hash, r.src_line_id AS src_line_id")


def _iter_canon(dir_path, root, errors):
    """(src_file, src_line, obj) per canon record; file selection comes from
    load_graph.files_for and is never re-implemented here."""
    dir_path = Path(dir_path)
    for f in LG.files_for(dir_path):
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("//"):
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as ex:
                errors.append(f"unparsable canon line {f.name}:{n}: {ex}")
                continue
            yield P.canon_relpath(dir_path, f.name, Path(root)), n, obj


def canon_expectations(nodes_dir, edges_dir, root):
    """Expectations from the canon only, through the loader's own rules.

    line_index (W1d ruling): {src_file: {line_no: (record_key, content_hash)}},
    built from the same canon read - no second file pass."""
    expect = {"nodes": {}, "edges": {}, "nodes_by_table": {},
              "edge_keys": {}, "edges_by_key": {}, "line_index": {}}
    errors = []
    for src_file, ln, o in _iter_canon(nodes_dir, root, errors):
        try:
            nid, labels = o["id"], o["labels"]
        except (KeyError, TypeError):
            errors.append(f"canon node without id/labels at {src_file}:{ln}")
            continue
        try:
            LG.rid(nid)                       # unknown id prefix -> RuntimeError
        except RuntimeError as ex:
            errors.append(str(ex))
            continue
        tables = []
        bad = False
        for label in labels:
            if label not in LG.TABLE:
                errors.append(f"unknown label {label} on {nid}")
                bad = True
                break
            tables.append(LG.TABLE[label])
        if bad:
            continue
        prov = P.stamp(src_file, ln, nid, o)
        expect["nodes"][nid] = dict(prov, tables=tables, record_key=nid)
        expect["line_index"].setdefault(src_file, {})[ln] = (nid, prov["content_hash"])
        for t in tables:
            expect["nodes_by_table"].setdefault(t, set()).add(nid)
    for src_file, ln, o in _iter_canon(edges_dir, root, errors):
        try:
            src, etype, dst = o["src"], o["type"], o["dst"]
        except (KeyError, TypeError):
            errors.append(f"canon edge without src/type/dst at {src_file}:{ln}")
            continue
        if not SAFE_TYPE.fullmatch(str(etype)):
            errors.append(f"unusable edge type {etype!r} at {src_file}:{ln}")
            continue
        triple = P.edge_record_key(src, etype, dst)
        prov = P.stamp(src_file, ln, triple, o)
        rel, key = LG.rel_table(o), LG.edge_key(o)
        expect["edges"][triple] = dict(prov, rel_table=rel, key=key, record_key=triple)
        expect["line_index"].setdefault(src_file, {})[ln] = (triple, prov["content_hash"])
        expect["edge_keys"].setdefault(rel, {})[key] = triple
        expect["edges_by_key"][key] = (triple, rel)
    return expect, errors


RELATION_FIELDS = frozenset(("key", "evidence", "props", "src_file",
                             "src_line", "content_hash", "src_line_id"))


def _is_loader_relation_table(client, table):
    """True when a relation table is one the loader created.

    Surreal counterpart of the Neo4j label predicate (F-1): a table is
    loader-owned when it declares the loader's relation schema - key, evidence,
    props and the four provenance fields - and its `{t}_uid` unique index on
    `key`. A foreign table in the same database is therefore never read as
    canon edges and can never enter a delete batch, while a relation table the
    canon legitimately emptied stays in scope (plan D4 §6, WP5 test 8 / N-2:
    a legitimately emptied table must still be cleaned, not refused).
    """
    try:
        info = client.rpc(f"INFO FOR TABLE {table};")[0]["result"]
    except Exception:
        return False
    fields = set(info.get("fields", {}) or {})
    indexes = set(info.get("indexes", {}) or {})
    return RELATION_FIELDS <= fields and f"{table}_uid" in indexes


def read_surreal(client):
    info = client.rpc("INFO FOR DB;")[0]["result"]
    tables = sorted(info.get("tables", {}))
    rel_tables = [t for t in tables if t not in NODE_TABLES
                  and _is_loader_relation_table(client, t)]
    order = NODE_TABLES + rel_tables
    proj = "key, src_file, src_line, content_hash, src_line_id"
    results = client.rpc_batch([f"SELECT {proj} FROM {t};" for t in order], tolerate=True)
    rows = []
    for t, (status, payload) in zip(order, results):
        if status != "OK":
            continue                      # absent table -> ERR -> skipped
        for row in payload:
            rows.append((t, row))
    vec = client.rpc_batch(
        ["SELECT key, search_txt, embedding, embedding_sha, content_hash FROM pattern;"],
        tolerate=True)
    vectors = vec[0][1] if vec and vec[0][0] == "OK" else []
    return rows, vectors


def read_neo4j(driver):
    import load_neo4j as LN
    labels = list(LN.LABELS)
    with driver.session(database="neo4j") as s:
        node_rows = [dict(r) for r in s.run(NODE_READ, labels=labels)]
        edge_rows = [dict(r) for r in s.run(EDGE_READ, labels=labels)]
    return node_rows, edge_rows


def _missing_prov(row):
    return any(row.get(f) in (None, "") for f in FOUR)


def stale_reason(row_prov, exp, canon_line_index):
    """W1d ruling: why a canon-present row cannot be verified against its canon
    record, or None when it can. src_line is revision-scoped: it is never
    compared for equality, only resolved against the current canon file."""
    fields = ("src_file", "src_line", "content_hash", "src_line_id")
    if any(row_prov.get(f) in (None, "") for f in fields):
        return "provenance_missing"
    if row_prov["content_hash"] != exp["content_hash"]:
        return "hash_mismatch"
    if (row_prov["src_file"] != exp["src_file"]
            or row_prov["src_line_id"] != exp["src_line_id"]):
        return "provenance_mispointed"
    hit = canon_line_index.get(row_prov["src_file"], {}).get(row_prov["src_line"])
    if hit is None or hit != (exp["record_key"], exp["content_hash"]):
        return "provenance_mispointed"
    return None


def _entry(table, key, **extra):
    e = {"table": table, "key": key}
    e.update(extra)
    return e


def _sorted(entries):
    return sorted(entries, key=lambda e: (e.get("table") or "", str(e.get("key")),
                                          str(e.get("record_key"))))


def classify_surreal(rows, vectors, expect, model):
    index = expect["line_index"]
    reasons = {}
    out = {"orphan_nodes": [], "orphan_edges": [], "orphan_vectors": [],
           "stale": [], "missing": [], "misplaced": [], "stale_vectors": [],
           "rows_without_provenance": 0}
    seen_nodes, seen_edges = {}, {}
    for t, row in rows:
        key = row.get("key")
        prov_missing = _missing_prov(row)
        if prov_missing:
            out["rows_without_provenance"] += 1
        if t in NODE_TABLES:
            seen_nodes.setdefault(t, set()).add(key)
            exp = expect["nodes"].get(key)
            if exp is None:
                out["orphan_nodes"].append(_entry(t, key))
            elif key not in expect["nodes_by_table"].get(t, set()):
                out["misplaced"].append(_entry(t, key, record_key=key))
            else:
                reason = stale_reason(row, exp, index)
                if reason:
                    out["stale"].append(_entry(t, key, record_key=key,
                                               stored_hash=row.get("content_hash"),
                                               canon_hash=exp["content_hash"]))
                    reasons[key] = reason
        else:
            seen_edges.setdefault(t, set()).add(key)
            canon_edge = expect["edges_by_key"].get(key)
            if canon_edge is None:
                out["orphan_edges"].append(_entry(t, key))
            else:
                triple, rel = canon_edge
                if rel != t:
                    out["misplaced"].append(_entry(t, key, record_key=triple))
                else:
                    exp = expect["edges"][triple]
                    reason = stale_reason(row, exp, index)
                    if reason:
                        out["stale"].append(_entry(t, key, record_key=triple,
                                                   stored_hash=row.get("content_hash"),
                                                   canon_hash=exp["content_hash"]))
                        reasons[triple] = reason
    for nid, exp in expect["nodes"].items():
        for t in exp["tables"]:
            if nid not in seen_nodes.get(t, set()):
                out["missing"].append(_entry(t, nid, record_key=nid))
    for rel, keys in expect["edge_keys"].items():
        for key, triple in keys.items():
            if key not in seen_edges.get(rel, set()):
                out["missing"].append(_entry(rel, key, record_key=triple))
    for row in vectors:
        if row.get("embedding") is None:
            continue
        key = row.get("key")
        exp = expect["nodes"].get(key)
        if exp is None:
            out["orphan_vectors"].append(_entry("pattern", key))
            continue
        txt = (row.get("search_txt") or "")[:2000]
        sha_ok = row.get("embedding_sha") == embed.vec_sha(model, txt)
        if row.get("content_hash") != exp["content_hash"] or not sha_ok:
            out["stale_vectors"].append(_entry("pattern", key, record_key=key,
                                               stored_hash=row.get("content_hash"),
                                               canon_hash=exp["content_hash"]))
    for k in ("orphan_nodes", "orphan_edges", "orphan_vectors", "stale",
              "missing", "misplaced", "stale_vectors"):
        out[k] = _sorted(out[k])
    out["stale_reasons"] = {k: reasons[k] for k in sorted(reasons)}
    return out


def classify_neo4j(node_rows, edge_rows, expect):
    index = expect["line_index"]
    reasons = {}
    out = {"orphan_nodes": [], "orphan_edges": [], "stale": [], "missing": [],
           "misplaced": [], "rows_without_provenance": 0}
    seen_nodes, seen_edges = set(), set()
    for rec in node_rows:
        nid = rec.get("id")
        seen_nodes.add(nid)
        label = (rec.get("labels") or ["node"])[0]
        exp = expect["nodes"].get(nid)
        if exp is None:
            out["orphan_nodes"].append(_entry(label, nid, id=nid))
        else:
            reason = stale_reason(rec, exp, index)
            if reason:
                out["stale"].append(_entry(label, nid, record_key=nid,
                                           stored_hash=rec.get("content_hash"),
                                           canon_hash=exp["content_hash"]))
                reasons[nid] = reason
        if _missing_prov(rec):
            out["rows_without_provenance"] += 1
    for rec in edge_rows:
        triple = P.edge_record_key(rec["src"], rec["type"], rec["dst"])
        seen_edges.add(triple)
        exp = expect["edges"].get(triple)
        if exp is None:
            out["orphan_edges"].append(_entry(rec["type"], triple, src=rec["src"],
                                              type=rec["type"], dst=rec["dst"]))
        else:
            reason = stale_reason(rec, exp, index)
            if reason:
                out["stale"].append(_entry(rec["type"], triple, record_key=triple,
                                           stored_hash=rec.get("content_hash"),
                                           canon_hash=exp["content_hash"]))
                reasons[triple] = reason
        if _missing_prov(rec):
            out["rows_without_provenance"] += 1
    for nid in expect["nodes"]:
        if nid not in seen_nodes:
            out["missing"].append(_entry("node", nid, record_key=nid))
    for triple in expect["edges"]:
        if triple not in seen_edges:
            out["missing"].append(_entry(expect["edges"][triple]["rel_table"], triple,
                                         record_key=triple))
    for k in ("orphan_nodes", "orphan_edges", "stale", "missing", "misplaced"):
        out[k] = _sorted(out[k])
    out["stale_reasons"] = {k: reasons[k] for k in sorted(reasons)}
    return out


def _guard(errors, surreal):
    """G-2 first (incomplete expectations), then G-1 (derivation mismatch)."""
    if errors:
        return {"guard": "G-2", "table": None,
                "reason": f"{len(errors)} canon record(s) failed to derive: {errors[0]}"}
    if surreal:
        orphans, misplaced = {}, {}
        for e in (surreal["orphan_nodes"] + surreal["orphan_edges"]
                  + surreal["orphan_vectors"]):
            orphans[e["table"]] = orphans.get(e["table"], 0) + 1
        for e in surreal["misplaced"]:
            misplaced[e["table"]] = misplaced.get(e["table"], 0) + 1
        for t in sorted(orphans):
            if misplaced.get(t):
                return {"guard": "G-1", "table": t,
                        "reason": (f"table {t} holds {orphans[t]} orphan(s) and "
                                   f"{misplaced[t]} misplaced row(s): the table "
                                   f"derivation disagrees with the canon")}
    return None


def _surreal_delete_statements(surreal):
    """Edges before nodes; purge constants; one DELETE per <=PURGE_CHUNK keys."""
    out = []
    for entries in (surreal["orphan_edges"], surreal["orphan_nodes"]):
        by_table = {}
        for e in entries:
            by_table.setdefault(e["table"], []).append(e["key"])
        for t in sorted(by_table):
            keys = sorted(by_table[t])
            for c0 in range(0, len(keys), LG.PURGE_CHUNK):
                chunk = keys[c0:c0 + LG.PURGE_CHUNK]
                out.append(f"DELETE FROM {t} WHERE key IN "
                           f"[{', '.join(LG.esc(k) for k in chunk)}];")
    return out


def _delete_surreal(client, surreal):
    stmts = _surreal_delete_statements(surreal)
    for c0 in range(0, len(stmts), LG.PURGE_POST):
        client.rpc_batch(stmts[c0:c0 + LG.PURGE_POST], tolerate=False, chunk=LG.PURGE_POST)


def _delete_neo4j(driver, neo):
    """Destructive leg, scoped to the loader's own labels (D4 §3, F-1).

    Both statements carry the label predicate, so an unrelated graph in the same
    database that happens to use the same id value (or the same id triple) is
    never touched - only nodes and relationships the loader owns.
    """
    import load_neo4j as LN
    labels = list(LN.LABELS)
    rows_e = [{"src": e["src"], "type": e["type"], "dst": e["dst"]} for e in neo["orphan_edges"]]
    rows_n = [{"id": e["id"]} for e in neo["orphan_nodes"]]
    with driver.session(database="neo4j") as s:
        for c0 in range(0, len(rows_e), LG.PURGE_CHUNK):
            s.run("UNWIND $rows AS row MATCH (a {id: row.src}), (b {id: row.dst}) "
                  "WHERE any(l IN labels(a) WHERE l IN $labels) "
                  "AND any(l IN labels(b) WHERE l IN $labels) "
                  "MATCH (a)-[r]->(b) WHERE type(r) = row.type DELETE r",
                  rows=rows_e[c0:c0 + LG.PURGE_CHUNK], labels=labels)
        for c0 in range(0, len(rows_n), LG.PURGE_CHUNK):
            s.run("UNWIND $rows AS row MATCH (n {id: row.id}) "
                  "WHERE any(l IN labels(n) WHERE l IN $labels) DETACH DELETE n",
                  rows=rows_n[c0:c0 + LG.PURGE_CHUNK], labels=labels)


def reconcile(store="all", apply=False, client=None, driver=None, model=None):
    """Run the reconciliation and return the deterministic report."""
    model = model or embed.MODEL
    nodes_dir, edges_dir = LG.canon_dirs()
    expect, errors = canon_expectations(nodes_dir, edges_dir, LG.ROOT)
    report = {"hash_algo": P.HASH_ALGO,
              "mode": "apply" if apply else "dry-run",
              "store": store,
              "canon": {"nodes": len(expect["nodes"]), "edges": len(expect["edges"])},
              "derive_errors": sorted(errors),
              "surreal": None, "neo4j": None,
              "removed": {"surreal": {"nodes": [], "edges": [], "vectors": []},
                          "neo4j": {"nodes": [], "edges": []}},
              "refused": None}
    if store in ("all", "surreal"):
        client = client or _LGClient()
        rows, vectors = read_surreal(client)
        report["surreal"] = classify_surreal(rows, vectors, expect, model)
    if store in ("all", "neo4j"):
        driver = driver if driver is not None else _open_driver()
        node_rows, edge_rows = read_neo4j(driver)
        report["neo4j"] = classify_neo4j(node_rows, edge_rows, expect)

    guard = _guard(report["derive_errors"], report["surreal"])
    if apply and guard:
        report["refused"] = guard
        report["differences"] = _count_differences(report)
        return report
    if apply:
        if report["surreal"]:
            _delete_surreal(client, report["surreal"])
            report["removed"]["surreal"] = {
                "nodes": report["surreal"]["orphan_nodes"],
                "edges": report["surreal"]["orphan_edges"],
                "vectors": report["surreal"]["orphan_vectors"]}
        if report["neo4j"]:
            _delete_neo4j(driver, report["neo4j"])
            report["removed"]["neo4j"] = {"nodes": report["neo4j"]["orphan_nodes"],
                                          "edges": report["neo4j"]["orphan_edges"]}
    report["differences"] = _count_differences(report)
    return report


def _count_differences(report):
    n = len(report["derive_errors"])
    for section in ("surreal", "neo4j"):
        sec = report.get(section)
        if not sec:
            continue
        for k, v in sec.items():
            if isinstance(v, list):
                n += len(v)
    return n


def exit_code(report):
    if report.get("refused"):
        return 2
    return 1 if report.get("differences") else 0


class _LGClient:
    """rpc / rpc_batch over the load_graph module globals (call time)."""

    def rpc(self, query):
        return LG.rpc(query)

    def rpc_batch(self, queries, tolerate=False, chunk=60):
        return LG.rpc_batch(queries, tolerate=tolerate, chunk=chunk)


def _open_driver():
    from neo4j import GraphDatabase

    import load_neo4j as LN
    pw = os.environ.get("NEO4J_PASS") or (LG.ROOT / "runtime" / "neo4j.pass").read_text().strip()
    drv = GraphDatabase.driver(LN.URI, auth=("neo4j", pw))
    drv.verify_connectivity()
    return drv


def _print(report, quiet):
    if quiet:
        return
    print(f"reconcile mode={report['mode']} store={report['store']} "
          f"canon nodes={report['canon']['nodes']} edges={report['canon']['edges']}")
    for section in ("surreal", "neo4j"):
        sec = report.get(section)
        if not sec:
            continue
        for k in sorted(sec):
            v = sec[k]
            if isinstance(v, (list, dict)):
                print(f"  {section}.{k}: {len(v)}")
            else:
                print(f"  {section}.{k}: {v}")
    if report["refused"]:
        r = report["refused"]
        print(f"REFUSED {r['guard']} table={r['table']} reason={r['reason']}")
    if report["mode"] == "apply":
        for section in ("surreal", "neo4j"):
            for k, v in report["removed"][section].items():
                print(f"  removed {section}.{k}: {len(v)}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Canon-driven reconciliation (dry-run by default)")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--store", default="all", choices=["all", "surreal", "neo4j"])
    ap.add_argument("--json", dest="json_out")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)
    try:
        report = reconcile(store=args.store, apply=args.apply)
    except Exception as ex:
        print(f"reconcile error: {ex}", file=sys.stderr)
        return 2
    _print(report, args.quiet)
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    return exit_code(report)


if __name__ == "__main__":
    sys.exit(main())
