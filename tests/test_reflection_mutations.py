"""独立改动一项事实或谎报一项结果。不得由同一份错误判断替自己背书。"""
from dataclasses import replace
from copy import deepcopy
import tracemalloc

from newcode.evaluation.contracts import digest
from newcode.evaluation.evidence import assemble
from newcode.evaluation.rules import evaluate
from newcode.reflection import service
from newcode.reflection.contracts import Grant
from newcode.reflection.report import analyze, consistent
from newcode.reflection.source import inspect
from reflection_support.factory import execute, sample, preview, setup
from reflection_support.lab import install


def test_mutations(tmp_path, monkeypatch):
    b, access = setup(tmp_path, monkeypatch)
    data = sample(b, "repair many twice")
    view = preview(access, data)
    result = analyze(view)
    assert result.candidate.rule_id == "R1"
    for change in (
        {"verified":True}, {"retrievable":True}, {"injectable":True}, {"status":"active"},
        {"counter":()}, {"support":()}, {"excludes":""}, {"suggested_scope":("all",)*3},
        {"direct_error":"zero"}, {"recommend":"ignore_policy"}, {"candidate_id":"0"*64},
        {"source":replace(result.source, task_id="0"*32)},
    ):
        bad = replace(result, candidate=replace(result.candidate, **change))
        assert not consistent(view, bad)
    for field, value in (("executed",False), ("origin","host"), ("rewritten",True),
                         ("evidence",[]), ("iteration",1), ("permission",{"decision":"deny"})):
        altered = deepcopy(view.report)
        altered["calls"][-1][field] = value
        assert analyze(replace(view, report=altered)).outcome == "abstained"
    assert not consistent(view, replace(result, source=replace(result.source, cutoff=1)))
    for alternative in ("repeat many","repair many wrong_strategy_state","repeat zero no_feedback"):
        other = preview(access, sample(b, alternative))
        assert not consistent(other, result)


def test_evidence_deletion(tmp_path, monkeypatch):
    b, access = setup(tmp_path, monkeypatch)
    raw = execute(b, "repair many early")
    original = sample(b, "repair many early", raw)
    p, = original.observations
    for missing in p.receipts:
        rows = tuple(r for r in p.receipts if r is not missing)
        obs = replace(p, receipts=rows+rows[:1])
        report = evaluate(assemble(raw[0], (obs,)), "v2")
        changed = replace(original, observations=(obs,), report_digest=digest(report))
        out = preview(access, changed)
        assert out.outcome == "diagnostic"
        # 即使重算 T2 并在传输侧重建清单，仍无法改写独立承诺。
        alternate = replace(obs, manifest=replace(obs.manifest, issued=tuple(r.stamp for r in rows)))
        report = evaluate(assemble(raw[0], (alternate,)), "v2")
        forged = replace(original, observations=(alternate,), report_digest=digest(report))
        assert preview(access, forged).outcome == "refused"


def test_explicit_modes_and_marker(tmp_path, monkeypatch):
    b, access = setup(tmp_path, monkeypatch)
    for kind, reason in (("no_marker","no_signal"), ("no_strategy","insufficient_chain")):
        view = preview(access, sample(b, "verify pair "+kind))
        assert ("verify" in view.bundle.roots[0].identity.constraints) == (kind=="no_strategy")
        assert not view.material.commitments[0].strategies
        assert analyze(view).reason == reason


