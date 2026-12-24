"""复审反例。实际失败不能为唯一替换或独立验证提供正证。"""
from dataclasses import replace
from uuid import uuid4

import pytest

from newcode.reflection import report, rules, service
from newcode.reflection.contracts import StrategyFact
from newcode.reflection.source import inspect
from reflection_support.factory import execute, preview, sample, setup
from reflection_support.lab import consume, install, sandbox
from test_reflection_review import marked, observe
from test_reflection_validation import measure


def declaration(data, kind):
    actions = sorted(data.observations[-1].actions, key=lambda a: a.position)
    a, b = actions[0], actions[-1]
    # 单次失败时声明一个不存在的后续动作，不能通过索引异常退出。
    return StrategyFact(kind, a.trace, a.seq, b.seq if b != a else a.seq+1,
                        b.criterion, b.target, a.state, b.state, b.checks)


@pytest.mark.parametrize("case,counts", [
    ("repeat many", [2, 2]), ("repeat zero", [0, 0]), ("single many", [2]),
])
def test_failed_location_disallows_positive_proof(tmp_path, monkeypatch, case, counts):
    b, access = setup(tmp_path, monkeypatch)
    raw = execute(b, case)
    assert raw[2] == counts
    data = sample(b, case, raw)
    control = observe(access, data)
    assert control.candidate.rule_id == ("N2" if len(counts) == 1 else "N1")
    assert not any(e.ref.startswith("strategy:") for e in control.evidence)
    assert measure(preview(access, data), control)["valid"]
    unique = declaration(data, "unique_context")
    surfaces = replace(unique, kind="independent_surfaces")
    for facts in ((unique,), (surfaces,), (replace(unique, after_state=999),),
                  (unique, surfaces), (surfaces, unique, surfaces)):
        changed = marked(data, *facts)
        out = observe(access, changed)
        assert out.outcome == "abstained" and out.reason == "counterevidence"
        assert not report.consistent(preview(access, changed), control)


@pytest.mark.parametrize("case", ["single many", "repeat many", "repair many twice", "verify triple"])
def test_unrelated_facts_do_not_change_results(tmp_path, monkeypatch, case):
    b, access = setup(tmp_path, monkeypatch)
    data = sample(b, case)
    expected = observe(access, data)
    facts = data.commitments[0].strategies
    proof = facts[0] if facts else declaration(data, "unique_context")
    noise = (replace(proof, trace=uuid4().hex), replace(proof, target=404, after_state=999),
             replace(proof, before_seq=500, after_seq=510))
    for packet in (marked(data, *noise, *facts), marked(data, *facts, *reversed(noise), *facts)):
        out = observe(access, packet)
        assert out == expected and packet.key == data.key
        assert measure(preview(access, packet), out)["valid"]


@pytest.mark.parametrize("case,rule", [("repair many twice", "R1"), ("verify triple", "S1")])
def test_positive_proof_requires_matching_execution(tmp_path, monkeypatch, case, rule):
    b, access = setup(tmp_path, monkeypatch)
    data = sample(b, case)
    marker, = data.commitments[0].strategies
    out = observe(access, data)
    assert out.candidate.rule_id == rule and measure(preview(access, data), out)["valid"]
    wrong = replace(marker, kind="independent_surfaces" if rule == "R1" else "unique_context")
    for extra in (wrong, replace(marker, before_state=99), replace(marker, checks=(8,)),
                  replace(marker, before_seq=marker.before_seq-1)):
        for facts in ((extra,), (marker, extra), (extra, marker, marker)):
            assert observe(access, marked(data, *facts)).outcome == "abstained"


def test_conflict_in_isolated_worker(tmp_path, monkeypatch):
    b, access = setup(tmp_path, monkeypatch)
    data = sample(b, "repeat many")
    conflict = marked(data, declaration(data, "unique_context"))
    assert inspect(access, conflict).outcome == "refused"
    host = service.ReflectionHost.open(b.workspace)
    try:
        assert host.begin(data.first, data.commitments[0].goal, data.provenance) is None
        install(monkeypatch)
        job = sandbox(host, conflict)
        assert host.try_submit(job).outcome == "queued"
        result = consume(host, job)
        assert result.report.outcome == "abstained" and result.requests == 0
        assert host.health()["retained_bytes"] == 0
    finally:
        host.close()


def test_strategy_diagnosis_precedes_missing_write_summary(tmp_path, monkeypatch):
    b, access = setup(tmp_path, monkeypatch)
    data = sample(b, "repair many")
    marker, = data.commitments[0].strategies
    for facts, reason in (((), "insufficient_chain"), ((replace(marker, after_state=9),), "state_mismatch"),
                          ((marker,), "insufficient_evidence")):
        view = preview(access, marked(data, *facts))
        for detail in view.report["calls"][-1]["evidence"]:
            detail.pop("replacements", None)
        out = report.analyze(view)
        assert (out.outcome, out.reason) == ("abstained", reason)


@pytest.mark.parametrize("case,kind", [
    ("repeat many", "unique_context"), ("repeat zero", "independent_surfaces"),
    ("single many", "unique_context"), ("repair many", "independent_surfaces"),
    ("verify pair", "unique_context"),
])
def test_scorer_detects_unchecked_proofs(tmp_path, monkeypatch, case, kind):
    # 模拟生成器恢复旧行为。即便生产重建也采信了错误证明，评分器仍须拒绝。
    b, access = setup(tmp_path, monkeypatch)
    data = sample(b, case)
    bad = marked(data, *data.commitments[0].strategies, declaration(data, kind))
    view = preview(access, bad)
    original = rules.derive
    monkeypatch.setattr(rules, "_strategies", lambda v, *a, **kw: v.material.commitments[-1].strategies)

    def unchecked(v, decision):
        return replace(original(v, decision), strategies=v.material.commitments[-1].strategies)

    monkeypatch.setattr(report, "derive", unchecked)
    out = report.analyze(view)
    assert report.consistent(view, out)
    assert any(e.kind == kind and e.ref in out.candidate.support for e in out.evidence)
    score = measure(view, out)
    assert not score["valid"] and score["unsupported"] > 0
