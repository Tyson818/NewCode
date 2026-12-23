"""第三轮整改。复用独立复审的四组对照，业务事实由文件、请求和会话核验。"""
from contextlib import nullcontext
from dataclasses import replace

import pytest

from newcode.agent import AgentFinalAnswer, AgentIterationStarted, AgentLoop
from newcode.agent.mode import AgentMode
from newcode.agent.scheduler import ToolScheduler
from newcode.application import ConversationController
from newcode.context.manager import ContextManager
from newcode.permissions import manager
from newcode.providers.base import TextDelta, ToolCallEvent
from newcode.session import ChatSession
from newcode.tools.types import ToolResult
from newcode.trace import TaskLink, TraceRecorder, emit
from test_trace_execution import Read, read
from test_trace_loop import Provider, capture_reply, fields
from test_trace_permissions import Write, make_loop, write_call
from test_trace_review import writing_loop


@pytest.mark.parametrize("kind", ["confirmation.begin", "confirmation.end"])
def test_confirmation_helper_failure_preserves_execution(tmp_path, monkeypatch, kind):
    original = manager.emit_call
    hits = []

    def broken(ref, event, *args, **kwargs):
        if ref is not None and event == kind:
            hits.append(event)
            raise RuntimeError("确认观察助手故障")
        return original(ref, event, *args, **kwargs)

    monkeypatch.setattr(manager, "emit_call", broken)
    for enabled in (False, True):
        work = tmp_path / str(enabled)
        work.mkdir()
        loop, tool, prompts = writing_loop(work)
        rec = TraceRecorder()
        with rec.capture(loop.session) if enabled else nullcontext() as turn:
            events = list(loop.run("写入", trace=turn))
        assert hits == ([kind] if enabled else [])
        assert isinstance(events[-1], AgentFinalAnswer)
        assert len(loop.provider.requests) == 2 and len(prompts) == tool.calls == 1
        assert (work / "out.txt").read_text() == "ok"
        assert [m.role for m in loop.session.messages] == ["user", "assistant", "tool", "assistant"]
    assert rec.history[-1].capture_completeness == "partial" and rec.history[-1].lost > 0


@pytest.mark.parametrize("repeat", ["none", "current", "previous"])
def test_extra_callback_cannot_hide_an_execution(tmp_path, repeat):
    class Append(Write):
        def run(self, arguments, context):
            self.calls += 1
            with (context.workspace_root / arguments["path"]).open("a", encoding="utf8") as f:
                f.write("x")
            return ToolResult.success(self.spec.name, {})

    class VerifyTwice(ToolScheduler):
        previous = None

        def execute(self, calls, execute_call, make_unknown_result):
            records = super().execute(calls, execute_call, make_unknown_result)
            if self.previous is not None and repeat != "none":
                callback = self.previous if repeat == "previous" else execute_call
                extra = callback(calls[0])
                assert extra == records[0].result
            self.previous = execute_call
            return records

    for enabled in (False, True):
        work = tmp_path / str(enabled)
        work.mkdir()
        tool = Append()
        batches = [[ToolCallEvent([replace(write_call(), arguments={"path": path, "content": "x"})])]
                   for path in ("A", "B")]
        loop, prompts = make_loop(work, [*batches, [TextDelta("完成")]], tool, allow=True)
        loop.scheduler = VerifyTwice(loop.registry)
        rec = TraceRecorder()
        with rec.capture(loop.session) if enabled else nullcontext() as turn:
            events = list(loop.run("写入", trace=turn))
        assert events[-1].content == "完成" and len(prompts) == 2
        assert tool.calls == (2 if repeat == "none" else 3)
        assert (work / "A").read_text() == "x"
        assert (work / "B").read_text() == ("x" if repeat == "none" else "xx")
    report = rec.history[-1]
    for kind in ("tool.enter", "tool.return"):
        assert [(f["iteration"], f["index"]) for f in fields(report, kind)] == [(1, 0), (2, 0)]
    following = capture_reply(tmp_path, rec, loop.session, link=TaskLink("continue", report.identity))
    if repeat == "none":
        assert report.capture_completeness == "complete" and following.boundary == "continue"
    else:
        assert report.capture_completeness == "partial" and report.lost > 0
        assert following.boundary == "unlinked"


