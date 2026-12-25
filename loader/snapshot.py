"""Read-only snapshot of the derived stores (plan D8, WP4).

Emits counts, sorted hash sets, row digests, the canon expectations and an
optional deterministic spot check of stored provenance against the canon.
Never writes to any store.
"""
import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import load_graph as LG
import provenance as P

FOUR = ("src_file", "src_line", "content_hash", "src_line_id")
NODE_TABLES = list(LG.TABLE.values())
DIGEST_ROOTS = ("graph", "dossiers")
TRIPWIRE_ROOT = "runtime/merge-backup"

NODE_READ = ("MATCH (n) WHERE any(l IN labels(n) WHERE l IN $labels) "
             "RETURN n.id AS id, n.src_file AS src_file, n.src_line AS src_line, "
             "n.content_hash AS content_hash, n.src_line_id AS src_line_id, "
             "properties(n) AS props, labels(n) AS labels")
EDGE_READ = ("MATCH (a)-[r]->(b) WHERE any(l IN labels(a) WHERE l IN $labels) "
             "AND any(l IN labels(b) WHERE l IN $labels) "
             "RETURN a.id AS src, type(r) AS type, b.id AS dst, "
             "r.src_file AS src_file, r.src_line AS src_line, "
             "r.content_hash AS content_hash, r.src_line_id AS src_line_id, "
             "properties(r) AS props")


# ------------------------------------------------------------------ canon

def canon_digest(root):
    """sha256 over the sorted "<relpath> <size> <sha256(bytes)>" lines of every
    file under graph/** and dossiers/** plus the runtime/merge-backup/**
    tripwire. A root that does not exist contributes an empty section (N-5)."""
    root = Path(root)
    lines = []
    for rel in (*DIGEST_ROOTS, TRIPWIRE_ROOT):
        base = root / rel
        if not base.exists():
            continue
        for p in sorted(base.rglob("*")):
            if p.is_file():
                data = p.read_bytes()
                lines.append(f"{p.relative_to(root).as_posix()} {len(data)} "
                             f"{hashlib.sha256(data).hexdigest()}")
    h = hashlib.sha256()
    for line in sorted(lines):
        h.update((line + "\n").encode("utf-8"))
    return h.hexdigest()


def iter_canon(dir_path, root):
    """(src_file, src_line, obj) for every canon record. File selection comes
    from load_graph.files_for - the rule is never re-implemented here."""
    dir_path = Path(dir_path)
    for f in LG.files_for(dir_path):
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("//"):
                continue
            yield P.canon_relpath(dir_path, f.name, Path(root)), n, json.loads(line)


def canon_expectations(nodes_dir, edges_dir, root):
    nodes, edges, by_edge_key = {}, {}, {}
    for src_file, ln, o in iter_canon(nodes_dir, root):
        prov = P.stamp(src_file, ln, o["id"], o)
        nodes[o["id"]] = dict(prov, tables=[LG.TABLE[l] for l in o["labels"] if l in LG.TABLE])
    for src_file, ln, o in iter_canon(edges_dir, root):
        triple = P.edge_record_key(o["src"], o["type"], o["dst"])
        prov = P.stamp(src_file, ln, triple, o)
        edges[triple] = dict(prov, rel_table=LG.rel_table(o), key=LG.edge_key(o))
        by_edge_key[LG.edge_key(o)] = triple
    hashes = sorted([e["content_hash"] for e in nodes.values()]
                    + [e["content_hash"] for e in edges.values()])
    return {"nodes": nodes, "edges": edges, "by_edge_key": by_edge_key,
            "node_count": len(nodes), "edge_count": len(edges),
            "content_hashes": hashes}


def row_digest(row, exclude=()):
    r = {k: v for k, v in row.items() if k not in exclude}
    return hashlib.sha256(P.canonical_json(r).encode("utf-8")).hexdigest()


def _key_from_line_id(line_id):
    """record_key out of "<src_file>#<record_key>@<hash16>" (fallback for a
    stored relation row whose key is the sanitised edge_key)."""
    if not line_id or "#" not in line_id or "@" not in line_id:
        return None
    body = line_id.split("#", 1)[1]
    return body.rsplit("@", 1)[0] or None


# ------------------------------------------------------------------ stores

class _LGClient:
    """rpc / rpc_batch over the load_graph module globals (call time)."""

    def rpc(self, query):
        return LG.rpc(query)

    def rpc_batch(self, queries, tolerate=False, chunk=60):
        return LG.rpc_batch(queries, tolerate=tolerate, chunk=chunk)


def _surreal_rows(client):
    info = client.rpc("INFO FOR DB;")[0]["result"]
    tables = sorted(info.get("tables", {}))
    rel_tables = [t for t in tables if t not in NODE_TABLES]
    order = NODE_TABLES + rel_tables
    results = client.rpc_batch([f"SELECT * FROM {t};" for t in order], tolerate=True)
    out = []
    for t, (status, payload) in zip(order, results):
        if status != "OK":
            continue          # absent table -> ERR -> skipped, same as purge()
        for row in payload:
            out.append((t, row))
    return out


