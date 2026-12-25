"""Deterministic JSONL -> SurrealDB loader for the Synapse knowledge graph.

Canonical sources: ../graph/nodes/*.jsonl, ../graph/edges/*.jsonl
Node line: {"id":"pat:demo-hwid-guard","labels":["Pattern"],"props":{...},"evidence":[{"src":"..."}],"confidence":"verified"}
Edge line: {"src":"...","type":"IMPLEMENTED_BY","dst":"...","props":{...},"evidence":[...]}

Requires a running SurrealDB (tools/surreal.ps1 start) and env SURREAL_PASS.
Rebuild semantics: full re-import from canonical files; the store is derived/disposable.
Verified against SurrealDB 3.2.4 (option<T>, FULLTEXT ANALYZER, HNSW, RELATE with id).
"""
import base64
import hashlib
import json
import os
import re
import sys
from pathlib import Path

from surreal_client import rpc_batch, rpc_single
from provenance import stamp, canon_relpath, edge_record_key
from failpoints import failpoint

ROOT = Path(__file__).resolve().parent.parent
_CANON = os.environ.get("KB_CANON_DIR")
NODES_DIR = (Path(_CANON) / "nodes") if _CANON else ROOT / "graph" / "nodes"
EDGES_DIR = (Path(_CANON) / "edges") if _CANON else ROOT / "graph" / "edges"
URL = os.environ.get("SURREAL_URL", "http://127.0.0.1:8123")
NS, DB = "kb", os.environ.get("KB_DB", "kg")
LABELS = ["Project", "Server", "Component", "Tech", "Pattern",
          "Dossier", "Finding", "Asset", "Runbook"]
TABLE = {l: l.lower() for l in LABELS}
PURGE_CHUNK = 500   # stale keys per DELETE statement (A4)
PURGE_POST = 40     # statements per purge POST (A4)
_PREFIX_TABLE = {"proj": "project", "srv": "server", "comp": "component",
                 "tech": "tech", "pat": "pattern", "dos": "dossier",
                 "find": "finding", "asset": "asset", "rb": "runbook", "domain": "asset"}


def _basic():
    pw = os.environ.get("SURREAL_PASS")
    if not pw:
        pass_file = ROOT / "runtime" / "surreal.pass"
        if pass_file.exists():
            pw = pass_file.read_text(encoding="utf-8").strip()
    if not pw:
        sys.exit("SURREAL_PASS env or runtime/surreal.pass required")
    return base64.b64encode(f"root:{pw}".encode()).decode()


def rpc(query: str):
    """One SurrealQL statement over the shared keep-alive transport
    (surreal_client.rpc_single); signature and raise semantics unchanged."""
    return rpc_single(query)


def rid(node_id: str):
    """'pat:demo-hwid-guard' -> `pattern:`demo-hwid-guard`` (table:key record id)."""
    kind, _, key = node_id.partition(":")
    table = _PREFIX_TABLE.get(kind)
    if table is None:
        raise RuntimeError(f"unknown id prefix in {node_id}")
    return f"{table}:`{key.replace(chr(96), '_')}`"


def esc(v):
    if isinstance(v, str):
        return "'" + v.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n") + "'"
    return json.dumps(v, ensure_ascii=False)


def files_for(d: Path):
    collected = d / "collected.jsonl"
    if collected.exists():
        return [collected]  # merged output already includes core seed
    return sorted(p for p in d.glob("*.jsonl") if p.name != "core.jsonl")


def canon_dirs():
    """(nodes_dir, edges_dir) honouring KB_CANON_DIR at call time; the module
    constants are the default (ROOT/graph/{nodes,edges})."""
    override = os.environ.get("KB_CANON_DIR")
    if override:
        base = Path(override)
        return base / "nodes", base / "edges"
    return NODES_DIR, EDGES_DIR


def read_jsonl(d: Path):
    for f in files_for(d):
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("//"):
                continue
            try:
                yield f.name, n, json.loads(line)
            except json.JSONDecodeError as e:
                sys.exit(f"JSON error {f}:{n}: {e}")


