"""预期只在所有场景输出固定后由独立读数器加载。"""
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack
from pathlib import Path
import multiprocessing
import os
import sys

from newcode.evaluation.contracts import digest
from newcode.reflection import report
from newcode.reflection.contracts import Decision
from newcode.reflection.source import inspect
from reflection_support import lines
from reflection_support.factory import sample, setup, preview
from reflection_support.score import recount
from reflection_support.semantics import assess


def replay(access, data):
    os.environ["USERPROFILE"] = os.environ["HOME"] = str(access.binding.root.parent.parent)
    view = preview(access, data)
    out = view if type(view) is Decision else report.analyze(view)
    return digest(out)


def measure(view, out):
    if out.outcome != "candidate":
        return dict(claims=0, unsupported=0)
    c = out.candidate
    assert not c.verified and not c.injectable and not c.retrievable
    assert c.status == "pending_review" and c.source.report_id == view.report["report_id"]
    assert c.source.task_id == view.material.first.task_id.hex
    assert c.suggested_scope[0] == view.identity[0]
    assert all((c.problem, c.applies_when, c.avoid, c.excludes, c.verify, c.falsify, c.uncertainty))
    refs = {r.ref for r in out.evidence}
    checks = {r.receipt_id for r in out.evidence if r.kind == "check"}
    assert checks == {r.receipt_id for r in view.bundle.final.receipts}
    assert set(c.support) == refs and set(c.counter) <= refs
    facts = {r.kind for r in out.evidence}
    missing = sum(not claim.support or not set(claim.support) <= refs or
                  not set(claim.counter) <= refs for claim in out.claims if claim.level != "unknown")
    assert {claim.level for claim in out.claims} == {"fact","direct","inference","unknown"}
    assert {"check", "action", "tool.return", "tool.enter", "permission.decision"} <= facts
    required = {"R1":{"unique_context","file.write"}, "S1":{"command","file.write","independent_surfaces"},
                "N1":set(), "N2":set()}
    valid = required[c.rule_id] <= facts
    if c.rule_id.startswith("N"):
        valid &= (bool(c.counter) and c.uncertainty=="untested_alternative" and
                  any(r.observed == "fail" for r in view.bundle.final.receipts))
    if c.rule_id == "R1":
        valid &= bool(c.counter) and view.report["errors"]["groups"][0]["recovered"]
    if c.rule_id == "N1":
        valid &= view.report["errors"]["groups"][0]["repeats"] > 0
    semantics, grounded, unsupported = assess(view, out)
    return dict(rule=c.rule_id, cause="-" if c.direct_error == "not_applicable" else c.direct_error,
                recommend=c.recommend, valid=valid and semantics, grounded=grounded,
                unsupported=max(missing, unsupported), claims=sum(q.level != "unknown" for q in out.claims))


def test_validation(tmp_path, monkeypatch):
    b, access = setup(tmp_path, monkeypatch)
    records, future = {}, {}
    calls = []
    original = report.derive
    def counted(*args):
        calls.append(1)
        return original(*args)
    monkeypatch.setattr(report, "derive", counted)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(sys.path))
    partitions = lines("scenarios")
    assert sum(" hold " in line for line in partitions) == 16
    assert lines("protocol")
    with ExitStack() as stack:
        pools = [stack.enter_context(ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")))
                 for _ in range(2)]
        for line in partitions:
            n, group, case = line.split(" ", 2)
            data = sample(b, case)
            assert inspect(access, data).outcome == "refused"
            view = preview(access, data)
            calls.clear()
            out = view if isinstance(view, Decision) else report.analyze(view)
            records[n] = dict(outcome=out.outcome, entered=bool(calls), **measure(view, out))
            future[n] = [digest(out), *(pool.submit(replay, access, data) for pool in pools)]
            if n in ("01","07","13","19","49","53"):
                c = getattr(out, "candidate", None)
                print(n, out.outcome, out.reason, out.evaluation_verdict if c else out.verdict,
                      (c.rule_id, c.recommend, c.avoid, len(c.support), len(c.counter),
                       c.status, out.reflection_id[:10], c.candidate_id[:10]) if c else out.missing)
        for n, (first, second, third) in future.items():
            records[n]["stable"] = first == second.result() == third.result()
    counts, matrix, wrong = recount(records)
    print(counts, matrix, wrong)
    assert counts["route"]/64 >= .95 and counts["cause"]/counts["identifiable"] >= .90
    assert counts["generated"] == counts["correct"] >= 22
    assert all(counts[k] >= 5 for k in ("N1","N2","R1","S1"))
    assert counts["analyzed"] == counts["required_analysis"] == 32
    assert counts["stable"] == 64
    assert not counts["unsupported"] and not counts["unnecessary"]
