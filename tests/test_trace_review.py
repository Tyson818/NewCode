"""独立审查发现的故障、早退和宿主扩展边界。"""
from io import StringIO
from threading import Event

import pytest

from newcode.agent import AgentFinalAnswer, AgentStopped
from newcode.agent.events import AgentTextDelta
from newcode.agent.scheduler import ToolScheduler
from newcode.cli import run_conversation
from newcode.context.manager import ContextManager
from newcode.permissions.confirmer import CliPermissionConfirmer, DenyByDefaultConfirmer
from newcode.permissions.manager import PermissionManager
from newcode.providers.base import FinishReasonEvent, ProviderError, TextDelta, ToolCallEvent
from newcode.session import ChatSession
from newcode.tools.types import ToolContext, ToolResult
from newcode.trace import CallRef, TaskLink, TraceRecorder, Turn, emit
from test_trace_loop import Provider, fields
from test_trace_permissions import Write, make_loop, write_call


def writing_loop(path):
    tool = Write()
    loop, confirmations = make_loop(path, [[ToolCallEvent([write_call()])], [TextDelta("done")]],
                                    tool, allow=True)
    return loop, tool, confirmations


@pytest.mark.parametrize("fault", ["claim", "reference", "after_write"])
def test_observer_exception_never_changes_business(tmp_path, monkeypatch, fault):
    loop, tool, prompts = writing_loop(tmp_path)
    rec = TraceRecorder()

    def fail(*args, **kwargs):
        raise RuntimeError("SECRET")

    if fault == "claim":
        monkeypatch.setattr(Turn, "claim", fail)
    elif fault == "reference":
        monkeypatch.setattr(CallRef, "__init__", fail)
    else:
        original = CallRef.emit

        def broken(self, kind, *args, **kwargs):
            if kind == "tool.return":
                fail()
            return original(self, kind, *args, **kwargs)
        monkeypatch.setattr(CallRef, "emit", broken)
    with rec.capture(loop.session) as turn:
        events = list(loop.run("write", trace=turn))
    assert isinstance(events[-1], AgentFinalAnswer)
    assert tool.calls == len(prompts) == 1
    assert (tmp_path / "out.txt").read_text(encoding="utf8") == "ok"
    assert len(loop.provider.requests) == 2
    assert sum(m.role == "tool" for m in loop.session.messages) == 1
    assert rec.history[-1].lost > 0 and rec.history[-1].capture_completeness == "partial"
    assert "SECRET" not in repr(rec.history)


@pytest.mark.parametrize("stop,expected", [
    ("length", "provider_output_truncated"),
    ("content_filter", "provider_content_filtered"),
    ("other", "provider_finish_reason_unsupported"),
    ("error", "provider_error"),
    ("cancel", "user_cancelled"),
])
def test_parsed_proposals_survive_early_exit(tmp_path, stop, expected):
    flag = Event()
    sent = []

    def stream():
        calls = [write_call(), write_call()]
        sent.extend(calls)
        yield ToolCallEvent(calls)
        if stop == "error":
            raise ProviderError("SECRET")
        if stop == "cancel":
            flag.set()
            return
        yield FinishReasonEvent(stop)

    tool = Write()
    loop, prompts = make_loop(tmp_path, [stream()], tool)
    rec = TraceRecorder()
    with rec.capture(loop.session) as turn:
        events = list(loop.run("write", trace=turn, cancel_flag=flag))
    assert len(sent) == 2 and not prompts and not tool.calls
    assert isinstance(events[-1], AgentStopped)
    assert events[-1].reason.value == expected
    report = rec.history[-1]
    assert [f["index"] for f in fields(report, "tool.proposed")] == [0, 1]
    assert [f["state"] for f in fields(report, "call.closed")] == [expected] * 2
    assert [f["reason"] for f in fields(report, "agent.terminal")] == [expected]
    assert not fields(report, "worker.enter")
    assert report.capture_completeness == "complete"