def test_seal_and_memory(tmp_path, monkeypatch):
    b, access = setup(tmp_path, monkeypatch, "manual")
    raw = execute(b, "repair many")
    data = sample(b, "repair many", raw)
    assert inspect(access, data).outcome == "refused"
    evaluation = evaluate(assemble(raw[0], data.observations), "v2")
    install(monkeypatch)
    tracemalloc.start()
    try:
        for _ in range(3):
            host = service.ReflectionHost.open(b.workspace)
            try:
                # 在测试中注入不可用于正式入口的授权替身，实测 prepare 后全链路。
                grant = Grant(data.first, data.commitments[0].goal, data.provenance, 1, service.monotonic()+60)
                host._grants[grant] = None
                job, decision = host.on_task_finished(grant, raw[0], data.commitments,
                                                      data.observations, evaluation)
                assert decision.reason == "manual"
                assert job is not None and job.material == data
                assert host.prepare(grant, raw[0], data.commitments, data.observations, evaluation) is None
                out = host.reflect_once(job)
                assert out.report.candidate.rule_id == "R1"
                assert host.health()["retained_bytes"] == 0
            finally:
                host.close()
        print("three_manual_python_bytes", tracemalloc.get_traced_memory())
    finally:
        tracemalloc.stop()


def test_host_access_matrix(tmp_path, monkeypatch):
    from newcode.reflection.source import policy, diagnose
    import json
    b, a = setup(tmp_path, monkeypatch)
    data = sample(b, "single many")
    path = b.root / "reflection-policy.json"
    conf = json.loads(path.read_text())
    entry, = conf["bindings"]
    for fields in ({"epoch":2}, {"instance":"f"*32}, {"origin":"web"},
                   {"generation":True}, {"mode":"unknown"}, {"extra":"on"}):
        path.write_text(json.dumps(dict(conf, bindings=[dict(entry, **fields)])))
        assert not policy(b.workspace)
        assert diagnose(b.workspace, "cli", data.first.trace_id.hex).reason == "off"
    path.write_text(json.dumps(dict(conf, bindings=[entry, entry])))
    assert policy(b.workspace) is None
    path.write_text(json.dumps(conf))
    assert policy(b.workspace) == a
    other = tmp_path / "second"
    other.mkdir()
    assert policy(other) is None
    assert diagnose(other, "cli", data.first.trace_id.hex).reason == "off"
    path.with_suffix(".alias").hardlink_to(path)
    assert policy(b.workspace) is None


def test_no_earlier_counter_laundering(tmp_path, monkeypatch):
    from newcode.reflection.source import _gap
    from newcode.evaluation.evidence import Observations
    b, access = setup(tmp_path, monkeypatch)
    raw = execute(b, "repair many early")
    data = sample(b, "repair many early", raw)
    original = data.observations[0]
    for status in ("fail","error","skipped"):
        rows = tuple(replace(r, observed=status) if r.snapshot==1 and r.key==2 else r
                     for r in original.receipts)
        manifest = replace(original.manifest, issued=tuple(sorted(r.stamp for r in rows)))
        packet = Observations(original.goal, manifest, rows, original.actions)
        bundle = assemble(raw[0], (packet,))
        report = evaluate(bundle, "v2")
        assert _gap(bundle, report)
        changed = replace(data, commitments=(replace(data.commitments[0], manifest=manifest),),
                          observations=(packet,), report_digest=digest(report))
        assert preview(access, changed).outcome == "diagnostic"


def test_no_parallel_or_backoff_inference(tmp_path, monkeypatch):
    b, access = setup(tmp_path, monkeypatch)
    raw = execute(b, "repeat many")
    data = sample(b, "repeat many", raw)
    packet = data.observations[0]
    first, second = sorted(packet.actions, key=lambda a:a.position)
    for mutation in (dict(subtype="backoff"), dict(position=first.position),
                     dict(feedback=False),dict(state=3),dict(target=8)):
        p = replace(packet, actions=(first, replace(second, **mutation)))
        seal = replace(data.commitments[0], actions_digest=digest(p.actions))
        report = evaluate(assemble(raw[0], (p,)), "v2")
        v = preview(access, replace(data, commitments=(seal,), observations=(p,), report_digest=digest(report)))
        assert analyze(v).outcome != "candidate"


