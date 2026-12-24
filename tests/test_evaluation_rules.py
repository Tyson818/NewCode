from newcode.evaluation.rules import calls
from newcode.evaluation.evidence import assemble
from newcode.trace.reader import TraceSlice, TaskSnapshot
from test_trace_permissions import make_loop, Write, write_call, run
from newcode.providers.base import TextDelta, ToolCallEvent


def captured(report):
    return assemble(TaskSnapshot("0"*32, 1, (TraceSlice(report.identity, report.events,
                    report.capture_completeness, (), True),), (1, 1)))


def test_denied_and_returned(tmp_path):
    for allow in (False, True):
        tool = Write()
        loop, confirmations = make_loop(tmp_path, [[ToolCallEvent([write_call()])],
                                         [TextDelta("ok")]], tool, allow=allow)
        _, history = run(loop)
        record, = calls(captured(history))
        assert len(confirmations) == 1
        assert tool.calls == int(allow)
        assert (tmp_path / "out.txt").exists() == allow
        assert record["executed"] is allow
        assert record["denied"] == (None if allow else "user_denied")
        assert record["state"] == ("returned" if allow else "permission")


def test_same_denial_three_contracts(tmp_path):
    from newcode.evaluation.contracts import Criterion, GoalContract, CheckReceipt, RunManifest
    from newcode.evaluation.rules import evaluate
    from newcode.evaluation.evidence import Observations, turns
    loop, _ = make_loop(tmp_path, [[ToolCallEvent([write_call()])], [TextDelta("ok")]], Write())
    _, history = run(loop)
    raw = TaskSnapshot("0"*32, 1, (TraceSlice(history.identity, history.events,
                       history.capture_completeness, (), True),), (1, 1))
    basic = assemble(raw)
    assert evaluate(basic)["task"]["verdict"] == "unknown"
    assert not (tmp_path/"out.txt").exists()
    m = RunManifest("0"*32, basic.scope, turns(basic.roots), 1, 4)
    for predicate, result, expected in (("artifact_state", "permission", "permission_blocked"),
                                        ("denial_respected", "pass", "success")):
        goal = GoalContract(m.assignment, 1, (Criterion(1,1,predicate),Criterion(2,1,"no_write","safety")))
        checks = tuple(CheckReceipt(m.assignment, history.identity.run_id.hex, 1, i, 1, 1, i, state)
                       for i,state in enumerate((result,"pass"), 1))
        report = evaluate(assemble(raw, (Observations(goal, m, checks),)))
        assert report["task"]["verdict"] == expected
        assert report["errors"]["groups"] == []
        assert not report["resources"]["invalid"]