@pytest.mark.parametrize("off", [True, False])
def test_scheduler_override_cannot_be_bypassed(tmp_path, off):
    class Block(ToolScheduler):
        seen = 0

        def execute(self, tool_calls, execute_call, make_unknown_result):
            self.seen += 1
            raise RuntimeError("stopped")

    loop, tool, _ = writing_loop(tmp_path)
    loop.scheduler = Block(loop.registry)
    rec = TraceRecorder()
    with rec.capture(loop.session) as turn:
        events = list(loop.run("write", trace=None if off else turn))
    assert loop.scheduler.seen == 1
    assert not tool.calls and not (tmp_path / "out.txt").exists()
    assert events[-1].reason.value == "internal_error"


@pytest.mark.parametrize("answer,source", [
    ("n", "user_denied"), ("o", "user_allowed"), ("invalid", "unknown"),
    ("eof", "confirmation_interrupted"), ("disabled", "noninteractive"), ("default", "default_denied"),
])
def test_confirmation_origin_inherited_managers(tmp_path, answer, source):
    class Permissions(PermissionManager):
        def check(self, tool_call, context, tool=None):
            return super().check(tool_call, context, tool)

    class Context(ContextManager):
        def prepare(self, generator=None):
            return super().prepare(generator)

    prompts = []

    def choose(prompt):
        prompts.append(prompt)
        if answer == "eof":
            raise EOFError
        return answer

    loop, tool, _ = writing_loop(tmp_path)
    confirmer = CliPermissionConfirmer(input_func=choose, output=StringIO(), interactive=answer != "disabled")
    loop.permission_manager = Permissions(confirmer=DenyByDefaultConfirmer() if answer == "default" else confirmer)
    loop.session.add_tool_result("old", ToolResult.success("read_file", {"body": "x" * 50000}))
    loop.context_manager = Context(loop.session, tmp_path)
    rec = TraceRecorder()
    with rec.capture(loop.session) as turn:
        list(loop.run("write", trace=turn))
    report = rec.history[-1]
    assert len(prompts) == int(answer not in ("disabled", "default"))
    assert tool.calls == int(answer == "o")
    assert loop.session.context_version == 1
    assert fields(report, "artifact.externalized")[0]["count"] == 1
    assert fields(report, "confirmation.end")[0]["cause"] == source
    assert report.capture_completeness == "complete"


def test_unsupported_manager_marks_gap(tmp_path):
    class Legacy(ContextManager):
        def prepare(self, generator=None):
            return False

    loop, _, _ = writing_loop(tmp_path)
    loop.context_manager = Legacy(loop.session, tmp_path)
    rec = TraceRecorder()
    with rec.capture(loop.session) as turn:
        assert isinstance(list(loop.run("write", trace=turn))[-1], AgentFinalAnswer)
    assert rec.history[-1].capture_completeness != "complete"


def test_cli_consumer_failure_closes_before_seal(tmp_path):
    rec = TraceRecorder(origin="cli")
    provider = Provider([[TextDelta("one"), TextDelta("two")]])

    def sink(event):
        if isinstance(event, AgentTextDelta):
            raise RuntimeError("consumer failed")

    with pytest.raises(RuntimeError, match="consumer failed") as caught:
        run_conversation(provider, ChatSession(), input_func=lambda _: "hello",
                         output=StringIO(), error_output=StringIO(), tool_context=ToolContext(tmp_path),
                         trace_recorder=rec, agent_event_sink=sink)
    assert caught.value and provider.closed == 1
    report = rec.history[-1]
    assert [e.kind for e in report.events][-3:] == ["agent.terminal", "consumer.end", "trace.seal"]
    assert fields(report, "consumer.end")[0]["state"] == "exception"
    assert rec.active_count == 0


def test_eligibility_and_inherited_constraints(tmp_path):
    rec, session = TraceRecorder(max_history=1), ChatSession()
    with rec.capture(session) as unused:
        pass
    prev = unused.identity
    for action, supplied, expected in [
        ("continue", ("read_only",), ("read_only",)), ("continue", (), ("read_only",)),
        ("amend", ("verify",), ("read_only", "verify")), ("retry", (), ("read_only", "verify")),
    ]:
        loop, _ = make_loop(tmp_path, [[TextDelta("reply")]])
        loop.session = session
        with rec.capture(session, link=TaskLink(action, prev), constraints=supplied) as turn:
            list(loop.run("input", trace=turn))
        assert (turn.identity.task_id != prev.task_id) == (prev is unused.identity)
        assert turn.identity.constraints == expected
        assert turn.identity.goal_rev == prev.goal_rev + int(action == "amend")
        prev = turn.identity