@pytest.mark.parametrize("case", ["original", "switch", "within", "across"])
def test_context_version_cannot_roll_back(tmp_path, case):
    loop, _ = make_loop(tmp_path, [[ToolCallEvent([read("x")])], [TextDelta("完成")]], Read())
    session = loop.session
    session.add_tool_result("old", ToolResult.success("read_file", {"data": "A" * 50000}))
    loop.context_manager = ContextManager(session, tmp_path)
    rec = TraceRecorder()
    with rec.capture(session) as turn:
        for event in loop.run("读取", trace=turn):
            if case == "switch" and isinstance(event, AgentIterationStarted) and event.iteration == 2:
                loop.context_manager = ContextManager(ChatSession(), tmp_path)
    assert isinstance(event, AgentFinalAnswer) and session.context_version == 1
    source = rec.history[-1]
    if case != "switch":
        # 以正常执行为模板，只修改第二次迭代的版本；封口和序号仍由记录器生成。
        assert source.capture_completeness == "complete"
        rec, session = TraceRecorder(), ChatSession()
        with rec.capture(session) as turn:
            assert turn.claim(session)
            iteration = 0
            for item in source.events[1:-1]:
                values = dict(item.fields)
                if item.kind == "iteration.begin":
                    iteration = values["iteration"]
                if iteration == 2 and "version" in values and (
                    case == "across" or (case == "within" and item.kind == "context.end")
                ):
                    values["version"] = 0
                emit(turn, item.kind, **values)
    report = rec.history[-1]
    versions = [e.fields["version"] for e in report.events if "version" in e.fields]
    second = {"original": [1, 1, 1], "within": [1, 1, 0]}.get(case, [0, 0, 0])
    assert versions == [0, 1, 1, *second]
    following = capture_reply(tmp_path, rec, session, link=TaskLink("continue", report.identity))
    if case == "original":
        assert report.capture_completeness == "complete" and following.boundary == "continue"
    else:
        assert report.capture_completeness != "complete" and following.boundary == "unlinked"


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("action", ["continue", "amend", "retry"])
def test_controller_rejects_sealed_handle_even_for_legacy_run(tmp_path, legacy, action):
    class OldLoop(AgentLoop):
        def run(self, user_input, *, mode, cancel_flag=None):
            return super().run(user_input, mode=mode, cancel_flag=cancel_flag)

    loop, _ = make_loop(tmp_path, [[TextDelta("一")], [TextDelta("三")]])
    second = (OldLoop if legacy else AgentLoop)(
        session=loop.session, provider=Provider([[TextDelta("二")]]), tool_context=loop.tool_context)
    rec = TraceRecorder()
    with rec.capture(loop.session, constraints=("no_network",)) as first:
        list(loop.run("第一轮", trace=first))
    snapshot = rec.history[0]
    assert snapshot.capture_completeness == "complete"
    list(ConversationController.run_agent_input(second, "第二轮", mode=AgentMode.DO, trace=first))
    with rec.capture(loop.session, link=TaskLink(action, first.identity)) as third:
        list(loop.run("第三轮", trace=third))
    assert [m.content for m in loop.session.messages if m.role == "assistant"] == ["一", "二", "三"]
    assert len(loop.provider.requests) == 2 and len(second.provider.requests) == 1
    assert len(rec.history) == 2 and rec.history[0] is snapshot
    assert third.identity.boundary == "unlinked" and third.identity.task_id != first.identity.task_id
    assert rec.refused == 1 and not third.identity.constraints
