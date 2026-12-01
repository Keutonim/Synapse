"""Query CLI for the knowledge graph (run against local SurrealDB).

  uv run python ask.py stats
  uv run python ask.py search "как защитить лицензию от переноса на другой пк"
  uv run python ask.py node pat:demo-hwid-guard
  uv run python ask.py neighbors pat:demo-hwid-guard
  uv run python ask.py sql "SELECT count() FROM pattern GROUP ALL;"
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from load_graph import rpc, TABLE
from surreal_client import rpc_batch
import embed as E

TABLES = list(TABLE.values())


def out(rows):
    print(json.dumps(rows, ensure_ascii=False, indent=1, default=str))


def cmd_stats():
    for t in TABLES:
        try:
            r = rpc(f"SELECT count() FROM {t} GROUP ALL;")[0]["result"]
            print(f"{t}: {r[0]['count'] if r else 0}")
        except Exception as ex:
            print(f"{t}: ERROR: {str(ex)[:200]}")


STOPWORDS = set("""и в не что он на я с со как а то все она так его но да ты к у же вы за бы по только ее мне было вот от меня еще нет о из ему теперь когда даже ну вдруг ли если уже или ни быть был него до вас нибудь опять нас про всего их тоже себя где
the a an and or but if then else of to in on at by for with without from is are was were be been being this that these those it its as not no yes all any can will just he she they we you i me my""".split())


def clean_query(text: str):
    import re
    toks = re.findall(r"[A-Za-zА-Яа-яЁё0-9_\-]{3,}", text.lower())
    kept = [t for t in toks if t not in STOPWORDS]
    return " ".join(kept) if kept else text.lower()


def cmd_search(text: str):
    """Hybrid: BM25 (RU+EN stems, cleaned query) + kNN leg, RRF merged client-side.
    Fallback leg: if BM25 found nothing (kb_ru stemming is unstable on some word
    forms, e.g. «заявка»), retry with case-insensitive CONTAINS and mark results.

    A3: the BM25/CONTAINS legs keep their exact statement texts and are packed
    into <=60-statement POSTs over the shared keep-alive transport; per-word
    ranks feeding RRF 1/(60+rank) are walked in statement order == legacy loop
    order, so scores and result order are preserved bit-for-bit."""
    words = list(dict.fromkeys(clean_query(text).split()))[:6]
    scores = {}
    ft_hits = 0
    legs = []
    for tbl in TABLES:
        for col in ("search_txt", "search_en"):
            for w in words:
                legs.append((tbl, w, f"SELECT key, name, summary FROM {tbl} "
                                     f"WHERE {col} @@ {json.dumps(w)} LIMIT 10;"))
    try:
        results = rpc_batch([q for _tbl, _w, q in legs], tolerate=True)
    except Exception as ex:
        results = [("CONNFAIL", ex)] * len(legs)
    for (tbl, w, _q), (status, payload) in zip(legs, results):
        if status == "OK":
            ft = payload
            ft_hits += len(ft)
            for rank, row in enumerate(ft):
                e = scores.setdefault(row["key"], [row, 0.0, 0.0])
                e[1] += 1.0 / (60 + rank)
        else:
            print(f"BM25 leg failed on {tbl}/{w}:", str(payload)[:100])
    contains_used = False
    if ft_hits == 0:
        contains_used = True
        print("(BM25 дал 0 совпадений — fallback-нога CONTAINS; RU-стемминг kb_ru нестабилен)")
        legs = []
        for tbl in TABLES:
            for w in words:
                legs.append((tbl, w, f"SELECT key, name, summary FROM {tbl} "
                                     f"WHERE string::lowercase(search_txt) CONTAINS {json.dumps(w.lower())} "
                                     f"LIMIT 10;"))
        try:
            results = rpc_batch([q for _tbl, _w, q in legs], tolerate=True)
        except Exception as ex:
            results = [("CONNFAIL", ex)] * len(legs)
        for (tbl, w, _q), (status, payload) in zip(legs, results):
            if status == "OK":
                rows = payload
                for rank, row in enumerate(rows):
                    e = scores.setdefault(row["key"], [row, 0.0, 0.0])
                    e[1] += 1.0 / (60 + rank)
            else:
                print(f"CONTAINS leg failed on {tbl}/{w}:", str(payload)[:100])
    try:
        q_prefix, _ = E.prefixes(E.MODEL)
        vec = E.embed(q_prefix + text)
        vs = ",".join(f"{x:.6f}" for x in vec)
        kn = rpc(f"SELECT key, name, summary, vector::distance::knn() AS vdist FROM pattern "
                 f"WHERE embedding <|15,200|> [{vs}];")[0]["result"]
        for rank, row in enumerate(kn):
            k = row["key"]
            entry = scores.setdefault(k, [row, 0.0, 1.0 / (60 + rank)])
            entry[2] = 1.0 / (60 + rank)
    except Exception as e:
        print("vector leg failed (run embed.py first):", str(e)[:140])
    ranked = sorted(scores.values(), key=lambda x: -(x[1] + x[2]))[:12]
    for row, sft, svn in ranked:
        tag = " [contains]" if contains_used else ""
        print(f"- {row.get('key')}{tag}  ft={round(sft,4)} vec={round(svn,4)}  {row.get('name')}")
        if row.get("summary"):
            print(f"    {str(row['summary'])[:140]}")


from load_graph import rid  # noqa: E402

REL_TYPES = ["depends_on", "deployed_on", "discovered_in", "documented_in",
             "has_component", "implemented_by", "part_of", "protected_by",
             "related_to", "solves", "supersedes", "uses"]


def cmd_node(nid: str):
    out(rpc(f"SELECT * OMIT embedding FROM {rid(nid)};")[0]["result"])


def cmd_neighbors(nid: str):
    """Scan relation tables for edges touching the canonical record of nid."""
    rec = str(rid(nid))
    hits = []
    for t in REL_TYPES:
        # classify direction server-side with two queries: SurrealQL record-id
        # equality is correct, while a client-side str() comparison breaks
        # (Surreal JSON omits backticks for simple keys, rid() always adds them)
        try:
            outs = rpc(f"SELECT out FROM `{t}` WHERE in = {rec};")[0]["result"]
        except Exception:
            outs = []
        try:
            ins = rpc(f"SELECT in FROM `{t}` WHERE out = {rec};")[0]["result"]
        except Exception:
            ins = []
        for e in outs:
            hits.append(("out", t, str(e.get("out"))))
        for e in ins:
            hits.append(("in", t, str(e.get("in"))))
    for side, t, other in sorted(set(hits)):
        print(f"{side:>3} -[{t}]-> {other}")


def cmd_sql(sql: str):
    out(rpc(sql))


def cmd_neo(cypher: str):
    """Read-only Cypher pass-through to Neo4j (second backend, same canonical data)."""
    import os
    import re
    from neo4j import GraphDatabase
    pw = os.environ.get("NEO4J_PASS") or (Path(__file__).resolve().parent.parent / "runtime" / "neo4j.pass").read_text(encoding="utf-8").strip()
    drv = GraphDatabase.driver(os.environ.get("NEO4J_URI", "bolt://127.0.0.1:7687"),
                               auth=("neo4j", pw))
    # word-boundary match on the query with string literals removed: blocks formatted
    # writes ("SET\n x=1") that the old substring list let through, without
    # false-positiving on read-only literals like WHERE name CONTAINS 'remove'
    stripped = re.sub(r"'([^'\\]|\\.)*'|\"([^\"\\]|\\.)*\"", "", cypher.lower())
    if re.search(r"\b(create|merge|delete|detach|set|drop|remove)\b", stripped):
        sys.exit("ask.py neo is READ-ONLY (store is rebuilt from canonical files anyway)")
    with drv.session(database="neo4j") as s:
        recs = s.run(cypher)
        names = list(recs.keys()) or []
        rows = []
        for rec in recs:
            row = {}
            for k in names:
                v = rec[k]
                if isinstance(v, dict):        # node/relationship -> flatten id/props
                    row[k] = {kk: (str(vv)[:200]) for kk, vv in v.items()}
                else:
                    row[k] = v
            rows.append(row)
        print(json.dumps(rows, ensure_ascii=False, default=str)[:8000])
    drv.close()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    c = sys.argv[1]
    arg = sys.argv[2] if len(sys.argv) > 2 else ""
    cmds = {"stats": cmd_stats, "search": lambda: cmd_search(arg), "node": lambda: cmd_node(arg),
            "neighbors": lambda: cmd_neighbors(arg), "sql": lambda: cmd_sql(arg),
            "neo": lambda: cmd_neo(arg)}
    if c not in cmds:
        print(f"unknown command: {c}\n")
        print(__doc__)
        sys.exit(2)
    try:
        cmds[c]()
    except RuntimeError as e:
        sys.exit(f"error: {str(e)[:500]}")