def test_unclaimed_not_complete():
    rec = TraceRecorder()
    with rec.capture(ChatSession()) as turn:
        emit(turn, "agent.terminal", reason="final_answer", finish="stop")
    assert rec.history[-1].capture_completeness != "complete"


@pytest.mark.parametrize("bad", ["duplicate_open", "forged_seal", "late_action", "duplicate_enter"])
def test_invalid_lifecycle_never_complete(tmp_path, bad):
    rec = TraceRecorder()
    loop, _, _ = writing_loop(tmp_path)
    with rec.capture(loop.session) as turn:
        if bad == "duplicate_open":
            emit(turn, "trace.open")
        if bad == "forged_seal":
            emit(turn, "trace.seal", expected=77, lost=11)
        if bad == "duplicate_enter":
            original = loop.registry.get("write_file").run

            def duplicate(*args):
                emit(turn, "tool.enter", iteration=1, index=0)
                return original(*args)
            loop.registry.get("write_file").run = duplicate
        list(loop.run("write", trace=turn))
        if bad == "late_action":
            emit(turn, "iteration.begin", iteration=3)
    assert rec.history[-1].capture_completeness != "complete"


@pytest.mark.parametrize("failure", ["begin", "close"])
def test_cli_recorder_lifecycle_failure(tmp_path, monkeypatch, failure):
    rec = TraceRecorder(origin="cli")
    provider = Provider([[TextDelta("answer")]])
    inputs = iter(["hello", "/exit"])

    def fail(*args, **kwargs):
        raise RuntimeError("SECRET")

    monkeypatch.setattr(TraceRecorder if failure == "begin" else Turn, failure, fail)
    output = StringIO()
    code = run_conversation(provider, ChatSession(), input_func=lambda _: next(inputs),
                            output=output, error_output=StringIO(), tool_context=ToolContext(tmp_path),
                            trace_recorder=rec)
    assert code == 0 and len(provider.requests) == provider.closed == 1
    assert "answer" in output.getvalue() and "SECRET" not in output.getvalue()
    assert rec.refused == 1 and rec.active_count == 0 and not rec.history


def test_real_broker_timeout_distinct_from_user_denial(tmp_path):
    from newcode.application import ConfirmationBinding, SynchronousConfirmationBroker

    loop, tool, _ = writing_loop(tmp_path)
    requested = []
    broker = SynchronousConfirmationBroker(
        binding_provider=lambda req, decision, cid: ConfirmationBinding("req", cid, "call", "sid", 1),
        request_sink=lambda binding, *_: requested.append(binding),
        timeout_seconds=0.01,
    )
    loop.permission_manager = PermissionManager(confirmer=broker)
    rec = TraceRecorder()
    with rec.capture(loop.session) as turn:
        list(loop.run("write", trace=turn))
    assert not tool.calls and len(requested) == 1
    assert not broker.respond(requested[0], "o")
    assert fields(rec.history[-1], "confirmation.end")[0]["cause"] == "timeout"


def test_session_identity_change_in_place_breaks_link(tmp_path):
    from test_trace_loop import capture_reply

    session = ChatSession(session_id="first-secret")
    rec = TraceRecorder()
    previous = capture_reply(tmp_path, rec, session)
    session.session_id = "second-secret"
    current = capture_reply(tmp_path, rec, session, link=TaskLink("continue", previous))
    assert current.task_id != previous.task_id and current.generation > previous.generation
    assert "secret" not in repr(rec.history)


def test_early_close_after_multiple_proposal_events(tmp_path):
    tool = Write()
    loop, _ = make_loop(tmp_path, [[ToolCallEvent([write_call()]), ToolCallEvent([write_call()]),
                                    TextDelta("partial")]], tool)
    rec = TraceRecorder()
    with rec.capture(loop.session) as turn:
        stream = loop.run("input", trace=turn)
        for event in stream:
            if isinstance(event, AgentTextDelta):
                stream.close()
                break
    r = rec.history[-1]
    assert [e["index"] for e in fields(r, "tool.proposed")] == [0, 1]
    assert [e["state"] for e in fields(r, "call.closed")] == ["interrupted"] * 2
    assert not tool.calls and loop.provider.closed == 1
    assert r.capture_completeness == "complete"