def _flat(v):
    """Flatten a prop value into search text: strings pass through, lists are
    joined, dicts become "key: value" pairs, anything else is dropped."""
    if isinstance(v, str):
        return v
    if isinstance(v, (list, tuple)):
        return " ".join(x for x in (_flat(i) for i in v) if x)
    if isinstance(v, dict):
        return " ".join(f"{k}: {_flat(x)}" for k, x in v.items() if _flat(x))
    return ""


def search_text(labels, p):
    name = p.get("name", "") or ""
    parts = [name, p.get("summary", ""), p.get("problem", ""),
             p.get("solution", ""), p.get("kind", ""), p.get("role", ""),
             p.get("steps", ""), p.get("caveats", "")]
    txt = " ".join(x for x in (_flat(i) for i in parts) if x)
    # joined lowercase token for compound/camelCase names ("FooBar" -> "foobar"):
    # the CAMEL tokenizer splits "FooBar" into foo+bar, so a lowercase whole-name
    # query token only matches if this joined form is present as its own token
    joined = re.sub(r"[^0-9a-zA-Zа-яА-ЯёЁ]+", "", str(name)).lower()
    if joined:
        txt = f"{joined} {txt}"
    return txt[:4000]


def schema():
    rpc(f"DEFINE NAMESPACE OVERWRITE {NS};"
        f"DEFINE DATABASE OVERWRITE {DB};")
    rpc("""
    DEFINE ANALYZER OVERWRITE kb_ru TOKENIZERS BLANK, CAMEL, CLASS, PUNCT FILTERS LOWERCASE, SNOWBALL(RUSSIAN);
    DEFINE ANALYZER OVERWRITE kb_en TOKENIZERS BLANK, CAMEL, CLASS, PUNCT FILTERS LOWERCASE, SNOWBALL(ENGLISH);
    """)
    for label in LABELS:
        t = TABLE[label]
        rpc(f"""
        DEFINE TABLE OVERWRITE {t} SCHEMAFULL;
        DEFINE FIELD OVERWRITE key         ON {t} TYPE string;
        DEFINE FIELD OVERWRITE labels      ON {t} TYPE array DEFAULT [];
        DEFINE FIELD OVERWRITE labels.*    ON {t} TYPE string;
        DEFINE FIELD OVERWRITE confidence  ON {t} TYPE string DEFAULT 'verified';
        DEFINE FIELD OVERWRITE evidence    ON {t} TYPE array DEFAULT [];
        DEFINE FIELD OVERWRITE evidence.*  ON {t} TYPE object FLEXIBLE;
        DEFINE FIELD OVERWRITE props       ON {t} TYPE object FLEXIBLE DEFAULT {{}};
        DEFINE FIELD OVERWRITE name       ON {t} TYPE option<string>;
        DEFINE FIELD OVERWRITE summary    ON {t} TYPE option<string>;
        DEFINE FIELD OVERWRITE search_txt ON {t} TYPE string DEFAULT '';
        DEFINE FIELD OVERWRITE search_en ON {t} TYPE string DEFAULT '';
        DEFINE FIELD OVERWRITE src_file     ON {t} TYPE option<string>;
        DEFINE FIELD OVERWRITE src_line     ON {t} TYPE option<int>;
        DEFINE FIELD OVERWRITE content_hash ON {t} TYPE option<string>;
        DEFINE FIELD OVERWRITE src_line_id  ON {t} TYPE option<string>;
        DEFINE INDEX OVERWRITE {t}_uid  ON {t} FIELDS key UNIQUE;
        REMOVE INDEX IF EXISTS {t}_ft ON {t};
        REMOVE INDEX IF EXISTS {t}_ft2 ON {t};
        """)
    # vectors only for Pattern (main semantic target); other labels covered by BM25
    rpc("""
    DEFINE FIELD OVERWRITE embedding ON pattern TYPE option<array<float>>;
    DEFINE FIELD OVERWRITE embedding_sha ON pattern TYPE option<string>;
    DEFINE INDEX OVERWRITE pattern_vec ON pattern FIELDS embedding HNSW DIMENSION 768 DIST COSINE EFC 150 M 16;
    """)


