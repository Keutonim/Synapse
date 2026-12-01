"""One-shot rebuild of BOTH derived stores from canonical JSONL.

Order: merge latest inbox (only when inbox/*/graph/*.jsonl has collector output)
       -> validate gate -> Surreal load (primary search) -> embed delta (unless
       --skip-embed) -> Neo4j load (graph/traversal).
Assumes both servers up: tools/surreal.ps1 start; tools/neo4j.ps1 start.
Usage: uv run python rebuild_all.py [--skip-embed]
"""
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
_pw = ROOT / "runtime" / "surreal.pass"
if _pw.exists():
    os.environ.setdefault("SURREAL_PASS", _pw.read_text().strip())


def run(cmd, cwd=None, env_note=None):
    print(f"$ {' '.join(map(str, cmd))}")
    r = subprocess.run(cmd, cwd=cwd or HERE, capture_output=True, text=True, encoding="utf-8")
    if r.stdout.strip():
        print(r.stdout.strip())
    if r.returncode:
        print(r.stderr[-1500:])
        sys.exit(f"FAILED: {cmd}")
    return r.stdout


# merge inbox if there are new collector outputs
import glob
if glob.glob(str(ROOT / "inbox" / "*" / "graph" / "*.jsonl")):
    run([sys.executable, str(ROOT / "tools" / "merge_inbox.py")], cwd=ROOT)

run([sys.executable, "validate.py"])
run([sys.executable, "load_graph.py"])
if "--skip-embed" not in sys.argv:
    run([sys.executable, "embed.py"])
run([sys.executable, "load_neo4j.py"])
print("rebuild complete: surreal=primary-search neo4j=graph")