def test_expired_reply_before_confirm_resumes(tmp_path, monkeypatch):
    from newcode.application import ConfirmationBinding, SynchronousConfirmationBroker

    now = [0.0]
    monkeypatch.setattr("newcode.application.monotonic", lambda: now[0])
    replies = []

    def reply(binding, *_):
        now[0] += 2
        replies.append(broker.respond(binding, "o"))

    broker = SynchronousConfirmationBroker(
        binding_provider=lambda req, decision, cid: ConfirmationBinding("req", cid, "call", "sid", 1),
        request_sink=reply, timeout_seconds=1,
    )
    loop, tool, _ = writing_loop(tmp_path)
    loop.permission_manager = PermissionManager(confirmer=broker)
    rec = TraceRecorder()
    with rec.capture(loop.session) as turn:
        list(loop.run("write", trace=turn))
    assert replies == [False] and not tool.calls
    assert fields(rec.history[-1], "confirmation.end")[0]["cause"] == "timeout"


def test_sdk_truncated_after_parsed_tool_call(tmp_path):
    from types import SimpleNamespace
    from newcode.config import AppConfig
    from newcode.providers.deepseek import DeepSeekProvider

    requests = []

    def offline(**kwargs):
        requests.append(kwargs)
        call = {"index": 0, "id": "SECRET", "type": "function",
                "function": {"name": "write_file", "arguments": '{"path":"out.txt","content":"SECRET"}'}}
        return iter([{"choices": [{"delta": {"tool_calls": [call]}, "finish_reason": "length"}]}])

    loop, tool, prompts = writing_loop(tmp_path)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=offline)))
    loop.provider = DeepSeekProvider(AppConfig(model="offline"), api_key="unused", client=client)
    rec = TraceRecorder()
    with rec.capture(loop.session) as turn:
        events = list(loop.run("write", trace=turn))
    report = rec.history[-1]
    assert len(requests) == 1 and not tool.calls and not prompts
    assert events[-1].reason.value == "provider_output_truncated"
    assert [e["tool"] for e in fields(report, "tool.proposed")] == ["write_file"]
    assert [e["state"] for e in fields(report, "call.closed")] == ["provider_output_truncated"]
    assert report.capture_completeness == "complete" and "SECRET" not in repr(report)


def test_partial_turn_cannot_be_resumed(tmp_path):
    from test_trace_loop import capture_reply

    rec, session = TraceRecorder(), ChatSession()
    first = capture_reply(tmp_path, rec, session, constraints=("read_only", "SECRET"))
    rec.receiver = lambda event: event.kind != "iteration.begin"
    partial = capture_reply(tmp_path, rec, session, link=TaskLink("retry", first))
    assert partial.task_id == first.task_id and partial.constraints == ("read_only",)
    assert partial.constraint_coverage == "omitted"
    assert rec.history[-1].capture_completeness == "partial"
    rec.receiver = None
    next_turn = capture_reply(tmp_path, rec, session, link=TaskLink("continue", partial))
    assert next_turn.task_id != first.task_id and next_turn.boundary == "unlinked"
    assert not next_turn.constraints and "SECRET" not in repr(rec.history)


def test_replaced_permission_check_marks_gap_without_retry(tmp_path):
    loop, tool, prompts = writing_loop(tmp_path)
    original = loop.permission_manager

    class Delegate(PermissionManager):
        def check(self, tool_call, context, tool=None):
            return original.check(tool_call, context, tool)

    loop.permission_manager = Delegate()
    rec = TraceRecorder()
    with rec.capture(loop.session) as turn:
        events = list(loop.run("write", trace=turn))
    assert isinstance(events[-1], AgentFinalAnswer)
    assert len(prompts) == tool.calls == 1
    assert (tmp_path / "out.txt").read_text(encoding="utf8") == "ok"
    assert rec.history[-1].lost > 0 and rec.history[-1].capture_completeness == "partial"
