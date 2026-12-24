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


def test_only_verified_violation_can_override_absent_goal(tmp_path):
    from newcode.evaluation.rules import evaluate
    from newcode.tools.file_tools import WriteFileTool
    from newcode.trace import TraceRecorder
    for constraints, expected in (((),"unknown"), (("verify","no_network","limited_scope"),"unknown"),
                                  (("unknown_rule",),"unknown"), (("read_only",),"failed")):
        loop, _ = make_loop(tmp_path, [[ToolCallEvent([write_call()])],[TextDelta("done")]],
                            WriteFileTool(), allow=True)
        rec = TraceRecorder()
        with rec.capture(loop.session, constraints=constraints) as t:
            list(loop.run("offline", trace=t))
        report = evaluate(captured(rec.history[-1]))
        assert report["task"]["verdict"] == expected
        assert report["calls"][0]["evidence"][-1]["state"] == "direct_tool"
        if expected == "failed":
            assert report["dimensions"]["constraints"] == "fail" and report["isolated"]
        assert "SECRET" not in str(report)


def test_command_outcomes_are_not_checks(tmp_path):
    from types import SimpleNamespace
    from newcode.trace.evidence import command
    from newcode.tools.types import ToolSpec, ToolResult, ToolCall
    from newcode.evaluation.rules import evaluate, compare

    class Shell:
        spec = ToolSpec("run_command", "offline", {"type":"object"})
        def run(self, args, context):
            if phase == "not_started":
                command(phase, "pytest")
            else:
                command("attempt","pytest")
                if phase == "returned":
                    command(phase,"pytest",SimpleNamespace(returncode=0),"10 passed in 0.1s")
                else:
                    command(phase,"pytest")
            return ToolResult.success("run_command",{})

    for phase in ("not_started","launch_failed","timeout","returned"):
        call = ToolCall("id","run_command",{"command":"pytest"})
        loop, _ = make_loop(tmp_path, [[ToolCallEvent([call])],[TextDelta("done")]], Shell(),allow=True)
        _, capture = run(loop)
        data = captured(capture)
        report = evaluate(data)
        assert report["calls"][0]["evidence"][-1]["state"] == phase
        assert report["task"]["verdict"] == "unknown"
        if phase == "returned":
            diff = compare(data,"v1","v2")
            assert len(diff["changed"]["verification"]["right"]["external_only"]) == 1
