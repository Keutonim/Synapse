"""Live crash-recovery procedure (plan D5) + shared comparison helpers.

The live path NEVER writes canon: every rebuild_all.py invocation passes
--no-merge, and the tool asserts that the string merge_inbox.py never appears
in a child's stdout (rebuild_all.run() prints "$ <cmd>" per stage, so the
absence of that line is direct evidence that the merge leg did not execute).
It refuses to start (exit 2) when the canon digest cannot be computed and
aborts with exit 2 when canon_digest_before != canon_digest_after.

S-4 hardening: every child rebuild runs with the canon/store redirect variables
(KB_CANON_DIR, KB_DB, SURREAL_URL, NEO4J_URI, OLLAMA_URL) scrubbed from its
environment, and the procedure refuses to start when they are set in this
process - otherwise the in-process snapshots and the child rebuild could read
different canons while canon_digest still hashes ROOT/graph + ROOT/dossiers.
Every child environment is self-checked to carry the intended KB_FAILPOINT.

compare_snapshots() is pure and is reused by the autonomous tests; main() is
owner-gated WP11 work and is never invoked by the test suite.
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import snapshot as S

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

# D-2: (parent exit code, required marker, forbidden completion line)
FAILPOINT_EXPECTED = {
    "before-neo4j": (137, "FAILPOINT before-neo4j", "neo4j loaded nodes="),
    "neo4j-after-wipe": (1, "FAILPOINT neo4j-after-wipe", "neo4j loaded nodes="),
    "before-purge": (1, "FAILPOINT before-purge", "loaded nodes="),
}


def _digest(values):
    return hashlib.sha256("\n".join(values).encode("utf-8")).hexdigest()


def compare_snapshots(a, b):
    """Equality report between two snapshots. D-13: row_digests_eq (row minus
    embedding AND src_line) is the only digest used for A5 equality."""
    rep = {"counts": {}, "hash_set_digests": {}, "equal": {}}
    for section, fields in (("surreal", ("documents", "relations", "vectors")),
                            ("neo4j", ("nodes", "edges"))):
        for f in fields:
            va = (a.get(section) or {}).get(f)
            vb = (b.get(section) or {}).get(f)
            rep["counts"][f"{section}.{f}"] = [va, vb]
            rep["equal"][f"{section}.{f}"] = va == vb
    for section, f in (("surreal", "content_hashes"), ("neo4j", "content_hashes"),
                       ("surreal", "vector_shas"), ("surreal", "row_digests_eq"),
                       ("neo4j", "row_digests_eq")):
        va = (a.get(section) or {}).get(f) or []
        vb = (b.get(section) or {}).get(f) or []
        rep["hash_set_digests"][f"{section}.{f}"] = [_digest(va), _digest(vb)]
        rep["equal"][f"{section}.{f}"] = va == vb
    rep["canon_digest"] = [a.get("canon_digest"), b.get("canon_digest")]
    rep["equal"]["canon_digest"] = a.get("canon_digest") == b.get("canon_digest")
    rep["identical"] = all(rep["equal"].values())
    return rep


def _assert_no_merge(stdout):
    if "merge_inbox.py" in stdout:
        raise RuntimeError("merge leg executed: canon may have been rewritten")


# S-4: variables that would redirect the loaders or the stores while the canon
# digest still hashes ROOT/graph + ROOT/dossiers.
REDIRECT_ENV = ("KB_CANON_DIR", "KB_DB", "SURREAL_URL", "NEO4J_URI", "OLLAMA_URL")


def dirty_redirect_env(environ=None):
    """Redirect variables present in `environ` (default: this process)."""
    env = os.environ if environ is None else environ
    return [k for k in REDIRECT_ENV if env.get(k)]


def _child_env(env_extra=None):
    """Child environment: redirects scrubbed, env_extra applied, self-checked.

    W9 defect: this environment used to be built and then never passed to
    subprocess.run(), so KB_FAILPOINT never reached rebuild_all.py and the
    crash run completed normally. The self-check makes any future regression
    fail here instead of surfacing as a silent pass in a live run.
    """
    env = {k: v for k, v in os.environ.items() if k not in REDIRECT_ENV}
    env.update(env_extra or {})
    lost = [k for k in (env_extra or {}) if k not in env]
    if lost:
        raise RuntimeError(f"child environment lost {lost}")
    return env


def _rebuild(skip_embed=True, env_extra=None):
    cmd = [sys.executable, "rebuild_all.py", "--no-merge"]
    if skip_embed:
        cmd.append("--skip-embed")
    env = _child_env(env_extra)
    r = subprocess.run(cmd, cwd=str(HERE), capture_output=True, text=True,
                       encoding="utf-8", env=env)
    _assert_no_merge(r.stdout)
    return r.returncode, r.stdout, r.stderr


def _take(path):
    rc = S.main(["--out", str(path)])
    if rc != 0:
        raise RuntimeError(f"snapshot failed (rc={rc}) for {path}")
    return json.loads(Path(path).read_text(encoding="utf-8"))


def run_procedure(evidence, skip_embed=True,
                  failpoints=("before-neo4j", "neo4j-after-wipe")):
    dirty = dirty_redirect_env()
    if dirty:
        print(f"crash_recovery: refusing to start, redirect variables set: {dirty}",
              file=sys.stderr)
        return 2
    ev = Path(evidence)
    ev.parent.mkdir(parents=True, exist_ok=True)
    try:
        digest_before = S.canon_digest(ROOT)
    except Exception as ex:
        print(f"crash_recovery: cannot compute canon_digest: {ex}", file=sys.stderr)
        return 2

    snaps = {"pre": _take(ev.parent / "crash-0-pre.json")}
    rc, out, err = _rebuild(skip_embed=skip_embed)
    if rc:
        print(err[-1500:], file=sys.stderr)
        return 2
    snaps["clean"] = _take(ev.parent / "crash-clean.json")

    observed = {}
    for fp in failpoints:
        rc, out, err = _rebuild(skip_embed=skip_embed, env_extra={"KB_FAILPOINT": fp})
        want_rc, marker, forbidden = FAILPOINT_EXPECTED[fp]
        # D5 / D-2: the expected parent exit code is asserted explicitly, so a
        # failpoint that does not fire is an error and never a silent pass.
        observed[fp] = {"expected_exit": want_rc, "parent_exit": rc,
                        "marker_present": marker in out,
                        "completion_absent": forbidden not in out}
        observed[fp]["met"] = (rc == want_rc and marker in out
                                and forbidden not in out)
        if not observed[fp]["met"]:
            print(f"crash_recovery: failpoint {fp} observable pair not met "
                  f"(expected exit {want_rc}, got {rc})", file=sys.stderr)
            return 2
        snaps[f"crashed_{fp}"] = _take(ev.parent / f"crash-{fp}.json")

    rc, out, err = _rebuild(skip_embed=skip_embed)
    if rc:
        print(err[-1500:], file=sys.stderr)
        return 2
    snaps["recovered"] = _take(ev.parent / "crash-recovered.json")
    snaps["post"] = _take(ev.parent / "crash-6-post.json")

    digest_after = S.canon_digest(ROOT)
    if digest_after != digest_before:
        (ev.parent / "R8-CANON-CHANGED.txt").write_text(
            f"canon digest changed\nbefore={digest_before}\nafter={digest_after}\n",
            encoding="utf-8")
        print("crash_recovery: canon digest changed - R8 violated", file=sys.stderr)
        return 2

    cmp = compare_snapshots(snaps["clean"], snaps["recovered"])
    payload = {
        "clean": {k: v for k, v in snaps["clean"].items() if k != "taken_at"},
        "crashed_between": snaps.get("crashed_before-neo4j"),
        "crashed_in_neo4j": snaps.get("crashed_neo4j-after-wipe"),
        "recovered": {k: v for k, v in snaps["recovered"].items() if k != "taken_at"},
        "comparison": cmp,
        "observed_failpoints": observed,
        "canon_digest_before": digest_before,
        "canon_digest_after": digest_after,
        "vector_leg": "autonomous-only",
        "evidence_level": "live (owner stack)",
        "verdict": "identical" if cmp["identical"] else "different",
        "taken_at": datetime.now(timezone.utc).isoformat(),
    }
    ev.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
                  encoding="utf-8")
    return 0 if cmp["identical"] else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="Live crash-recovery procedure (WP11)")
    ap.add_argument("--evidence", required=True)
    ap.add_argument("--skip-embed", action="store_true", default=True)
    ap.add_argument("--with-embed", dest="skip_embed", action="store_false")
    ap.add_argument("--failpoints", default="before-neo4j,neo4j-after-wipe")
    args = ap.parse_args(argv)
    try:
        return run_procedure(args.evidence, skip_embed=args.skip_embed,
                             failpoints=[f for f in args.failpoints.split(",") if f])
    except Exception as ex:
        print(f"crash_recovery error: {ex}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
