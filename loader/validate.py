"""Accuracy gates for the canonical graph files. Run BEFORE load_graph.py.

Checks:
 1. Schema: unique ids, allowed labels/types, evidence present (non-inferred),
    edge endpoints resolve to existing nodes.
 2. Secret scan: deny-list of known credential literals + heuristics
    (assignments password=..., long base64/hex tokens). Any hit = FAIL.
 3. ID namespace: every id has a `kind:` prefix from the allowed set.
"""
import json
import os
import re
import sys
from pathlib import Path
from collections import Counter

ROOT = Path(__file__).resolve().parent.parent
# KB_CANON_DIR (D9): the gate must read the same canon root as the loaders.
_CANON = os.environ.get("KB_CANON_DIR")
NODES = (Path(_CANON) / "nodes") if _CANON else ROOT / "graph" / "nodes"
EDLES = (Path(_CANON) / "edges") if _CANON else ROOT / "graph" / "edges"

ALLOWED_LABELS = {
    "Project", "Server", "Component", "Tech", "Pattern",
    "Dossier", "Finding", "Asset", "Runbook",
}
# The 12 relationship types documented in ONTOLOGY.md (canon uses exactly these)
ALLOWED_TYPES = {
    "HAS_COMPONENT", "USES", "DEPLOYED_ON", "IMPLEMENTED_BY", "DOCUMENTED_IN",
    "DISCOVERED_IN", "SOLVES", "PROTECTED_BY", "DEPENDS_ON", "RELATED_TO",
    "SUPERSEDES", "PART_OF",
}
ALLOWED_PREFIX = {"proj", "srv", "comp", "tech", "pat", "dos", "find", "asset",
                  "rb", "domain"}

# Literal secrets that must never appear anywhere in the graph files.
# Deny-list lives OUTSIDE the repo (gitignored runtime/secret-deny.txt, one literal per line)
# so the validator itself never commits real credential values.
def _load_deny():
    f = ROOT / "runtime" / "secret-deny.txt"
    if not f.exists():
        print(f"WARN: {f} missing — literal deny-list not applied (heuristics still run)")
        return []
    return [ln.strip() for ln in f.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.startswith("#")]

SECRET_DENY = _load_deny()
SECRET_RE_STRICT = [  # applied only to non-path-like strings (no '/' or '.')
    re.compile(r"AKIA[0-9A-Z]{16}"),
]
# long opaque tokens, but only when they actually look random: mixed case+class
TOKEN_LIKE = re.compile(r"[A-Za-z0-9=_+/]{28,}={0,3}")


def looks_random(tok: str) -> bool:
    return (any(c.isupper() for c in tok) and any(c.islower() for c in tok)
            and any(c.isdigit() for c in tok) or
            any(c in tok for c in "+/=") and sum(c.isalnum() for c in tok) > len(tok) * 0.6)
SECRET_RE_ANY = [  # applied to all strings
    re.compile(r"(password|passwd|secret|api[_-]?key|access[_-]?token|private[_-]?key)\s*[:=]\s*['\"\w]{6,}", re.I),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY"),
]

problems = []


def walk_strings(obj, path, fn):
    if isinstance(obj, str):
        fn(obj, path)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            walk_strings(v, f"{path}.{k}", fn)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            walk_strings(v, f"{path}[{i}]", fn)


def scan_secret(s, path):
    for lit in SECRET_DENY:
        if lit in s:
            problems.append(f"SECRET LITERAL in {path}")
    for rx in SECRET_RE_ANY:
        if rx.search(s):
            problems.append(f"SECRET PATTERN in {path}: {rx.pattern[:30]}...")
    if "/" not in s and "." not in s:  # path-like strings can't hold opaque tokens in our data
        for rx in SECRET_RE_STRICT:
            if rx.search(s):
                problems.append(f"TOKEN in {path}: {s[:60]}...")
        if " " not in s and any(TOKEN_LIKE.fullmatch(seg) and looks_random(seg)
                                for seg in re.split(r"[,;:()]", s) if seg):
            problems.append(f"TOKEN-LIKE in {path}: {s[:60]}...")


def check_node(o, fname):
    nid = o.get("id", "")
    if ":" not in nid or nid.split(":")[0] not in ALLOWED_PREFIX:
        problems.append(f"{fname}:{nid}: bad id namespace")
    labels = o.get("labels", [])
    if not labels or not set(labels) <= ALLOWED_LABELS:
        problems.append(f"{fname}:{nid}: bad labels {labels}")
    if o.get("confidence") not in {"verified", "documented", "inferred"}:
        problems.append(f"{fname}:{nid}: missing/bad confidence")
    if not o.get("evidence") and o.get("confidence") != "inferred":
        problems.append(f"{fname}:{nid}: missing evidence")
    walk_strings(o, nid, scan_secret)


def active_files(d: Path):
    collected = d / "collected.jsonl"
    if collected.exists():
        return [collected]
    return sorted(p for p in d.glob("*.jsonl") if p.name != "core.jsonl")


def main():
    ids = set()
    dups = Counter()
    for f in active_files(NODES):
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("//"):
                continue
            o = json.loads(line)
            dups[o["id"]] += 1
            ids.add(o["id"])
            check_node(o, f.name)
    for nid, c in dups.items():
        if c > 1:
            problems.append(f"duplicate node id {nid} x{c}")
    for f in active_files(EDLES):
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("//"):
                continue
            o = json.loads(line)
            tag = f"{f.name}: {o.get('src')}-{o.get('type')}->{o.get('dst')}"
            if o.get("type") not in ALLOWED_TYPES:
                problems.append(f"{f.name}: bad edge type {o.get('type')}")
            if o.get("confidence") not in {"verified", "documented", "inferred"}:
                problems.append(f"{tag}: missing/bad confidence")
            if not o.get("evidence") and o.get("confidence") != "inferred":
                problems.append(f"{tag}: missing evidence")
            if o["src"] not in ids:
                problems.append(f"{f.name}: edge src missing {o['src']}")
            if o["dst"] not in ids:
                problems.append(f"{f.name}: edge dst missing {o['dst']}")
            walk_strings(o, f"{o['src']}-{o['type']}->{o['dst']}", scan_secret)
    print(f"nodes={len(ids)} problems={len(problems)}")
    for p in problems[:80]:
        print("  !", p)
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
