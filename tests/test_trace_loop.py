from io import StringIO

import pytest

from newcode.agent import AgentLoop, AgentLoopConfig, AgentStopped, StopReason
from newcode.cli import run_conversation
from newcode.providers.base import ProviderError, TextDelta
from newcode.session import ChatSession
from newcode.tools.types import ToolContext
from newcode.trace import TraceRecorder


class Provider:
    def __init__(self, batches):
        self.batches = iter(batches)
        self.requests = []
        self.closed = 0

    def stream_chat(self, messages, tools=None, allow_tool_calls=True):
        self.requests.append((list(messages), tools, allow_tool_calls))
        try:
            batch = next(self.batches)
            if isinstance(batch, Exception):
                raise batch
            yield from batch
        finally:
            self.closed += 1


def capture_reply(tmp_path, recorder, session, *, link=None, constraints=()):
    provider = Provider([[TextDelta("reply")]])
    loop = AgentLoop(session=session, provider=provider, tool_context=ToolContext(tmp_path))
    with recorder.capture(session, link=link, constraints=constraints) as turn:
        events = list(loop.run("input", trace=turn))
    assert events[-1].content == "reply" and provider.closed == 1
    return turn.identity


def fields(report, kind):
    return [e.fields for e in report.events if e.kind == kind]


@pytest.mark.parametrize("failure,reason", [
    (ProviderError("SECRET"), StopReason.PROVIDER_ERROR),
    (RuntimeError("SECRET"), StopReason.INTERNAL_ERROR),
])
def test_provider_failure(tmp_path, failure, reason):
    provider = Provider([failure])
    loop = AgentLoop(session=ChatSession(), provider=provider, tool_context=ToolContext(tmp_path))
    recorder = TraceRecorder()
    with recorder.capture(loop.session) as turn:
        events = list(loop.run("SECRET", trace=turn))
    assert isinstance(events[-1], AgentStopped) and events[-1].reason is reason
    assert provider.closed == len(provider.requests) == 1
    assert [e["reason"] for e in fields(recorder.history[-1], "agent.terminal")] == [reason.value]
    assert "SECRET" not in repr(recorder.history)


@pytest.mark.parametrize("after_final", [True, False])
def test_consumer_close_before_or_after_final(tmp_path, after_final):
    provider = Provider([[TextDelta("reply")]])
    session = ChatSession()
    loop = AgentLoop(session=session, provider=provider, tool_context=ToolContext(tmp_path))
    recorder = TraceRecorder()
    with recorder.capture(session) as turn:
        stream = loop.run("hello", trace=turn)
        next(stream)
        next(stream)
        if after_final:
            next(stream)
        stream.close()
    report = recorder.history[-1]
    assert fields(report, "consumer.end")[0]["state"] == "closed"
    assert [f["reason"] for f in fields(report, "agent.terminal")] == [
        "final_answer" if after_final else "interrupted"]
    assert provider.closed == 1


def test_cli_control_commands_and_checkpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    recorder = TraceRecorder(origin="cli")
    inputs = iter(["", "/help", "hello", "/clear", "again", "exit"])
    provider = Provider([[TextDelta("done")], [TextDelta("again")]])
    output = StringIO()
    code = run_conversation(provider, ChatSession(), tool_context=ToolContext(tmp_path),
                            input_func=lambda _: next(inputs), output=output, error_output=StringIO(),
                            trace_recorder=recorder)
    assert code == 0 and len(provider.requests) == len(recorder.history) == 2
    first, second = recorder.history
    assert first.identity.generation < second.identity.generation
    assert fields(second, "checkpoint")[0]["state"] == "skipped"
    assert "done" in output.getvalue()
    assert recorder.active_count == 0


def test_checkpoint_failure_and_no_duplicate_memory(tmp_path, monkeypatch):
    from newcode.cli import _safe_checkpoint

    class Archive:
        calls = 0

        def checkpoint(self, session):
            self.calls += 1
            raise RuntimeError("SECRET")

    class Memory:
        calls = 0

        def submit(self, messages):
            self.calls += 1
            return True

    archive, memory = Archive(), Memory()
    provider = Provider([[TextDelta("reply")], [TextDelta("reply")]])
    session = ChatSession(session_id="private")
    loop = AgentLoop(session=session, provider=provider, tool_context=ToolContext(tmp_path), memory_service=memory)
    recorder = TraceRecorder()
    with recorder.capture(session) as turn:
        stream = loop.run("first", trace=turn)
        for event in stream:
            if hasattr(event, "content"):
                stream.close()
                break
        _safe_checkpoint(archive, session, turn)
    assert memory.calls == 0 and archive.calls == 1
    assert fields(recorder.history[-1], "checkpoint")[0]["state"] == "failed"
    with recorder.capture(session) as turn:
        list(loop.run("second", trace=turn))
    assert memory.calls == 1 and provider.closed == 2


def test_pre_cancel_and_weather_direct_no_model(tmp_path):
    from newcode.tools.weather import WeatherTool

    provider = Provider([])
    session = ChatSession()
    loop = AgentLoop(provider=provider, session=session, tool_context=ToolContext(tmp_path))
    if loop.registry.get("get_weather") is None:
        loop.registry.register(WeatherTool(), do_visible=True)
    recorder = TraceRecorder()
    with recorder.capture(session) as turn:
        events = list(loop.run("stop", trace=turn, cancel_flag=True))
    assert events[-1].reason is StopReason.USER_CANCELLED
    with recorder.capture(session) as turn:
        events = list(loop.run("今天天气怎么样", trace=turn))
    assert fields(recorder.history[-1], "agent.terminal")[0]["reason"] == "final_answer"
    assert provider.requests == []


def test_real_cli_skill_and_review_do_not_copy_prompts(tmp_path, monkeypatch):
    from newcode.permissions.manager import PermissionManager
    from newcode.providers.base import ToolCallEvent
    from test_cli_skills import Allow, _inputs, _load_call, _write_skill, REVIEW_AI_INPUT

    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    _write_skill(tmp_path)
    provider = Provider([[ToolCallEvent([_load_call()])], [TextDelta("loaded")],
                         [TextDelta("shared done")], [TextDelta("review done")]])
    recorder = TraceRecorder(origin="cli")
    session = ChatSession()
    code = run_conversation(
        provider, session, tool_context=ToolContext(tmp_path),
        permission_manager=PermissionManager(confirmer=Allow()),
        input_func=_inputs("load demo", "/demo", "/review", "/exit"),
        output=StringIO(), error_output=StringIO(), trace_recorder=recorder,
    )
    assert code == 0 and len(provider.requests) == 4
    assert provider.requests[2][0][-1].content.startswith("执行已激活的受控 Skill：demo")
    assert provider.requests[3][0][-1].content == REVIEW_AI_INPUT
    assert [fields(r, "input.accepted")[0]["kind_of_input"] for r in recorder.history] == [
        "plain", "skill", "review"]
    assert len({r.identity.task_id for r in recorder.history}) == 3
    assert all(r.capture_completeness == "complete" for r in recorder.history)
    assert REVIEW_AI_INPUT not in repr(recorder.history) and "demo SOP" not in repr(recorder.history)