def upsert_node(o, prov):
    labels = o["labels"]
    p = dict(o.get("props", {}))
    for label in labels:
        t = TABLE[label]
        content = dict(
            key=o["id"], labels=labels,
            confidence=o.get("confidence", "verified"),
            evidence=o.get("evidence", []),
            props=p, name=p.get("name"), summary=p.get("summary"),
            search_txt=search_text(labels, p),
            search_en=search_text(labels, p),
            **prov)
        content = {k: v for k, v in content.items() if v is not None}
        # record id taken from node id's key part; table per label
        kind, _, key = o["id"].partition(":")
        rec = f"{t}:`{key.replace(chr(96), '_')}`"
        rpc(f"UPSERT {rec} MERGE {esc(content)};")
        # NB: `key` property holds the canonical prefixed id; never SET `id` (record id meta).


def edge_key(o):
    raw = f"{o['src']}|{o['type']}|{o['dst']}"
    if len(raw) <= 64:
        return raw.replace("`", "_").replace(":", "-")
    return hashlib.sha1(raw.encode()).hexdigest()[:32]


def rel_table(o) -> str:
    """Relation table name for an edge record (lowercased type) - the single
    derivation shared by relate(), main() and reconcile.py (D-4)."""
    return o["type"].lower()


def relate(o, known_tables, prov):
    t = rel_table(o)
    if t not in known_tables:
        rpc(f"""
        DEFINE TABLE OVERWRITE {t} SCHEMAFULL TYPE RELATION;
        DEFINE FIELD OVERWRITE key       ON {t} TYPE string;
        DEFINE FIELD OVERWRITE evidence  ON {t} TYPE array DEFAULT [];
        DEFINE FIELD OVERWRITE evidence.* ON {t} TYPE object FLEXIBLE;
        DEFINE FIELD OVERWRITE props     ON {t} TYPE object FLEXIBLE DEFAULT {{}};
        DEFINE FIELD OVERWRITE src_file     ON {t} TYPE option<string>;
        DEFINE FIELD OVERWRITE src_line     ON {t} TYPE option<int>;
        DEFINE FIELD OVERWRITE content_hash ON {t} TYPE option<string>;
        DEFINE FIELD OVERWRITE src_line_id  ON {t} TYPE option<string>;
        DEFINE INDEX OVERWRITE {t}_uid ON {t} FIELDS key UNIQUE;
        """)
        known_tables.add(t)
    # OR UPDATE: re-RELATE of the deterministic edge id on every rebuild would otherwise
    # warn per edge ("updated an existing record instead of creating"; Surreal 3.2 deprecation)
    rpc(f"RELATE OR UPDATE {rid(o['src'])}->{t}:`{edge_key(o)}`->{rid(o['dst'])} "
        f"CONTENT {esc(dict(key=edge_key(o), evidence=o.get('evidence', []),
                            props=o.get('props', {}), **prov))};")


def schema_search():
    """Build fulltext indexes AFTER data load: DEFINE INDEX rebuilds postings from
    rows; defining them before UPSERTs left stale postings and garbage matches."""
    for label in LABELS:
        t = TABLE[label]
        rpc(f"""
        DEFINE INDEX OVERWRITE {t}_ft  ON {t} FIELDS search_txt FULLTEXT ANALYZER kb_ru BM25(1.2, 0.75);
        DEFINE INDEX OVERWRITE {t}_ft2 ON {t} FIELDS search_en FULLTEXT ANALYZER kb_en BM25(1.2, 0.75);
        """)