def _surreal_section(rows):
    docs = rels = vectors = without = 0
    hashes, vshas, rd, rdeq = [], [], [], []
    for t, row in rows:
        if t in NODE_TABLES:
            docs += 1
        else:
            rels += 1
        if row.get("content_hash"):
            hashes.append(row["content_hash"])
        rd.append(row_digest(row, exclude=("embedding",)))
        rdeq.append(row_digest(row, exclude=("embedding", "src_line")))
        if any(f not in row or row[f] is None for f in FOUR):
            without += 1
        if t == "pattern" and row.get("embedding") is not None:
            vectors += 1
            if row.get("embedding_sha"):
                vshas.append(row["embedding_sha"])
    return {"documents": docs, "relations": rels, "vectors": vectors,
            "content_hashes": sorted(hashes), "vector_shas": sorted(vshas),
            "row_digests": sorted(rd), "row_digests_eq": sorted(rdeq),
            "rows_without_provenance": without}


def _neo4j_rows(driver):
    import load_neo4j as LN
    labels = list(LN.LABELS)
    with driver.session(database="neo4j") as s:
        node_rows = [dict(r) for r in s.run(NODE_READ, labels=labels)]
        edge_rows = [dict(r) for r in s.run(EDGE_READ, labels=labels)]
    return node_rows, edge_rows


def _neo4j_section(node_rows, edge_rows):
    hashes, rd, rdeq = [], [], []
    for rec in node_rows + edge_rows:
        if rec.get("content_hash"):
            hashes.append(rec["content_hash"])
        rd.append(row_digest(rec))
        rdeq.append(row_digest(rec, exclude=("src_line",)))
    return {"nodes": len(node_rows), "edges": len(edge_rows),
            "content_hashes": sorted(hashes), "row_digests": sorted(rd),
            "row_digests_eq": sorted(rdeq)}


def _spot_samples(entries, canon, store, n):
    """First N records by sorted (src_file, record_key) - never table order,
    never random (D-11)."""
    def sort_key(e):
        table, key, row = e
        return (row.get("src_file") or "", key, table)

    picked = sorted(entries, key=sort_key)[:n]
    samples, matched, mismatched = [], 0, 0
    for table, key, row in picked:
        entry = canon["nodes"].get(key) or canon["edges"].get(key)
        canon_hash = entry["content_hash"] if entry else None
        stored = row.get("content_hash")
        ok = canon_hash is not None and canon_hash == stored
        matched += 1 if ok else 0
        mismatched += 0 if ok else 1
        samples.append({"store": store, "table": table, "record_key": key,
                        "src_line_id": row.get("src_line_id"),
                        "src_file": row.get("src_file"), "src_line": row.get("src_line"),
                        "canon_hash": canon_hash, "stored_hash": stored, "match": ok})
    return {"matched": matched, "mismatched": mismatched, "samples": samples}


def build_snapshot(store="all", spot=0, client=None, driver=None):
    nodes_dir, edges_dir = LG.canon_dirs()
    canon = canon_expectations(nodes_dir, edges_dir, LG.ROOT)
    snap = {"hash_algo": P.HASH_ALGO,
            "canon_digest": canon_digest(LG.ROOT),
            "canon": {"nodes": canon["node_count"], "edges": canon["edge_count"],
                      "content_hashes": canon["content_hashes"]}}
    spot_out = {}
    if store in ("all", "surreal"):
        client = client or _LGClient()
        rows = _surreal_rows(client)
        snap["surreal"] = _surreal_section(rows)
        if spot:
            entries = []
            for t, row in rows:
                if t in NODE_TABLES:
                    key = row.get("key")
                else:
                    key = (canon["by_edge_key"].get(row.get("key"))
                           or _key_from_line_id(row.get("src_line_id")))
                if key:
                    entries.append((t, key, row))
            spot_out["surreal"] = _spot_samples(entries, canon, "surreal", spot)
    if store in ("all", "neo4j"):
        driver = driver if driver is not None else open_driver()
        node_rows, edge_rows = _neo4j_rows(driver)
        snap["neo4j"] = _neo4j_section(node_rows, edge_rows)
        if spot:
            entries = [((r.get("labels") or ["node"])[0], r.get("id"), r) for r in node_rows]
            entries += [(r.get("type"),
                         P.edge_record_key(r["src"], r["type"], r["dst"]), r)
                        for r in edge_rows]
            spot_out["neo4j"] = _spot_samples(entries, canon, "neo4j", spot)
    if spot:
        snap["spot"] = spot_out
    snap["taken_at"] = datetime.now(timezone.utc).isoformat()
    return snap


def open_driver():
    """Real Neo4j driver for the CLI. Tests always pass a fake instead."""
    from neo4j import GraphDatabase

    import load_neo4j as LN
    pw = os.environ.get("NEO4J_PASS") or (LG.ROOT / "runtime" / "neo4j.pass").read_text().strip()
    drv = GraphDatabase.driver(LN.URI, auth=("neo4j", pw))
    drv.verify_connectivity()
    return drv


def main(argv=None):
    ap = argparse.ArgumentParser(description="Read-only snapshot of the derived stores")
    ap.add_argument("--out", required=True)
    ap.add_argument("--store", default="all", choices=["all", "surreal", "neo4j"])
    ap.add_argument("--spot", type=int, default=0)
    args = ap.parse_args(argv)
    try:
        snap = build_snapshot(store=args.store, spot=args.spot)
    except Exception as ex:                      # connection / configuration error
        print(f"snapshot error: {ex}", file=sys.stderr)
        return 2
    Path(args.out).write_text(
        json.dumps(snap, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    print(f"snapshot written: {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
