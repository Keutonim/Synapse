"""Merge collector outputs (inbox/*/graph/*.jsonl) into canonical graph/ files.

Normalizes schema drift:
  nodes:  {"label":X} / flat prop keys  ->  {"labels":[X],"props":{...}}
  edges:  {"s":a,"t":b,"r":T} / {"from","to","type"}  ->  {"src","dst","type"}
Aliases:   optional id alias map (see ALIASES; ships empty, add your own)
Dedupe:    same id across files -> props merged (canonical/core wins on conflict),
           evidence union, confidence max(verified>documented>inferred).
Seeds:     existing canon (core.jsonl then collected.jsonl, core wins on conflict)
           is the merge BASE — a merge is incremental (canon ∪ inbox), never a
           replacement. Edges seed from collected.jsonl and dedupe by (src,type,dst).
Writes graph/nodes/collected.jsonl + graph/edges/collected.jsonl (timestamped
copies of the previous files go to runtime/merge-backup/),
plus MERGE-REPORT.md with every rewrite applied.
"""
import json
import shutil
import sys
import time
from pathlib import Path
from collections import Counter

ROOT = Path(__file__).resolve().parent.parent
INBOX = ROOT / "inbox"
NODE_RES = ["id", "labels", "label", "confidence", "evidence", "props", "search_txt"]
EDGE_KEYS = {"s": "src", "from": "src", "src": "src",
             "t": "dst", "to": "dst", "dst": "dst",
             "r": "type", "type": "type"}
# Optional id alias map applied by canon_id(): {"old-id": "new-id", ...}.
# Ships empty — fill with your own legacy->canonical id rewrites if needed.
ALIASES = {}
CONF_RANK = {"verified": 3, "documented": 2, "inferred": 1}
report = []


def canon_id(i):
    if i.startswith("ast:"):
        i = "asset:" + i[4:]
    for old in ("runbook:", "dossier:", "doc:"):
        if i.startswith(old):
            return ("rb:" if old == "runbook:" else "dos:") + i[len(old):]
    return ALIASES.get(i, i)


# Optional evidence-path rewriter: maps inbox/<agent>/dossiers/ -> dossiers/<area>/
# per agent folder. Ships empty — add your own {"agent-folder": "area"} pairs.
DOSSIER_AREA = {}


def canon_dossier_path(s):
    if not isinstance(s, str):
        return s
    for agent, area in DOSSIER_AREA.items():
        s = s.replace(f"inbox/{agent}/dossiers/", f"dossiers/{area}/")
        s = s.replace(f"inbox\\{agent}\\dossiers\\", f"dossiers\\{area}\\")
    return s


