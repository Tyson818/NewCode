import pytest

from newcode.agent import AgentFinalAnswer
from newcode.context.manager import ContextManager
from newcode.hooks import HookAction, HookActionType, HookEngine, HookEvent, HookRule, HookSource
from newcode.providers.base import TextDelta, ToolCallEvent
from newcode.session import ChatSession
from newcode.tools.types import ToolResult
from newcode.trace import TraceRecorder
from test_agent_loop_context import _summary
from test_trace_execution import Read, read
from test_trace_loop import fields
from test_trace_permissions import make_loop, run


def test_hook_denial_does_not_enter_worker(tmp_path):
    rule = HookRule("deny_fixture", HookEvent.BEFORE_TOOL, HookAction(HookActionType.SUBAGENT, {}),
                    HookSource.USER, deny=True)
    tool = Read()
    loop, _ = make_loop(tmp_path, [[ToolCallEvent([read("a")])], [TextDelta("done")]],
                        tool, hook_engine=HookEngine((rule,)))
    events, report = run(loop)
    assert isinstance(events[-1], AgentFinalAnswer)
    assert tool.calls == [] and not fields(report, "worker.enter")
    assert fields(report, "hook.decision")[0]["denied"]
    assert fields(report, "call.closed")[0]["state"] == "hook"


def test_externalize_before_summary_keeps_tool_facts(tmp_path, monkeypatch):
    import newcode.context.manager as manager

    class BigRead(Read):
        def run(self, arguments, context):
            self.calls.append(arguments["path"])
            return ToolResult.success("read_file", {"content": "SECRET" * 6000})

    tool = BigRead()
    loop, _ = make_loop(tmp_path, [[ToolCallEvent([read("a")])], [TextDelta(_summary())],
                                    [TextDelta("done")]], tool)
    for i in range(12):
        loop.session.add_user_message("x" * 10000 + str(i))
    loop.context_manager = ContextManager(loop.session, tmp_path, ("SECRET",))
    # 只强制第二轮达到阈值，实际外置、摘要、历史替换均走原实现。
    estimates = iter([1, manager.AUTO_THRESHOLD])
    monkeypatch.setattr(loop.context_manager.estimator, "estimate", lambda *args: next(estimates))
    _, report = run(loop)
    assert [request[2] for request in loop.provider.requests] == [True, False, True]
    assert tool.calls == ["a"] and loop.session.context_version == 2
    assert loop.session.messages[0].role == "system"
    assert fields(report, "artifact.externalized")[-1]["count"] == 1
    assert fields(report, "history.compacted")[0]["replaced"]
    kinds = [e.kind for e in report.events]
    assert kinds.index("tool.return") < kinds.index("history.compacted")
    assert "draft" not in repr(report)
    assert report.capture_completeness == "complete"


def test_manual_failure_and_business_exception(tmp_path):
    session = ChatSession()
    for i in range(12):
        session.add_user_message("x" * 10000 + str(i))
    manager = ContextManager(session, tmp_path)
    recorder = TraceRecorder()

    def broken(_):
        raise RuntimeError("SECRET")

    with recorder.capture(session) as turn:
        assert manager.manual_compact(lambda _: "invalid", trace=turn) == "failed"
        with pytest.raises(RuntimeError, match="SECRET"):
            manager.manual_compact(broken, trace=turn)
    assert session.context_version == 0 and manager.consecutive_failures == 1
    assert [e["state"] for e in fields(recorder.history[-1], "context.end")] == ["failed", "exception"]
    assert "SECRET" not in repr(recorder.history)