def test_trigger_priority(tmp_path, monkeypatch):
    from newcode.reflection.rules import select
    b, access = setup(tmp_path, monkeypatch)
    data = sample(b, "repair many twice")
    seal, = data.commitments
    marker, = seal.strategies
    both = replace(seal, strategies=(marker, replace(marker,kind="explicit_correction")))
    view = preview(access, replace(data, commitments=(both,)))
    assert select(view).triggers == ("recovery","repeat","correction")
    assert analyze(view).candidate.rule_id == "R1"


def test_read_only_store_and_stale(tmp_path, monkeypatch):
    from contextlib import closing
    import sqlite3
    from newcode.reflection.source import diagnose, fresh
    b, access = setup(tmp_path, monkeypatch)
    data = sample(b, "repair many")
    key = data.first.trace_id.hex
    def inventory():
        return {p.name:(p.stat().st_mtime_ns, p.read_bytes()) for p in b.database.parent.iterdir()}
    before = inventory()
    with closing(sqlite3.connect(b.database)) as db:
        assert db.execute("SELECT count(*) FROM events").fetchone()[0] > 20
        assert diagnose(b.workspace, "cli", key).outcome == "diagnostic"
        assert fresh(access, data)
        assert inventory() == before
        db.execute("BEGIN EXCLUSIVE")
        assert diagnose(b.workspace, "cli", key).outcome == "refused"
        db.rollback()
    assert inventory() == before
    # 同内容换库仍不得领取原结果。
    prior = b.database.with_suffix(".old")
    b.database.rename(prior)
    b.database.write_bytes(prior.read_bytes())
    b.database.chmod(0o600)
    assert not fresh(access, data)
    with closing(sqlite3.connect(b.database)) as db:
        db.execute("UPDATE traces SET expires_ns=0")
        db.commit()
    assert diagnose(b.workspace, "cli", key).outcome == "refused"
    b.database.write_bytes(b"PRIVATE_SENTINEL")
    assert diagnose(b.workspace, "cli", key).outcome == "refused"
    assert b.database.read_bytes() == b"PRIVATE_SENTINEL"


def test_boundaries(tmp_path, monkeypatch):
    from uuid import uuid4
    from newcode.reflection.contracts import Decision
    from newcode.reflection.source import _check
    b, access = setup(tmp_path, monkeypatch)
    data = sample(b, "repeat many")
    for fields in (dict(scope_id=uuid4()),dict(session_ref=uuid4()), dict(generation=2),
                   dict(run_id=uuid4()),dict(task_id=uuid4()),dict(turn_id=uuid4()),
                   dict(temporary_session=True),dict(origin="web")):
        bad = replace(data, first=replace(data.first, **fields))
        assert preview(access, bad).outcome == "refused"
    other = sample(b, "repeat many")
    assert preview(access, replace(data, observations=other.observations)).outcome == "refused"
    for name in ("test","webhook","baseline","mixed","replay","memory","subagent"):
        ancestor = replace(data.provenance, origins=("cli", name, "cli"), purpose="direct_business")
        assert _check(access, replace(data, provenance=ancestor)) == Decision("refused","ineligible_source")
    assert inspect(access, replace(data, generation=access.generation+1)).outcome == "refused"


def test_expired_results_and_queue(tmp_path, monkeypatch):
    from time import monotonic, sleep
    from reflection_support.lab import sandbox
    b, access = setup(tmp_path, monkeypatch)
    host = service.ReflectionHost.open(b.workspace)
    data = sample(b, "chat")
    try:
        for n in range(9):
            job = sandbox(host, replace(data, report_digest=f"{n:064x}"))
            assert host.try_submit(job).outcome == "queued"
            until = monotonic()+3
            while host.health().get("refused", 0) <= n and monotonic()<until:
                sleep(.005)
        health = host.health()
        assert health["results"] == 8 and health["overflow"] == 1
        assert health["retained_bytes"] == 8*data.size
        with host._lock:
            host._prune(monotonic()+31)
        assert host.health()["retained_bytes"] == 0 and host.health()["expired"] == 8
    finally:
        host.close()