def rewrite_paths(obj):
    if isinstance(obj, str):
        return canon_dossier_path(obj)
    if isinstance(obj, dict):
        return {k: rewrite_paths(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [rewrite_paths(v) for v in obj]
    return obj


def norm_node(o, src):
    if o.get("id", "").startswith("site:"):
        o["id"] = "asset:" + o["id"][5:]
        report.append(f"{src}: id rewrite site: -> asset:")
    o["id"] = canon_id(o["id"])
    if "label" in o:
        o["labels"] = [o.pop("label")]
    props = o.pop("props", {})
    if not isinstance(props, dict):
        props = {}
    for k in list(o.keys()):
        if k not in ("id", "labels", "confidence", "evidence"):
            props[k] = o.pop(k)
    o["props"] = props
    o.setdefault("evidence", [])
    o.setdefault("confidence", "documented")
    return rewrite_paths(o)


def norm_edge(o, src):
    e = {"src": canon_id(o.get("s") or o.get("from") or o.get("src") or ""),
         "dst": canon_id(o.get("t") or o.get("to") or o.get("dst") or ""),
         "type": o.get("r") or o.get("type")}
    for old in list(e):
        if e[old] and e[old].startswith("site:"):
            e[old] = "asset:" + e[old][5:]
    if not e.get("type"):
        report.append(f"{src}: edge without type {e['src']}->{e['dst']} dropped"); return None
    for k in ("props", "evidence", "confidence"):
        if k in o:
            e[k] = o[k]
    if e.get("confidence") not in ("verified", "documented", "inferred"):
        e["confidence"] = "documented"  # validate.py requires confidence on every edge
    return rewrite_paths(e)


def read_jsonl_lines(f: Path):
    for ln, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if line:
            yield ln, line


def main():
    nodes_by_id, edges_list = {}, []
    # seed with existing canon so a merge is incremental (canon ∪ inbox), never a
    # replacement: hand-written core.jsonl first (wins on conflict, as before),
    # then collected.jsonl. Without this seed a merge would overwrite collected.jsonl
    # with the inbox-only set and the next rebuild would purge both stores.
    node_seeds = [ROOT / "graph" / "nodes" / "core.jsonl",
                  ROOT / "graph" / "nodes" / "collected.jsonl"]
    if not any(f.exists() for f in node_seeds):
        sys.exit("merge_inbox: no canon seed (neither graph/nodes/core.jsonl nor "
                 "collected.jsonl exists) — refusing to write an inbox-only graph")
    for f in node_seeds:
        if not f.exists():
            continue
        for _, line in read_jsonl_lines(f):
            o = norm_node(json.loads(line), "canon:" + f.name)
            nodes_by_id.setdefault(o["id"], o)
    seed_node_count = len(nodes_by_id)
    # seed edges from canon too (the edge path used to be inbox-only -> re-merge
    # would have dropped every existing edge); dedupe by (src,type,dst)
    edge_seen = set()
    edge_seed = ROOT / "graph" / "edges" / "collected.jsonl"
    if edge_seed.exists():
        for _, line in read_jsonl_lines(edge_seed):
            o = norm_edge(json.loads(line), "canon:" + edge_seed.name)
            if not o:
                continue
            k = (o["src"], o["type"], o["dst"])
            if k not in edge_seen:
                edge_seen.add(k)
                edges_list.append(o)
    agent_files = sorted(INBOX.glob("*/graph/nodes.jsonl")) + sorted(INBOX.glob("*/graph/nodes/*.jsonl"))
    for f in agent_files:
        agent = f.parts[-3]
        for ln, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                o = norm_node(json.loads(line), agent)
            except Exception as ex:
                report.append(f"{agent}:{ln}: BAD JSON {ex}"); continue
            if o["id"] in nodes_by_id:  # merge
                w = nodes_by_id[o["id"]]
                wp, op = w["props"], o["props"]
                for k, v in op.items():
                    wp.setdefault(k, v)
                merged_ev = (w.get("evidence") or []) + (o.get("evidence") or [])
                seen_ev, uniq_ev = set(), []
                for e in merged_ev:  # idempotent re-merge: an inbox folder left in
                    k = json.dumps(e, ensure_ascii=False, sort_keys=True)  # place must not
                    if k not in seen_ev:  # duplicate evidence entries in canon
                        seen_ev.add(k); uniq_ev.append(e)
                w["evidence"] = uniq_ev
                w["labels"] = sorted(set(w["labels"]) | set(o["labels"]))
                if CONF_RANK.get(o["confidence"], 0) > CONF_RANK.get(w["confidence"], 0):
                    w["confidence"] = o["confidence"]
                report.append(f"{agent}:{ln}: DUP {o['id']} merged into earlier (props kept from first)")
            else:
                nodes_by_id[o["id"]] = o
    for f in sorted(INBOX.glob("*/graph/edges.jsonl")) + sorted(INBOX.glob("*/graph/edges/*.jsonl")):
        agent = f.parts[-3]
        for ln, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                o = norm_edge(json.loads(line), agent)
            except Exception as ex:
                report.append(f"{agent}:{ln}: BAD JSON {ex}"); continue
            if o and o["src"] in nodes_by_id and o["dst"] in nodes_by_id:
                k = (o["src"], o["type"], o["dst"])
                if k not in edge_seen:
                    edge_seen.add(k)
                    edges_list.append(o)
            elif o:
                report.append(f"{agent}:{ln}: DANGLING {o['src']}-[{o['type']}]->{o['dst']} kept for review")
                k = (o["src"], o["type"], o["dst"])
                if k not in edge_seen:
                    edge_seen.add(k)
                    edges_list.append(o)
    # belt-and-suspenders, unreachable by construction (seeded ids are never removed,
    # merges only add): a merge must never shrink canon (would purge both stores)
    if len(nodes_by_id) < seed_node_count:
        sys.exit(f"merge_inbox: merged nodes {len(nodes_by_id)} < canon seed "
                 f"{seed_node_count} — aborting, collected.jsonl NOT written")
    out = ROOT / "graph" / "nodes" / "collected.jsonl"
    edges_out = ROOT / "graph" / "edges" / "collected.jsonl"
    # safety backup of current canon before overwrite (runtime/ is local state, not
    # canon); parent-dir prefix keeps the two backups distinct — both source files
    # are named collected.jsonl, a bare name would collide and drop the nodes backup
    ts = time.strftime("%Y%m%d-%H%M%S")
    bdir = ROOT / "runtime" / "merge-backup"
    bdir.mkdir(parents=True, exist_ok=True)
    for prev in (out, edges_out):
        if prev.exists():
            shutil.copy2(prev, bdir / f"{prev.parent.name}-{prev.name}.{ts}")
    out.write_text("\n".join(json.dumps(v, ensure_ascii=False) for _, v in
                             sorted(nodes_by_id.items(), key=lambda x: x[0])) + "\n", encoding="utf-8")
    edges_out.write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in edges_list) + "\n", encoding="utf-8")
    lc = Counter()
    for v in nodes_by_id.values():
        lc[v["labels"][0]] += 1
    with open(ROOT / "graph" / "MERGE-REPORT.md", "w", encoding="utf-8") as f:
        f.write("# Merge report\n\nnodes=%d edges=%d\n\n## by label\n" % (len(nodes_by_id), len(edges_list)))
        for k, c in lc.most_common():
            f.write(f"- {k}: {c}\n")
        f.write("\n## rewrites/notes\n```\n" + "\n".join(report) + "\n```\n")
    print(f"merged nodes={len(nodes_by_id)} edges={len(edges_list)} notes={len(report)}")


if __name__ == "__main__":
    main()