def purge(node_ids, edge_keys_by_table, rel_tables):
    """Drop everything absent from canon so Surreal reaches the same synchronicity
    as the Neo4j branch (which does a full DETACH DELETE wipe each run):
    stale rows, stale tables (e.g. garbage `probe`) and stale indexes (e.g. `pf3`).

    A4: stale detection runs as ONE tolerate-batch POST (absent rel table ->
    ERR -> skipped, same as the healthy-run behavior); deletions are chunked
    `DELETE ... WHERE key IN [...]` statements (<=500 keys per statement)
    batched into POSTs of <=40. Prints stay byte-identical to the per-row
    purge and in the same phase order (tables -> indexes -> nodes -> edges);
    they are emitted after the covering POST succeeded, so a crash leaves
    prints only for completed statements — closest to the legacy semantics."""
    info = rpc("INFO FOR DB;")[0]["result"]
    expected_tables = set(TABLE.values()) | set(rel_tables)
    actions = []  # (statement, [print lines]) in legacy execution order
    for tname in sorted(info.get("tables", {})):
        if tname not in expected_tables:
            actions.append((f"REMOVE TABLE IF EXISTS {tname};",
                            [f"purge: removed stale table {tname}"]))
    for tname in sorted(expected_tables):
        try:
            tinfo = rpc(f"INFO FOR TABLE {tname};")[0]["result"]
        except Exception:
            continue
        if tname in TABLE.values():
            ok = {f"{tname}_uid", f"{tname}_ft", f"{tname}_ft2"}
            if tname == "pattern":
                ok.add("pattern_vec")
        else:
            ok = {f"{tname}_uid"}
        for iname in sorted(tinfo.get("indexes", {})):
            if iname not in ok:
                actions.append((f"REMOVE INDEX IF EXISTS {iname} ON {tname};",
                                [f"purge: removed stale index {iname} on {tname}"]))
    sel_tables = list(TABLE.values()) + sorted(rel_tables)
    sel_legs = [(t, f"SELECT key FROM {t};") for t in sel_tables]
    sel_results = {}
    for (tname, _q), (status, payload) in zip(sel_legs, rpc_batch(
            [q for _t, q in sel_legs], tolerate=True)):
        if status == "OK":
            sel_results[tname] = payload
        # ERR (absent rel table) -> no rows to purge for it
    for tname in TABLE.values():
        stale = [r["key"] for r in sel_results.get(tname, [])
                 if r.get("key") not in node_ids]
        for c0 in range(0, len(stale), PURGE_CHUNK):
            chunk = stale[c0:c0 + PURGE_CHUNK]
            actions.append((
                f"DELETE FROM {tname} WHERE key IN [{', '.join(esc(k) for k in chunk)}];",
                [f"purge: deleted stale node {k} ({tname})" for k in chunk]))
    for tname in sorted(rel_tables):
        ok = edge_keys_by_table.get(tname, set())
        stale = [r["key"] for r in sel_results.get(tname, [])
                 if r.get("key") not in ok]
        for c0 in range(0, len(stale), PURGE_CHUNK):
            chunk = stale[c0:c0 + PURGE_CHUNK]
            actions.append((
                f"DELETE FROM {tname} WHERE key IN [{', '.join(esc(k) for k in chunk)}];",
                [f"purge: deleted stale edge {k} ({tname})" for k in chunk]))
    for c0 in range(0, len(actions), PURGE_POST):
        post = actions[c0:c0 + PURGE_POST]
        rpc_batch([stmt for stmt, _lines in post], tolerate=False,
                  chunk=PURGE_POST)
        for _stmt, lines in post:
            for line in lines:
                print(line)


def main():
    schema()
    nodes_dir, edges_dir = canon_dirs()
    n = e = 0
    ids = set()
    for fname, ln, o in read_jsonl(nodes_dir):
        prov = stamp(canon_relpath(nodes_dir, fname, ROOT), ln, o["id"], o)
        upsert_node(o, prov)
        ids.add(o["id"])
        n += 1
    rel_tables = set()
    edge_keys = {}
    for fname, ln, o in read_jsonl(edges_dir):
        if o["src"] not in ids or o["dst"] not in ids:
            print(f"  SKIP {fname}:{ln} dangling {o['src']}-[{o['type']}]->{o['dst']}", file=sys.stderr)
            continue
        triple = edge_record_key(o["src"], o["type"], o["dst"])
        prov = stamp(canon_relpath(edges_dir, fname, ROOT), ln, triple, o)
        relate(o, rel_tables, prov)
        edge_keys.setdefault(rel_table(o), set()).add(edge_key(o))
        e += 1
    failpoint("before-purge")
    purge(ids, edge_keys, rel_tables)
    schema_search()
    print(f"loaded nodes={n} edges={e} edge_types={sorted(rel_tables)}")


if __name__ == "__main__":
    main()
