from io import StringIO

from newcode.agent import AgentFinalAnswer, AgentLoop
from newcode.agent.mode import AgentMode
from newcode.permissions.confirmer import CliPermissionConfirmer
from newcode.permissions.manager import PermissionManager
from newcode.providers.base import TextDelta, ToolCallEvent
from newcode.session import ChatSession
from newcode.tools.registry import ToolRegistry
from newcode.tools.types import ToolCall, ToolContext, ToolResult, ToolSpec
from newcode.trace import TraceRecorder
from test_trace_loop import Provider, fields


class Write:
    spec = ToolSpec("write_file", "受控写入", {"type": "object"})

    def __init__(self):
        self.calls = 0

    def run(self, arguments, context):
        self.calls += 1
        (context.workspace_root / "out.txt").write_text("ok", encoding="utf-8")
        return ToolResult.success(self.spec.name, {"body": "SECRET"})


def make_loop(tmp_path, batches, *tools, allow=False, **options):
    registry = ToolRegistry()
    for tool in tools:
        registry.register(tool)
    confirmations = []
    confirmer = CliPermissionConfirmer(
        input_func=lambda prompt: confirmations.append(prompt) or ("o" if allow else "n"),
        output=StringIO(),
    )
    return AgentLoop(provider=Provider(batches), registry=registry, session=ChatSession(),
                     tool_context=ToolContext(tmp_path),
                     permission_manager=PermissionManager(confirmer=confirmer), **options), confirmations


def write_call():
    return ToolCall("SECRET", "write_file", {"path": "out.txt", "content": "SECRET"})


def run(loop, recorder=None, **kwargs):
    recorder = recorder or TraceRecorder()
    with recorder.capture(loop.session) as trace:
        events = list(loop.run("SECRET", trace=trace, **kwargs))
    report = recorder.history[-1]
    assert "SECRET" not in repr(report)
    assert len(fields(report, "agent.terminal")) == 1
    return events, report


def show(label, report, count):
    summary = {
        "proposals": len(fields(report, "tool.proposed")),
        "denials": sum(f["decision"] == "deny" for f in fields(report, "permission.decision")),
        "entered": len(fields(report, "tool.enter")),
        "actual_calls": count,
        "returns": [(f["iteration"], f["index"], f["ok"]) for f in fields(report, "tool.return")],
        "terminal": fields(report, "agent.terminal")[0]["reason"],
        "capture": report.capture_completeness, "lost": report.lost,
        "persistence": report.persistence_status,
    }
    print(label, summary)


def test_b_denied_then_final(tmp_path):
    write = Write()
    loop, confirmations = make_loop(tmp_path, [[ToolCallEvent([write_call()])], [TextDelta("done")]], write)
    events, report = run(loop)
    assert isinstance(events[-1], AgentFinalAnswer)
    assert len(confirmations) == 1 and write.calls == 0 and not (tmp_path / "out.txt").exists()
    assert len(loop.provider.requests) == 2
    assert len(fields(report, "tool.proposed")) == 1 and not fields(report, "tool.enter")
    assert fields(report, "permission.decision")[0]["decision"] == "deny"
    assert fields(report, "confirmation.end")[0]["state"] == "denied"
    assert fields(report, "call.closed")[0]["state"] == "permission"
    assert report.capture_completeness == "complete"
    show("B", report, write.calls)


def test_mode_denies_entire_batch(tmp_path):
    tool = Write()
    calls = [write_call(), write_call()]
    loop, confirmations = make_loop(tmp_path, [[ToolCallEvent(calls)]], tool)
    _, report = run(loop, mode=AgentMode.PLAN)
    assert not confirmations and not tool.calls
    assert [f["state"] for f in fields(report, "call.closed")] == ["mode", "batch_skipped"]


def test_workspace_sandbox_and_unknown(tmp_path):
    tool = Write()
    calls = [ToolCall("x", "write_file", {"path": "../escape"}), ToolCall("x", "SECRET")]
    loop, confirmations = make_loop(tmp_path, [[ToolCallEvent(calls)], [TextDelta("ok")]], tool)
    _, report = run(loop)
    assert not confirmations and not tool.calls
    assert fields(report, "permission.decision")[0]["layer"] == "workspace_sandbox"
    assert [f["state"] for f in fields(report, "call.closed")] == ["permission", "unknown_tool"]


def test_mixed_search_early_exit(tmp_path):
    from newcode.tools.web_search import DeepSeekSearchTool, SEARCH_TOOL

    attempted = []
    search = DeepSeekSearchTool(lambda question: attempted.append(question))
    write = Write()
    calls = [ToolCall("x", SEARCH_TOOL, {}), write_call()]
    loop, confirmations = make_loop(tmp_path, [[ToolCallEvent(calls)]], search, write)
    events, report = run(loop)
    assert isinstance(events[-1], AgentFinalAnswer)
    assert not confirmations and not attempted and not write.calls
    assert [f["state"] for f in fields(report, "call.closed")] == ["mixed_search"] * 2


def test_hard_policy_stops_before_confirmation(tmp_path):
    class Command(Write):
        spec = ToolSpec("run_command", "不可调用", {"type": "object"})

    command = Command()
    call = ToolCall("x", "run_command", {"command": "shutdown /s"})
    loop, confirmations = make_loop(tmp_path, [[ToolCallEvent([call])], [TextDelta("done")]], command)
    _, report = run(loop)
    assert not command.calls and not confirmations
    assert fields(report, "permission.decision")[0]["layer"] == "hard_denylist"
