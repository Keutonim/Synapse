"""Regression tests for the W9 defect: crash_recovery._rebuild() environment.

W9 live run: the before-neo4j "crash" rebuild returned rc=0 instead of the D-2
parent exit code 137, because _rebuild() built the child environment and never
passed it to subprocess.run() - KB_FAILPOINT never reached rebuild_all.py.

The autonomous suite cannot catch it: it drives the same failpoints in-process
(failpoints.failpoint(..., on_hit=raise)) and its sandbox wiring test passes
env= itself. These tests exercise the SUBPROCESS env path of _rebuild().

They also pin the S-4 hardening (the child must not inherit canon/store
redirect variables) and the plan D5 per-failpoint observable table, so a
failpoint that does not fire is an error and never a silent pass.
"""
import os
from pathlib import Path

import pytest

import crash_recovery as CR

LOADER = Path(__file__).resolve().parents[1]

# plan D5 / D-2: (parent exit code, required marker, forbidden completion line)
D5 = {
    "before-neo4j": (137, "FAILPOINT before-neo4j", "neo4j loaded nodes="),
    "neo4j-after-wipe": (1, "FAILPOINT neo4j-after-wipe", "neo4j loaded nodes="),
    "before-purge": (1, "FAILPOINT before-purge", "loaded nodes="),
}
REDIRECT = ("KB_CANON_DIR", "KB_DB", "SURREAL_URL", "NEO4J_URI", "OLLAMA_URL")

STUB = (
    "import os, sys\n"
    "sys.path.insert(0, os.environ['STUB_FAILPOINTS_DIR'])\n"
    "from failpoints import failpoint\n"
    "print('NO-MERGE: canon untouched', flush=True)\n"
    "print('ENV ' + repr({k: os.environ.get(k) for k in "
    "('KB_CANON_DIR', 'KB_DB', 'SURREAL_URL', 'NEO4J_URI', 'OLLAMA_URL', 'KB_FAILPOINT')}), flush=True)\n"
    "failpoint('before-neo4j')\n"
    "print('neo4j loaded nodes=1 edges=1 skipped=0', flush=True)\n"
)


def _sandbox(tmp_path):
    sandbox = tmp_path / "loader"
    sandbox.mkdir(parents=True)
    (sandbox / "rebuild_all.py").write_text(STUB, encoding="utf-8")
    return sandbox


def _env_line(out):
    for line in out.splitlines():
        if line.startswith("ENV "):
            return line[4:]
    return ""


def test_rebuild_passes_the_failpoint_env_to_the_child(tmp_path, monkeypatch):
    """RED without the fix: rc=0 and the completion line present."""
    monkeypatch.setattr(CR, "HERE", _sandbox(tmp_path))
    monkeypatch.setenv("STUB_FAILPOINTS_DIR", str(LOADER))
    rc, out, err = CR._rebuild(skip_embed=True,
                               env_extra={"KB_FAILPOINT": "before-neo4j"})
    want_rc, marker, forbidden = D5["before-neo4j"]
    assert rc == want_rc, f"failpoint did not fire (rc={rc}, out={out!r}, err={err!r})"
    assert marker in out
    assert forbidden not in out


def test_rebuild_without_a_failpoint_still_completes(tmp_path, monkeypatch):
    monkeypatch.setattr(CR, "HERE", _sandbox(tmp_path))
    monkeypatch.setenv("STUB_FAILPOINTS_DIR", str(LOADER))
    rc, out, _err = CR._rebuild(skip_embed=True)
    assert rc == 0
    assert "neo4j loaded nodes=" in out


def test_rebuild_scrubs_the_redirect_variables(tmp_path, monkeypatch):
    """S-4: the child must not inherit canon/store redirects; KB_FAILPOINT must arrive."""
    monkeypatch.setattr(CR, "HERE", _sandbox(tmp_path))
    monkeypatch.setenv("STUB_FAILPOINTS_DIR", str(LOADER))
    monkeypatch.setenv("KB_CANON_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("KB_DB", "kg_hijack")
    monkeypatch.setenv("SURREAL_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("NEO4J_URI", "bolt://127.0.0.1:1")
    monkeypatch.setenv("OLLAMA_URL", "http://127.0.0.1:1")
    rc, out, err = CR._rebuild(skip_embed=True,
                               env_extra={"KB_FAILPOINT": "before-neo4j"})
    env_seen = _env_line(out)
    assert rc == 137, f"failpoint did not fire (rc={rc}, out={out!r}, err={err!r})"
    for var in REDIRECT:
        assert f"'{var}': None" in env_seen, f"{var} leaked into the child: {env_seen}"
    assert "'KB_FAILPOINT': 'before-neo4j'" in env_seen


def test_failpoint_expected_table_matches_plan_d5():
    assert CR.FAILPOINT_EXPECTED == D5


def test_run_procedure_refuses_when_a_redirect_variable_is_set(monkeypatch, tmp_path):
    """Fail-closed: a redirect variable would make the canon digest vacuous (S-4).

    The guard must exist AND must refuse before any store is contacted: the
    assertion on the attribute keeps this test from ever driving a live rebuild
    against a tree that lacks the guard.
    """
    assert hasattr(CR, "dirty_redirect_env"), "S-4 refusal guard is missing"
    monkeypatch.setenv("KB_DB", "kg_hijack")
    rc = CR.run_procedure(tmp_path / "A5.json")
    assert rc == 2
