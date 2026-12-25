"""One-shot rebuild of BOTH derived stores from canonical JSONL.

Order: merge latest inbox (only when inbox/*/graph/*.jsonl has collector output)
       -> validate gate -> Surreal load (primary search) -> embed delta (unless
       --skip-embed) -> Neo4j load (graph/traversal).
Assumes both servers up: tools/surreal.ps1 start; tools/neo4j.ps1 start.
Usage: uv run python rebuild_all.py [--skip-embed] [--no-merge] [--failpoint NAME]

--no-merge (D-1) skips the tools/merge_inbox.py leg entirely, so a rebuild can
never rewrite canon; the default behaviour is unchanged. --failpoint NAME is
equivalent to KB_FAILPOINT=NAME and prints a banner before the run. Both follow
the existing argv-membership style - there is no argument parser, and --help
still runs the whole pipeline (documented hazard in skills/graph/SKILL.md).
"""
import glob
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
_pw = ROOT / "runtime" / "surreal.pass"
if _pw.exists():
    os.environ.setdefault("SURREAL_PASS", _pw.read_text().strip())

from failpoints import failpoint  # noqa: E402


def _flag_value(flag):
    """Value that follows an argv flag (membership style, never argparse)."""
    argv = sys.argv
    if flag in argv:
        i = argv.index(flag)
        if i + 1 < len(argv):
            return argv[i + 1]
    return None


def run(cmd, cwd=None, env_note=None):
    print(f"$ {' '.join(map(str, cmd))}", flush=True)
    r = subprocess.run(cmd, cwd=cwd or HERE, capture_output=True, text=True, encoding="utf-8")
    if r.stdout.strip():
        print(r.stdout.strip(), flush=True)
    if r.returncode:
        print(r.stderr[-1500:], flush=True)
        sys.exit(f"FAILED: {cmd}")
    return r.stdout


_fp = _flag_value("--failpoint")
if _fp:
    os.environ["KB_FAILPOINT"] = _fp
    print(f"FAILPOINT ARMED: {_fp}", flush=True)

# merge inbox if there are new collector outputs
_matched = glob.glob(str(ROOT / "inbox" / "*" / "graph" / "*.jsonl"))
if "--no-merge" in sys.argv:
    print(f"NO-MERGE: canon untouched (inbox glob matched {len(_matched)} files, "
          f"merge skipped)", flush=True)
elif _matched:
    run([sys.executable, str(ROOT / "tools" / "merge_inbox.py")], cwd=ROOT)

run([sys.executable, "validate.py"])
run([sys.executable, "load_graph.py"])
if "--skip-embed" not in sys.argv:
    run([sys.executable, "embed.py"])
# the failpoint must be observable: flush what the parent already printed,
# because the default abort is os._exit(137) (no flush, no atexit)
sys.stdout.flush()
failpoint("before-neo4j")
run([sys.executable, "load_neo4j.py"])
print("rebuild complete: surreal=primary-search neo4j=graph")
