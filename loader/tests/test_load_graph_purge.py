"""Tests for the A4 mass-DELETE purge (plan §3.5, Stage 5 RED-first).

rpc / rpc_batch are monkeypatched in the load_graph namespace; INFO and the
stale-detection SELECT keys are canned. Contract: stale detection in ONE
tolerate batch (absent rel table -> skip), deletions as chunked
`DELETE ... WHERE key IN [...]` statements (<=500 keys per statement,
<=40 statements per POST), zero stale -> zero DELETEs, prints byte-identical
to the legacy per-row purge and in the same phase order.
"""
import json

import pytest

import load_graph as LG

TABLES = ["asset", "component", "dossier", "finding", "pattern",
          "project", "runbook", "server", "tech"]


class FakeRpc:
    """Canned INFO/SELECT responder with statement recording."""

    def __init__(self, table_keys, stale_tables=(), stale_indexes=(),
                 absent_rel_tables=()):
        self.stmts = []                       # via legacy rpc() (INFO calls)
        self.batch_calls = []                 # via rpc_batch()
        self.table_keys = table_keys          # {table: [key, ...]}
        self.stale_tables = set(stale_tables)
        self.stale_indexes = stale_indexes    # {table: [index, ...]}
        self.absent = set(absent_rel_tables)

    def rpc(self, q):
        self.stmts.append(q)
        if q.startswith("INFO FOR DB"):
            tables = {t: {} for t in TABLES}
            for t in self.stale_tables:
                tables[t] = {}
            return [{"result": {"tables": tables}}]
        if q.startswith("INFO FOR TABLE"):
            t = q.split()[3].rstrip(";")
            return [{"result": {"indexes": dict(
                (i, {}) for i in self.stale_indexes.get(t, []))}}]
        raise AssertionError(f"unexpected rpc: {q[:80]}")

    def rpc_batch(self, stmts, tolerate=False, chunk=60):
        self.batch_calls.append(list(stmts))
        out = []
        for q in stmts:
            if q.startswith("SELECT key FROM"):
                t = q.split("FROM ")[1].rstrip(";")
                if t in self.absent:
                    out.append(("ERR", f"query error: no table {t} :: {q[:160]}"))
                else:
                    out.append(("OK", [{"key": k} for k in
                                       self.table_keys.get(t, [])]))
            else:
                out.append(("OK", []))
        return out


def base_keys(canon_node, stale_node, canon_edge, stale_edge, stale_pattern=0):
    keys = {t: [f"pat:c{i}" for i in range(canon_node)] for t in TABLES}
    keys["project"] = ["proj:keep"] + [f"proj:stale{i}" for i in range(stale_node)]
    keys["pattern"] = keys["pattern"] + [f"pat:stale{i}" for i in range(stale_pattern)]
    keys["uses"] = [f"edge:c{i}" for i in range(canon_edge)] + \
                   [f"edge:stale{i}" for i in range(stale_edge)]
    return keys


def test_batched_inlist_deletes_and_print_order(monkeypatch, capsys):
    """Stale table + stale index + stale nodes + stale edges: statements are
    chunked IN-lists (no per-row DELETEs), prints byte-identical in legacy
    phase order, absent rel table skipped without crashing."""
    fake = FakeRpc(
        base_keys(canon_node=2, stale_node=2, canon_edge=1, stale_edge=1,
                  stale_pattern=2),
        stale_tables=("probe",),
        stale_indexes={"pattern": ["pf3"]},
        absent_rel_tables=("supersedes",))
    monkeypatch.setattr(LG, "rpc", fake.rpc)
    monkeypatch.setattr(LG, "rpc_batch", fake.rpc_batch)

    node_ids = {"pat:c0", "pat:c1", "proj:keep"}
    edge_ok = {"uses": {"edge:c0"}}
    LG.purge(node_ids, edge_ok, {"uses", "supersedes"})

    out = capsys.readouterr().out
    all_stmts = [s for call in fake.batch_calls for s in call]
    deletes = [s for s in all_stmts if s.startswith("DELETE")]
    assert deletes, "DELETE statements expected"
    assert all("WHERE key IN [" in s for s in deletes), \
        "no per-row DELETE allowed: " + str(deletes[:3])
    assert not any(s.startswith("DELETE") for s in fake.stmts), \
        "DELETEs must ride rpc_batch, not legacy rpc"

    # exact chunk content for project (2 stale keys, esc'd single quotes)
    proj = [s for s in deletes if "FROM project " in s]
    assert len(proj) == 1
    assert "'proj:stale0'" in proj[0] and "'proj:stale1'" in proj[0]
    assert "'proj:keep'" not in proj[0]

    # prints, byte-identical format, legacy phase order:
    # stale tables (sorted) -> stale indexes (sorted) -> stale nodes (table
    # order, row order) -> stale edges (sorted rel tables, row order)
    lines = [l for l in out.splitlines() if l.startswith("purge:")]
    assert lines == [
        "purge: removed stale table probe",
        "purge: removed stale index pf3 on pattern",
        "purge: deleted stale node proj:stale0 (project)",
        "purge: deleted stale node proj:stale1 (project)",
        "purge: deleted stale node pat:stale0 (pattern)",
        "purge: deleted stale node pat:stale1 (pattern)",
        "purge: deleted stale edge edge:stale0 (uses)",
    ]
    # INFO calls stay on legacy rpc (unchanged fan-out for those)
    assert any(s.startswith("INFO FOR DB") for s in fake.stmts)
    assert sum(s.startswith("INFO FOR TABLE") for s in fake.stmts) == \
        len(TABLES) + 2  # expected node tables + rel tables present/absent


def test_zero_stale_zero_deletes(monkeypatch, capsys):
    """Nothing stale -> zero DELETE statements, zero 'purge:' prints."""
    fake = FakeRpc(base_keys(canon_node=2, stale_node=0, canon_edge=1,
                             stale_edge=0))
    monkeypatch.setattr(LG, "rpc", fake.rpc)
    monkeypatch.setattr(LG, "rpc_batch", fake.rpc_batch)
    node_ids = {f"pat:c{i}" for i in range(2)} | {"proj:keep"}
    LG.purge(node_ids, {"uses": {"edge:c0"}}, {"uses"})
    out = capsys.readouterr().out
    all_stmts = [s for call in fake.batch_calls for s in call]
    assert not [s for s in all_stmts if s.startswith("DELETE")]
    assert not [s for s in fake.stmts if s.startswith("DELETE")]
    assert "purge:" not in out


def test_chunks_500_per_statement_40_per_post(monkeypatch, capsys):
    """1000 stale node keys in one table -> 2 DELETE statements (500/500);
    every rpc_batch call carries <=40 statements."""
    keys = base_keys(canon_node=0, stale_node=0, canon_edge=0, stale_edge=0)
    keys["project"] = []                       # no incidental stale elsewhere
    keys["pattern"] = [f"pat:stale{i:04d}" for i in range(1000)]
    fake = FakeRpc(keys)
    monkeypatch.setattr(LG, "rpc", fake.rpc)
    monkeypatch.setattr(LG, "rpc_batch", fake.rpc_batch)
    LG.purge(set(), {}, set())
    all_stmts = [s for call in fake.batch_calls for s in call]
    deletes = [s for s in all_stmts if s.startswith("DELETE")]
    assert len(deletes) == 2
    counts = [s.count("'pat:stale") for s in deletes]
    assert counts == [500, 500]
    assert all(len(call) <= 40 for call in fake.batch_calls)
