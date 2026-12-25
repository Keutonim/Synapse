"""Deterministic JSONL -> Neo4j loader (second backend alongside SurrealDB).

Canonical files: ../graph/nodes/collected.jsonl (+core), ../graph/edges/...
Full rebuild each run (store is derived). No LLM involvement.
Env: NEO4J_PASS (password in runtime/neo4j.pass), optional NEO4J_URI (default bolt://127.0.0.1:7687).

Same contract as validate.py enforces: ids prefixed `kind:key`, labels from ONTOLOGY,
evidence stored as a JSON string property on nodes AND as relationship properties.
"""
import json
import os
import re
import sys
from pathlib import Path

from neo4j import GraphDatabase

from provenance import stamp, canon_relpath, edge_record_key
from failpoints import failpoint

ROOT = Path(__file__).resolve().parent.parent
_CANON = os.environ.get("KB_CANON_DIR")
NODES_DIR = (Path(_CANON) / "nodes") if _CANON else ROOT / "graph" / "nodes"
EDGES_DIR = (Path(_CANON) / "edges") if _CANON else ROOT / "graph" / "edges"
URI = os.environ.get("NEO4J_URI", "bolt://127.0.0.1:7687")
LABELS = ["Project", "Server", "Component", "Tech", "Pattern",
          "Dossier", "Finding", "Asset", "Runbook"]
SAFE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")


def canon_dirs():
    """(nodes_dir, edges_dir) honouring KB_CANON_DIR at call time; the module
    constants are the default (ROOT/graph/{nodes,edges})."""
    override = os.environ.get("KB_CANON_DIR")
    if override:
        base = Path(override)
        return base / "nodes", base / "edges"
    return NODES_DIR, EDGES_DIR


def read_jsonl(d: Path):
    collected = d / "collected.jsonl"
    # exclude core.jsonl from the fallback glob, same as load_graph.files_for /
    # validate.active_files (core is a merge seed, never a direct import source)
    files = [collected] if collected.exists() else sorted(
        p for p in d.glob("*.jsonl") if p.name != "core.jsonl")
    for f in files:
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("//"):
                continue
            yield f.name, n, json.loads(line)


def main():
    pw = os.environ.get("NEO4J_PASS") or (ROOT / "runtime" / "neo4j.pass").read_text().strip()
    drv = GraphDatabase.driver(URI, auth=("neo4j", pw))
    drv.verify_connectivity()
    with drv.session(database="neo4j") as s:
        # wipe previous import (all our labels)
        for l in LABELS:
            s.run(f"MATCH (n:`{l}`) DETACH DELETE n")
        failpoint("neo4j-after-wipe")
        for l in LABELS:
            s.run(f"CREATE CONSTRAINT unique_{l.lower()}_id IF NOT EXISTS "
                  f"FOR (n:`{l}`) REQUIRE n.id IS UNIQUE")
        # A2: rows are batched into chunked UNWIND statements inside ONE
        # explicit transaction (node phase + edge phase); the per-row kwargs
        # (props json-dump rule, stxt join, ev string) are byte-identical to
        # the legacy per-row s.run() calls, so the final store state is the
        # same — with strictly stronger atomicity (single tx commit).
        nodes = 0
        ids = set()
        node_groups = {}          # exact label tuple -> [row, ...]
        nodes_dir, edges_dir = canon_dirs()
        for fname, ln, o in read_jsonl(nodes_dir):
            prov = stamp(canon_relpath(nodes_dir, fname, ROOT), ln, o["id"], o)
            labels = [l for l in o["labels"] if SAFE.fullmatch(l)]
            p = dict(o.get("props", {}))
            # joined lowercase token for camelCase names ("FooBar" -> "foobar"),
            # same normalization as Surreal's search_txt (loader/load_graph.py)
            joined = re.sub(r"[^0-9a-zA-Zа-яА-ЯёЁ]+", "", str(p.get("name", ""))).lower()
            stxt = " ".join(str(x) for x in (p.get("name", ""), p.get("summary", ""),
                                             p.get("problem", ""), p.get("solution", ""),
                                             p.get("kind", "")) if x)
            node_groups.setdefault(tuple(labels), []).append(dict(
                props={k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v)
                       for k, v in p.items()},
                id=o["id"], conf=o.get("confidence", "verified"),
                name=p.get("name"), summary=p.get("summary"),
                stxt=(f"{joined} {stxt}" if joined else stxt),
                ev=json.dumps(o.get("evidence", []), ensure_ascii=False),
                kind=labels[0],
                src_file=prov["src_file"], src_line=prov["src_line"],
                content_hash=prov["content_hash"], src_line_id=prov["src_line_id"],
            ))
            ids.add(o["id"])
            nodes += 1
        edge_groups = {}          # upper type -> [row, ...]
        edges = skipped = 0
        for fname, ln, o in read_jsonl(edges_dir):
            if o["src"] not in ids or o["dst"] not in ids:
                skipped += 1
                continue
            t = o["type"].upper()
            assert SAFE.fullmatch(t), t
            prov = stamp(canon_relpath(edges_dir, fname, ROOT), ln,
                         edge_record_key(o["src"], o["type"], o["dst"]), o)
            edge_groups.setdefault(t, []).append(dict(
                src=o["src"], dst=o["dst"],
                props={k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v)
                       for k, v in (o.get("props") or {}).items()},
                ev=json.dumps(o.get("evidence", []), ensure_ascii=False),
                src_file=prov["src_file"], src_line=prov["src_line"],
                content_hash=prov["content_hash"], src_line_id=prov["src_line_id"]))
            edges += 1
        with s.begin_transaction() as tx:
            CHUNK = 500
            for labels, rows in node_groups.items():
                label_part = ":".join(f"`{l}`" for l in labels)
                for c0 in range(0, len(rows), CHUNK):
                    tx.run(
                        f"UNWIND $rows AS row CREATE (n:{label_part}:`KB:{labels[0]}`) "
                        f"SET n += row.props, n.id=row.id, n.confidence=row.conf, "
                        f"n.name=row.name, n.summary=row.summary, "
                        f"n.search_txt=row.stxt, n.evidence=row.ev, n.kind=row.kind, "
                        f"n.src_file=row.src_file, n.src_line=row.src_line, "
                        f"n.content_hash=row.content_hash, n.src_line_id=row.src_line_id",
                        rows=rows[c0:c0 + CHUNK],
                    )
            for t, rows in edge_groups.items():
                for c0 in range(0, len(rows), CHUNK):
                    tx.run(
                        f"UNWIND $rows AS row MATCH (a {{id: row.src}}), (b {{id: row.dst}}) "
                        f"MERGE (a)-[r:`{t}`]->(b) "
                        f"SET r += row.props, r.evidence = row.ev, "
                        f"r.src_file=row.src_file, r.src_line=row.src_line, "
                        f"r.content_hash=row.content_hash, r.src_line_id=row.src_line_id",
                        rows=rows[c0:c0 + CHUNK],
                    )
        # fulltext for agents' keyword search
        s.run("CREATE FULLTEXT INDEX pattern_ftx IF NOT EXISTS FOR (n:Pattern) ON EACH "
              "[n.name, n.summary, n.search_txt]")
        try:
            s.run("CALL db.awaitIndex('pattern_ftx')")
        except Exception:
            pass  # index name for await differs by version; population is near-instant at this scale
    drv.close()
    print(f"neo4j loaded nodes={nodes} edges={edges} skipped={skipped}")


if __name__ == "__main__":
    main()
