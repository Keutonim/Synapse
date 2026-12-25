"""WP7 autonomous crash-recovery tests (plan D5, D-1, D-2, D-3, D-5, D-7, D-13).

Everything runs in-process against the stateful fakes and a throw-away sandbox:
no live store, no owner canon, no merge_inbox execution. The live procedure
(crash_recovery.py main) is WP11 work and is never invoked here.
"""
import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

import failpoints
import load_graph as LG
import load_neo4j as LN
import snapshot as S
from crash_recovery import compare_snapshots
from fakes_stateful import FakeDriver, FakeSurreal, fake_embed_stage

LOADER = Path(__file__).resolve().parents[1]
CANON_V1 = LOADER / "tests" / "fixtures" / "canon_v1"
CANON_V2 = LOADER / "tests" / "fixtures" / "canon_v2"
MODEL = "fake-embed-v1"
STORE_DOWN_HINT = "tools/start-all.ps1 start (Windows) | tools/start-all.sh (Linux)"


def _raise_crash():
    raise failpoints.CrashInjected("before-neo4j")


def _install(monkeypatch, canon_dir, fs, fd):
    monkeypatch.setenv("KB_CANON_DIR", str(canon_dir))
    monkeypatch.setenv("NEO4J_PASS", "fake-pass")
    monkeypatch.setattr(LG, "rpc", fs.rpc)
    monkeypatch.setattr(LG, "rpc_batch", fs.rpc_batch)
    import neo4j
    monkeypatch.setattr(neo4j.GraphDatabase, "driver", lambda uri, auth=None: fd)


def _keyed_digests(fs):
    """Equality digests (row minus embedding and src_line) keyed by record."""
    out = {}
    for table, rows in fs.tables.items():
        for rec, row in rows.items():
            out[f"{table}:{row.get('key', rec)}"] = S.row_digest(
                row, exclude=("embedding", "src_line"))
    return out


def _scenario(monkeypatch, merge_mode):
    """v1 -> crash before the Neo4j leg -> recovery, plus a clean v2 baseline."""
    fs, fd = FakeSurreal(merge_mode=merge_mode), FakeDriver()
    _install(monkeypatch, CANON_V1, fs, fd)
    LG.main()
    LN.main()
    fake_embed_stage(fs, MODEL)                       # 1. v1 fully loaded
    monkeypatch.setenv("KB_CANON_DIR", str(CANON_V2))
    LG.main()
    fake_embed_stage(fs, MODEL)                       # 2. Surreal written for v2
    monkeypatch.setenv("KB_FAILPOINT", "before-neo4j")
    with pytest.raises(failpoints.CrashInjected):
        failpoints.failpoint("before-neo4j", on_hit=_raise_crash)   # Neo4j leg never runs
    monkeypatch.delenv("KB_FAILPOINT", raising=False)
    crashed = S.build_snapshot(client=fs, driver=fd)   # 3. crashed state
    LG.main()
    LN.main()
    fake_embed_stage(fs, MODEL)                       # 4. recovery
    recovered = S.build_snapshot(client=fs, driver=fd)
    fs_rec = fs

    fs2, fd2 = FakeSurreal(merge_mode=merge_mode), FakeDriver()
    _install(monkeypatch, CANON_V2, fs2, fd2)
    LG.main()
    LN.main()
    fake_embed_stage(fs2, MODEL)                      # clean v2 baseline
    clean = S.build_snapshot(client=fs2, driver=fd2)
    return {"crashed": crashed, "recovered": recovered, "clean": clean,
            "fs_recovered": fs_rec, "fs_clean": fs2}


# ------------------------------------------------------------------ autonomous

def test_crash_recovery_converges_under_replace(monkeypatch):
    sc = _scenario(monkeypatch, "replace")
    crashed, recovered, clean = sc["crashed"], sc["recovered"], sc["clean"]

    # 3. the post-crash divergence: Surreal already v2, Neo4j still v1
    assert crashed["surreal"]["documents"] == clean["surreal"]["documents"]
    assert crashed["surreal"]["relations"] == clean["surreal"]["relations"]
    assert crashed["neo4j"]["nodes"] == 3 and crashed["neo4j"]["edges"] == 3
    assert crashed["surreal"]["content_hashes"] != crashed["neo4j"]["content_hashes"]

    # 6. recovered == clean
    cmp = compare_snapshots(recovered, clean)
    assert cmp["identical"] is True, cmp["equal"]
    assert recovered["surreal"]["documents"] == clean["surreal"]["documents"]
    assert recovered["surreal"]["relations"] == clean["surreal"]["relations"]
    assert recovered["neo4j"]["nodes"] == clean["neo4j"]["nodes"]
    assert recovered["neo4j"]["edges"] == clean["neo4j"]["edges"]
    assert recovered["surreal"]["content_hashes"] == clean["surreal"]["content_hashes"]
    assert recovered["neo4j"]["content_hashes"] == clean["neo4j"]["content_hashes"]
    assert recovered["surreal"]["vector_shas"] == clean["surreal"]["vector_shas"]
    assert recovered["surreal"]["row_digests_eq"] == clean["surreal"]["row_digests_eq"]
    assert len(clean["surreal"]["vector_shas"]) > 0        # not vacuous
    assert crashed["canon_digest"] == recovered["canon_digest"] == clean["canon_digest"]


