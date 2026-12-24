"""独立反例转为已知回归。仅核对隔离预览，保留正式来源限制。"""
from dataclasses import replace
from concurrent.futures import ProcessPoolExecutor
from uuid import uuid4
import json
import multiprocessing
import os
import sys

import pytest

from newcode.evaluation.contracts import digest
from newcode.evaluation.evidence import assemble
from newcode.evaluation.rules import evaluate
from newcode.reflection import report, source
from newcode.reflection.contracts import Decision
from newcode.reflection.service import ReflectionHost
from reflection_support.factory import execute, sample, setup, preview
from test_reflection_validation import measure, replay


def observe(access, data):
    assert source.inspect(access, data).outcome == "refused"
    view = preview(access, data)
    return view if isinstance(view, Decision) else report.analyze(view)


def deliver(snapshot, data, rows, *, issue=True):
    packet, = data.observations
    manifest = packet.manifest
    if issue:
        manifest = replace(manifest, issued=tuple(sorted(r.stamp for r in rows)))
    changed = replace(packet, manifest=manifest, receipts=tuple(reversed(rows)))
    seal = replace(data.commitments[0], manifest=manifest)
    evaluation = evaluate(assemble(snapshot, (changed,)), "v2")
    return replace(data, observations=(changed,), commitments=(seal,), report_digest=digest(evaluation))


def marked(data, *facts):
    return replace(data, commitments=(replace(data.commitments[0], strategies=facts),))


def test_direct_failure_precedes_change(tmp_path, monkeypatch):
    b, access = setup(tmp_path, monkeypatch)
    data = sample(b, "repair many twice")
    out = observe(access, data)
    direct, = [q for q in out.claims if q.level == "direct"]
    assert (direct.code, direct.state) == ("many", 1)
    refs = [e for e in out.evidence if e.ref in direct.support]
    assert {e.position for e in refs} == {10}
    assert any(e.kind == "tool.return" and e.polarity == "prior_failure" for e in refs)
    assert not direct.counter


@pytest.mark.parametrize("case", ["repeat zero", "repeat many triple", "repair many twice early"])
def test_stage_history(tmp_path, monkeypatch, case):
    b, access = setup(tmp_path, monkeypatch)
    raw = execute(b, case)
    data = sample(b, case, raw)
    packet, = data.observations
    # 初次交付失败，随后原样重试。恢复例还在纠正后分别复验、终验。
    rows = list(packet.receipts)
    end = next(r for r in rows if r.key == 1 and r.snapshot == 2)
    early = replace(end, position=15, target_state=1, snapshot=0, observed="fail", receipt_id=uuid4().hex)
    data = deliver(raw[0], data, [early, *rows])
    out = observe(access, data)
    recovered = case.startswith("repair")
    assert out.outcome == "candidate"
    assert out.candidate.rule_id == ("R1" if recovered else "N1")
    assert any(e.receipt_id == early.receipt_id and e.ref in out.candidate.counter for e in out.evidence)
    if recovered:
        phases = {q.code: (q.position, q.state) for q in out.claims}
        assert phases["unique_replacement"] == (30, 2)
        assert phases["recheck_passed"] == (50, 2)
        assert phases["final_passed"] == (70, 2)
    assert observe(access, deliver(raw[0], data, rows, issue=False)).outcome == "diagnostic"
    for bad in (replace(early, target_state=9), replace(early, observed="pass"),
                replace(early, position=20), replace(early, position=60, target_state=end.target_state,
                                                   observed="pass" if not recovered else "fail")):
        assert observe(access, deliver(raw[0], data, [bad, *rows])).outcome != "candidate"


def test_unrelated_corrections_cannot_change_identity(tmp_path, monkeypatch):
    b, access = setup(tmp_path, monkeypatch)
    single = sample(b, "single many")
    pair = sample(b, "repair many")
    marker, = pair.commitments[0].strategies
    flag = replace(marker, kind="explicit_correction")
    for data, invalid in (
        (single, [flag, replace(flag, trace=single.first.trace_id.hex)]),
        (pair, [replace(flag, **fields) for fields in (
            dict(trace=single.first.trace_id.hex), dict(checks=(44,)), dict(before_state=4),
            dict(after_state=8), dict(target=3), dict(key=2), dict(after_seq=99))]),
    ):
        original = observe(access, data)
        for bad in invalid:
            changed = marked(data, *data.commitments[0].strategies, bad)
            assert observe(access, changed) == original
            assert changed.key == data.key


def replay_permutation(access, data, facts):
    packet = marked(data, *facts)
    return packet.key, replay(access, packet)


def test_strategy_identity_and_references(tmp_path, monkeypatch):
    b, access = setup(tmp_path, monkeypatch)
    data = sample(b, "repair many twice")
    marker, = data.commitments[0].strategies
    flag = replace(marker, kind="explicit_correction")
    left, right = marked(data, marker, flag), marked(data, flag, marker, flag)
    assert left.key == right.key != data.key
    out = observe(access, left)
    assert out == observe(access, right)
    assert out.triggers == ("recovery", "repeat", "correction")
    proof, = [e for e in out.evidence if e.kind == "explicit_correction"]
    assert proof.content_digest == digest(flag) and proof.position == 30
    assert proof.ref in out.candidate.support
    assert measure(preview(access, left), out)["valid"]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(sys.path))
    with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as pool:
        assert pool.submit(replay_permutation, access, data, (flag, marker)).result() == (
            left.key, digest(out))
    verify = sample(b, "verify triple")
    surfaces, = verify.commitments[0].strategies
    permuted = marked(verify, replace(surfaces, checks=surfaces.checks[::-1]))
    assert verify.key == permuted.key
    assert observe(access, verify) == observe(access, permuted)


