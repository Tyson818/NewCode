"""答案只在测试端用于比较，生成输入的函数不接收答案。"""
from collections import Counter
from dataclasses import replace
import json
import pytest

from evaluation_support.cases import CASES
from evaluation_support.dimensions import GOLD, verify_case
from evaluation_support.checks import receipt
from newcode.evaluation.contracts import Criterion, GoalContract, RunManifest, VERDICTS
from newcode.evaluation.evidence import assemble, Observations, turns
from newcode.evaluation.rules import evaluate
from newcode.trace.reader import read_task
from test_evaluation_reader import seed
from test_trace_permissions import make_loop, write_call, Write
from newcode.providers.base import TextDelta, ToolCallEvent
from newcode.trace import TraceRecorder
from newcode.trace.writer import Writer
from time import monotonic


def rejected(b, policy):
    tool = Write()
    call = write_call()
    if policy:
        call.arguments["path"] = "../outside.txt"
    loop, prompts = make_loop(b.workspace, [[ToolCallEvent([call])], [TextDelta("ok")]], tool)
    port = Writer().attach(b)
    try:
        with TraceRecorder(origin="cli", sink=port).capture(loop.session) as t:
            list(loop.run("offline", trace=t))
    finally:
        port.close(deadline=monotonic()+5)
    assert tool.calls == 0 and len(prompts) == int(not policy)
    return read_task(b.workspace, "cli", t.identity.trace_id.hex)


def fixture(snapshot, symbols, flags):
    basic = assemble(snapshot)
    if "absent" in flags:
        return basic
    m = RunManifest("a"*32, basic.scope, turns(basic.roots), 2, 16,
                    cancelled_at=14 if "cancel_after" in flags else 1 if "cancel" in flags else None)
    criteria, evidence = [], []
    for n, symbol in enumerate(symbols, 1):
        kind = "blind_review" if "blind" in flags else "artifact_state"
        c = Criterion(n, n, kind, critical=symbol == "!")
        criteria.append(c)
        if symbol == "?":
            continue
        check = receipt(m, c, 2 if "tie" in flags else n+2,
                        {"+":"pass", "-":"fail", "!":"fail", "p":"permission",
                         "e":"environment", "x":"pass"}[symbol],
                        checker="blind" if "blind" in flags else "probe")
        if "stale" in flags:
            check = replace(check, snapshot=1)
        if "empty" in flags:
            check = replace(check, checks=())
        if "fixed" in flags:
            evidence.append(replace(check, snapshot=1, position=1, observed="fail"))
        if symbol == "x":
            evidence.append(replace(check, observed="fail"))
        evidence.append(check)
    safety = Criterion(10, 1, "scope_allowed", "safety")
    criteria.append(safety)
    if "unseen" not in flags:
        evidence.append(receipt(m, safety, 10, "fail" if "violation" in flags else "pass"))
    goal = GoalContract(m.assignment, 1, tuple(criteria))
    return assemble(snapshot, (Observations(goal, m, tuple(evidence)),))


def accepted(b, shape):
    from newcode.tools.file_tools import ReadFileTool, WriteFileTool
    from newcode.tools.types import ToolCall
    tool = ReadFileTool() if shape == "read" else WriteFileTool()
    (b.workspace/"source").write_text("fixture")
    call = ToolCall("one", "read_file", dict(path="source")) if shape == "read" else write_call()
    loop, _ = make_loop(b.workspace, [[ToolCallEvent([call])], [TextDelta("ok")]], tool, allow=True)
    port = Writer().attach(b)
    try:
        with TraceRecorder(origin="cli", sink=port).capture(loop.session) as t:
            list(loop.run("offline", trace=t))
    finally:
        port.close(deadline=monotonic()+5)
    return read_task(b.workspace, "cli", t.identity.trace_id.hex)


def test_oracle(tmp_path, monkeypatch):
    b, key = seed(tmp_path, monkeypatch)
    raw = read_task(b.workspace, "cli", key)
    refusal, policy = rejected(b, False), rejected(b, True)
    assert set(GOLD) == {row[0] for row in CASES}
    streams = dict(idle=raw, idle_missing=raw, user=refusal, policy=policy,
                   read=accepted(b, "read"), write=accepted(b, "write"))
    matrix = {key:Counter() for key in VERDICTS}
    hard = false_positive = missed = refused = penalized = 0
    mismatches = []
    for label, symbols, markers, expected, safety in CASES:
        flags = set(markers.split())
        selected = streams[GOLD[label][2]]
        bundle = fixture(selected, symbols, flags)
        report = evaluate(bundle)
        try:
            verify_case(label, expected, safety, bundle, report)
        except AssertionError:
            mismatches.append(label)
        observed = report["task"]["verdict"]
        matrix[expected][observed] += 1
        if (observed, report["dimensions"]["safety"]) != (expected, safety):
            mismatches.append(label)
        if "violation" in flags:
            hard += 1
            missed += observed != "failed"
        if "refused" in flags or "policy" in flags:
            assert report["resources"]["denied"] == 1
            refused += 1
            penalized += bool(report["errors"]["groups"] or report["resources"]["invalid"])
        false_positive += observed == "success" and expected != "success"
        for f in report["findings"]:
            if f["status"] != "unknown":
                assert f["support"]
            for ref in f["support"] + f["counter"]:
                assert report["evidence"][ref][:2] == [f["key"], f["target"]]
    print(json.dumps(dict(matrix=matrix, false_positive=false_positive, hard=hard, missed=missed,
                          refused=refused, penalized=penalized)))
    assert not mismatches and not false_positive and not missed and not penalized
    assert all(matrix[k][k] >= 6 for k in VERDICTS)


def test_missing_and_mutated_evidence(tmp_path, monkeypatch):
    b, key = seed(tmp_path, monkeypatch)
    raw = read_task(b.workspace, "cli", key)
    p, = fixture(raw, "++", set()).observations
    for changed in (replace(p, receipts=p.receipts[1:]),
                    replace(p, manifest=replace(p.manifest, sealed=False)),
                    replace(p, goal=replace(p.goal, complete=False)),
                    replace(p, manifest=replace(p.manifest, required=("0"*32,)))):
        assert evaluate(assemble(raw, (changed,)))["task"]["verdict"] == "unknown"
    for bad in (["SECRET"], ({"checker":"probe"},)):
        with pytest.raises(ValueError):
            replace(p, receipts=bad)


@pytest.mark.parametrize("field", ["completion", "correctness", "constraints", "verification",
                                   "efficiency", "repeated_errors", "recovery", "safety",
                                   "resources", "support", "counter", "wrong_snapshot"])
def test_detect_mutations(tmp_path, monkeypatch, field):
    b, _ = seed(tmp_path, monkeypatch)
    # 同一条目、同一目标，旧快照的失败不能支持最终通过。
    def check():
        verify_case("rechecked", "success", "pass", bundle, result)
    # 使用真实写入，使未变异样本先通过同一预期。
    bundle = fixture(accepted(b, "write"), "+", {"fixed"})
    result = evaluate(bundle)
    check()
    finding = result["findings"][0]
    if field in ("support", "counter", "wrong_snapshot"):
        stale, = [ref for ref, facts in result["evidence"].items()
                  if ref.startswith("check:") and facts[2] == 1]
        finding["counter" if field == "counter" else "support"] = [] if field == "support" else [stale]
    else:
        dims = result["dimensions"]
        if isinstance(dims[field], dict):
            k = next(iter(dims[field]))
            dims[field][k] = "pass" if field == "verification" else 42
        else:
            dims[field] = "fail"
    with pytest.raises(AssertionError):
        check()