def test_crash_recovery_divergence_is_detected_under_deep(monkeypatch):
    """D-7: under deep-merge semantics the residue must be DETECTED and
    localised to the one record whose prop v2 removed."""
    sc = _scenario(monkeypatch, "deep")
    rec_rows = _keyed_digests(sc["fs_recovered"])
    clean_rows = _keyed_digests(sc["fs_clean"])
    diff = sorted(k for k in set(rec_rows) | set(clean_rows)
                  if rec_rows.get(k) != clean_rows.get(k))
    assert diff == ["project:proj:fixture-c"]
    cmp = compare_snapshots(sc["recovered"], sc["clean"])
    assert cmp["identical"] is False
    assert cmp["equal"]["surreal.row_digests_eq"] is False


# ------------------------------------------------------------------ mechanism

def test_failpoint_default_abort_exits_137():
    env = dict(os.environ)
    env["KB_FAILPOINT"] = "x"
    r = subprocess.run(
        [sys.executable, "-c", "import failpoints; failpoints.failpoint('x')"],
        cwd=str(LOADER), env=env, capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 137
    assert r.stdout.strip() == "FAILPOINT x"


# ------------------------------------------------------------------ D-3 wiring

def _run(cmd, cwd, env):
    return subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True,
                          text=True, encoding="utf-8")


def test_rebuild_all_failpoint_wiring(tmp_path):
    src = LOADER / "rebuild_all.py"
    sandbox = tmp_path / "loader"
    sandbox.mkdir(parents=True)
    copy = sandbox / "rebuild_all.py"
    copy.write_bytes(src.read_bytes())
    assert hashlib.sha256(copy.read_bytes()).hexdigest() == \
        hashlib.sha256(src.read_bytes()).hexdigest()
    for name in ("validate.py", "load_graph.py", "embed.py", "load_neo4j.py"):
        (sandbox / name).write_text(f"print('STAGE {name[:-3]}', flush=True)\n",
                                    encoding="utf-8")
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "merge_inbox.py").write_text("print('STAGE merge', flush=True)\n",
                                                       encoding="utf-8")
    inbox = tmp_path / "inbox" / "agentX" / "graph"
    inbox.mkdir(parents=True)
    (inbox / "nodes.jsonl").write_text("{}\n", encoding="utf-8")

    env = dict(os.environ)
    env["PYTHONPATH"] = str(LOADER) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env.pop("KB_FAILPOINT", None)

    r1 = _run([sys.executable, "rebuild_all.py", "--skip-embed"], sandbox, env)
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert "STAGE merge" in r1.stdout                       # default leg unchanged

    r2 = _run([sys.executable, "rebuild_all.py", "--skip-embed", "--no-merge"], sandbox, env)
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert "merge_inbox.py" not in r2.stdout
    assert "STAGE merge" not in r2.stdout                  # D-1 opt-out works

    env3 = dict(env)
    env3["KB_FAILPOINT"] = "before-neo4j"
    r3 = _run([sys.executable, "rebuild_all.py", "--skip-embed", "--no-merge"], sandbox, env3)
    assert r3.returncode == 137, r3.stdout + r3.stderr
    assert "FAILPOINT before-neo4j" in r3.stdout
    assert "STAGE load_graph" in r3.stdout
    assert "STAGE load_neo4j" not in r3.stdout             # call site sits before Neo4j


# ------------------------------------------------------------------ call sites

def _recorder(recorded):
    def failpoint(name, on_hit=None):
        recorded.append(name)
        raise failpoints.CrashInjected(name)
    return failpoint


def test_load_neo4j_failpoint_fires_after_wipe_before_write(monkeypatch):
    fs, fd = FakeSurreal(), FakeDriver()
    _install(monkeypatch, CANON_V1, fs, fd)
    recorded = []
    monkeypatch.setattr(LN, "failpoint", _recorder(recorded))
    with pytest.raises(failpoints.CrashInjected):
        LN.main()
    assert recorded == ["neo4j-after-wipe"]
    assert sum("DETACH DELETE n" in s for s in fd.statements) == len(LN.LABELS)
    assert not [s for s in fd.statements if "UNWIND $rows AS row CREATE" in s]


def test_load_graph_failpoint_fires_after_writes_before_purge(monkeypatch):
    fs, fd = FakeSurreal(), FakeDriver()
    _install(monkeypatch, CANON_V1, fs, fd)
    recorded = []
    monkeypatch.setattr(LG, "failpoint", _recorder(recorded))
    with pytest.raises(failpoints.CrashInjected):
        LG.main()
    assert recorded == ["before-purge"]
    assert any(s.startswith("UPSERT") for s in fs.statements)
    assert any(s.startswith("RELATE OR UPDATE") for s in fs.statements)
    assert not [s for s in fs.statements if s.startswith("INFO FOR DB")]
    assert not [s for s in fs.statements if s.startswith("DELETE FROM")]
    assert not [s for s in fs.statements if s.startswith("REMOVE TABLE")]