@pytest.mark.parametrize("key", [1, 3])
def test_checks_must_follow_command(tmp_path, monkeypatch, key):
    b, access = setup(tmp_path, monkeypatch)
    raw = execute(b, "verify pair")
    data = sample(b, "verify pair", raw)
    for pos in (15, 20, 21):
        rows = [replace(r, position=pos) if r.key == key else r for r in data.observations[0].receipts]
        result = observe(access, deliver(raw[0], data, rows))
        assert (result.outcome == "candidate") == (pos > 20)


def test_wrong_template_detected_at_generation(tmp_path, monkeypatch):
    b, access = setup(tmp_path, monkeypatch)
    view = preview(access, sample(b, "repair many"))
    expected = measure(view, report.analyze(view))
    monkeypatch.setitem(report.TEMPLATES, "R1", replace(
        report.TEMPLATES["R1"], avoid="repeat_without_change", falsify="missed_surface"))
    mutated = report.analyze(view)
    assert report.consistent(view, mutated)
    assert not measure(view, mutated)["valid"] and measure(view, mutated) != expected


def test_generator_mutants(tmp_path, monkeypatch):
    """变异发生在构造时，连重建核对也共享错误。评分器须独立识别。"""
    b, access = setup(tmp_path, monkeypatch)
    view = preview(access, sample(b, "repair many twice early"))
    original = report.analyze(view)
    assert measure(view, original)["valid"]
    claims, references, derive = report._claims, report._references, report.derive
    template = report.TEMPLATES["R1"]
    other = report.TEMPLATES["S1"]
    detected = []

    def check(label):
        mutated = report.analyze(view)
        assert mutated != original and report.consistent(view, mutated)
        assert not measure(view, mutated)["valid"], label
        detected.append(label)

    for field in ("type", "problem", "applies_when", "excludes", "possible_cause",
                  "recommend", "avoid", "verify", "falsify"):
        with monkeypatch.context() as mp:
            mp.setitem(report.TEMPLATES, "R1", replace(template, **{field: getattr(other, field)}))
            check(field)
    with monkeypatch.context() as mp:
        mp.setattr(report, "derive", lambda *args: replace(derive(*args), cause="zero"))
        check("wrong_cause")
    for code, edit in (("many", dict(state=2)), ("many", dict(target=9)),
                       ("many", dict(criterion=2)), ("many", dict(position=30)),
                       ("many", dict(support=original.claims[-2].support)),
                       ("many", dict(counter=original.candidate.counter)),
                       ("unique_replacement", dict(state=1)), ("recheck_passed", dict(position=70)),
                       ("final_passed", dict(support=original.claims[3].support))):
        def wrong_claims(*args):
            for q in claims(*args):
                yield replace(q, **edit) if q.code == code else q
        with monkeypatch.context() as mp:
            mp.setattr(report, "_claims", wrong_claims)
            check((code, tuple(edit)))
    for kind, edit in (("check", dict(content_digest="0"*64)), ("action", dict(position=31)),
                       ("tool.return", dict(polarity="support")), ("unique_context", dict(state=1))):
        def wrong_refs(*args):
            return tuple(replace(r, **edit) if r.kind == kind else r for r in references(*args))
        with monkeypatch.context() as mp:
            mp.setattr(report, "_references", wrong_refs)
            check((kind, tuple(edit)))
    assert len(detected) == 23


def test_reasons_and_conflict(tmp_path, monkeypatch):
    b, access = setup(tmp_path, monkeypatch)
    data = sample(b, "repair many")
    fact, = data.commitments[0].strategies
    for variants, reason in (
        ((), "insufficient_chain"),
        ((replace(fact, before_state=8),), "state_mismatch"),
        ((replace(fact, trace=uuid4().hex),), "untrusted_source"),
        ((fact, replace(fact, after_state=9)), "counterevidence"),
    ):
        out = observe(access, marked(data, *variants))
        assert (out.outcome, out.reason) == ("abstained", reason)
    view = preview(access, data)
    view.report["calls"][-1]["evidence"] = []
    assert report.analyze(view).reason == "insufficient_evidence"


def test_host_reuse(tmp_path, monkeypatch):
    from newcode.reflection import service
    from reflection_support.lab import consume, install, sandbox
    b, _ = setup(tmp_path, monkeypatch)
    install(monkeypatch)
    host = ReflectionHost.open(b.workspace)
    worker = host._worker
    try:
        monkeypatch.setattr(service, "policy", lambda *a: pytest.fail("已有宿主不重复装配"))
        assert ReflectionHost.open(b.workspace) is None
        for case, reason in (("repair many", "recovery"), ("repeat many", "repeat"),
                             ("repair many", "cooldown")):
            job = sandbox(host, sample(b, case))
            assert host.try_submit(job).outcome == "queued"
            assert consume(host, job).report.reason == reason
            assert host._worker is worker and host.health()["retained_bytes"] == 0
    finally:
        host.close()
    assert not worker.is_alive()


def test_off_never_resolves_binding(tmp_path, monkeypatch):
    b, _ = setup(tmp_path, monkeypatch)
    path = b.root / "reflection-policy.json"
    config = json.loads(path.read_text())
    config["bindings"][0]["mode"] = "off"
    path.write_text(json.dumps(config))
    monkeypatch.setattr(source, "load_binding", lambda *a, **kw: pytest.fail("关闭时不应读取 T1"))
    assert ReflectionHost.open(b.workspace) is None
