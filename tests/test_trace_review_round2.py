"""第二次独立审查。用文件、实际回调、业务结果和固定事件表验证观察器。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from contextvars import ContextVar, copy_context
from dataclasses import replace
from io import StringIO

import pytest

from newcode.agent import AgentFinalAnswer, AgentLoop, AgentStopped, AgentToolCallStarted
from newcode.agent.scheduler import ToolExecutionRecord, ToolScheduler
from newcode.context.manager import ContextManager
from newcode.permissions.confirmer import CliPermissionConfirmer
from newcode.permissions.manager import PermissionManager
from newcode.providers.base import TextDelta, ToolCallEvent
from newcode.session import ChatSession
from newcode.trace import TaskLink, TraceRecorder, emit
from newcode.trace import recorder
from test_trace_execution import Read, read
from test_trace_loop import capture_reply, fields
from test_trace_permissions import make_loop, write_call, Write
from test_trace_review import writing_loop


@pytest.mark.parametrize("fault", [
    "set", "get", "reset", "reset_before", "scheduler_exit", "take", "permission_read", "context_read",
    "after_write", "cancelled",
])
@pytest.mark.parametrize("enabled", [False, True])
def test_observation_faults_do_not_control_execution(tmp_path, monkeypatch, fault, enabled):
    from asyncio import CancelledError
    import newcode.tools.executor as executor

    attempts = []

    def fail(*args):
        attempts.append(fault)
        raise RuntimeError("仅观察失败")

    class Slot:
        local = ContextVar("test_slot", default=None)

        def set(self, binding):
            if fault == "set":
                fail()
            return self.local.set(binding)

        def get(self):
            if fault == "get":
                fail()
            return self.local.get()

        def reset(self, token):
            if fault == "reset_before":
                fail()
            self.local.reset(token)
            if fault == "reset" or (fault == "scheduler_exit" and (tmp_path / "out.txt").exists()):
                fail()

    def receiver(event):
        if event.kind == "tool.return" and fault == "cancelled":
            attempts.append(fault)
            raise CancelledError
        return True

    if fault in ("take", "permission_read", "context_read"):
        module = {"take": "agent.scheduler", "permission_read": "permissions.manager",
                  "context_read": "context.manager"}[fault]
        monkeypatch.setattr(f"newcode.{module}.take_observer", fail)
    elif fault == "after_write":
        original = executor.emit_call

        def broken(ref, kind, *args, **kwargs):
            if kind == "tool.return":
                fail()
            return original(ref, kind, *args, **kwargs)
        monkeypatch.setattr(executor, "emit_call", broken)
    else:
        monkeypatch.setattr(recorder, "_binding", Slot())

    loop, tool, prompts = writing_loop(tmp_path)
    if fault == "context_read":
        loop.context_manager = ContextManager(loop.session, tmp_path)
    rec = TraceRecorder(receiver=receiver)
    with rec.capture(loop.session) if enabled else nullcontext() as turn:
        events = list(loop.run("写入", trace=turn))
    assert isinstance(events[-1], AgentFinalAnswer)
    assert len(loop.provider.requests) == 2 and tool.calls == len(prompts) == 1
    assert (tmp_path / "out.txt").read_text() == "ok"
    assert [m.role for m in loop.session.messages] == ["user", "assistant", "tool", "assistant"]
    if fault == "reset_before":
        assert Slot.local.get() is None
    if enabled:
        assert attempts and rec.history[-1].lost > 0
        assert rec.history[-1].capture_completeness == "partial"


class OldCore(AgentLoop):
    def _run_core(self, user_input, *, mode, cancel_flag):
        yield from super()._run_core(user_input, mode=mode, cancel_flag=cancel_flag)


class OldExecutor(AgentLoop):
    def _execute_tool_call(self, tool_call):
        return super()._execute_tool_call(tool_call)


class OldCheck(AgentLoop):
    def _precheck_permissions(self, tool_calls, *, cancel_flag=None):
        return super()._precheck_permissions(tool_calls, cancel_flag=cancel_flag)


class OldHooks(AgentLoop):
    def _precheck_hooks(self, allowed_calls, allowed_indexes, mode):
        return super()._precheck_hooks(allowed_calls, allowed_indexes, mode)


class OldEmit(AgentLoop):
    def _emit_hook(self, event, mode, extra=None, *, hook_origin=False):
        return super()._emit_hook(event, mode, extra, hook_origin=hook_origin)


@pytest.mark.parametrize("cls", [OldCore, OldExecutor, OldCheck, OldHooks, OldEmit])
@pytest.mark.parametrize("enabled", [False, True])
def test_legacy_loop_methods_keep_contract(tmp_path, cls, enabled):
    source, tool, prompts = writing_loop(tmp_path)
    loop = cls(session=source.session, provider=source.provider, registry=source.registry,
               tool_context=source.tool_context, permission_manager=source.permission_manager)
    if cls is OldEmit:
        from newcode.hooks import HookEngine
        loop.hook_engine = HookEngine(())
    rec = TraceRecorder()
    with rec.capture(loop.session) if enabled else nullcontext() as turn:
        events = list(loop.run("写入", trace=turn))
    assert isinstance(events[-1], AgentFinalAnswer)
    assert tool.calls == len(prompts) == 1 and len(loop.provider.requests) == 2
    assert (tmp_path / "out.txt").read_text() == "ok"
    if enabled:
        assert rec.history[-1].capture_completeness == "partial"


def test_legacy_executor_business_typeerror_is_not_retried(tmp_path):
    class Failing(AgentLoop):
        def _execute_tool_call(self, call):
            super()._execute_tool_call(call)
            raise TypeError("写入之后的业务错误")

    source, tool, prompts = writing_loop(tmp_path)
    loop = Failing(session=source.session, provider=source.provider, registry=source.registry,
                   tool_context=source.tool_context, permission_manager=source.permission_manager)
    rec = TraceRecorder()
    with rec.capture(loop.session) as turn:
        events = list(loop.run("写入", trace=turn))
    assert isinstance(events[-1], AgentStopped) and events[-1].reason.value == "internal_error"
    assert tool.calls == len(prompts) == len(loop.provider.requests) == 1
    assert (tmp_path / "out.txt").read_text() == "ok"
    assert rec.history[-1].capture_completeness == "partial"


class OldParallel(ToolScheduler):
    def _execute_parallel(self, batch, execute_call):
        return [ToolExecutionRecord(i.index, i.tool_call, execute_call(i.tool_call)) for i in batch.items]


class Reverse(ToolScheduler):
    def execute(self, tool_calls, execute_call, make_unknown_result):
        records = super().execute(tool_calls[::-1], execute_call, make_unknown_result)
        return [replace(r, index=i) for i, r in enumerate(reversed(records))]


class Split(ToolScheduler):
    def execute(self, tool_calls, execute_call, make_unknown_result):
        return [replace(super(Split, self).execute([c], execute_call, make_unknown_result)[0], index=i)
                for i, c in enumerate(tool_calls)]


class Repeat(ToolScheduler):
    def execute(self, tool_calls, execute_call, make_unknown_result):
        return super().execute(tool_calls * 2, execute_call, make_unknown_result)[:len(tool_calls)]


@pytest.mark.parametrize("scheduler", [OldParallel, Reverse, Split, Repeat])
def test_original_callable_and_index_survive_scheduling(tmp_path, scheduler):
    calls = [read("ok"), read("missing")] if scheduler is not Repeat else [read("ok")]
    expected = [True, False] if len(calls) == 2 else [True]
    observations = []
    for enabled in (False, True):
        tool = Read()
        loop, _ = make_loop(tmp_path, [[ToolCallEvent(calls)], [TextDelta("完成")]], tool)
        loop.scheduler = scheduler(loop.registry)
        rec = TraceRecorder()
        with rec.capture(loop.session) if enabled else nullcontext() as turn:
            events = list(loop.run("读取", trace=turn))
        assert isinstance(events[-1], AgentFinalAnswer)
        assert sorted(tool.calls) == (["missing", "ok"] if len(calls) == 2 else ["ok", "ok"])
        observations.append((events, loop.session.messages, loop.provider.requests))
    assert observations[0] == observations[1]
    report = rec.history[-1]
    actual = [(f["index"], f["ok"]) for f in fields(report, "tool.return")]
    assert all(0 <= i < len(expected) and ok == expected[i] for i, ok in actual)
    if scheduler is Repeat:
        assert report.capture_completeness != "complete"
    else:
        assert sorted(actual) == list(enumerate(expected))
        assert report.capture_completeness == "complete"


@pytest.mark.parametrize("case", ["cloned", "alias", "previous_callback"])
def test_ambiguous_calls_never_borrow_an_index(tmp_path, case):
    class Custom(ToolScheduler):
        previous = None

        def execute(self, tool_calls, execute_call, make_unknown_result):
            if case == "cloned":
                tool_calls = [replace(c) for c in tool_calls]
            result = super().execute(tool_calls, execute_call, make_unknown_result)
            self.previous = execute_call
            return result

        def _execute_parallel(self, batch, execute_call):
            executor = self.previous if case == "previous_callback" and self.previous else execute_call
            return super()._execute_parallel(batch, executor)

    tool = Read()
    first = read("ok")
    batches = [[ToolCallEvent([first, first if case == "alias" else read("missing")])]]
    if case == "previous_callback":
        batches.append([ToolCallEvent([read("other"), read("last")])])
    loop, _ = make_loop(tmp_path, [*batches, [TextDelta("结束")]], tool)
    loop.scheduler = Custom(loop.registry)
    rec = TraceRecorder()
    with rec.capture(loop.session) as turn:
        assert list(loop.run("读取", trace=turn))[-1].content == "结束"
    assert len(tool.calls) == 2 * len(batches)
    report = rec.history[-1]
    assert report.capture_completeness == "partial"
    assert sorted(f["iteration"] for f in fields(report, "tool.return")) == (
        [1, 1] if case == "previous_callback" else [])


def test_copy_cannot_take_exact_parent_argument_even_on_same_thread(tmp_path):
    snapshots, prompts = [], []

    class Nested(PermissionManager):
        def check(self, tool_call, context, tool=None):
            snapshots.append(copy_context())
            snapshots[-1].run(super().check, tool_call, context, tool)
            return super().check(tool_call, context, tool)

    answers = iter(["n", "o"])
    loop, tool, _ = writing_loop(tmp_path)
    loop.permission_manager = Nested(confirmer=CliPermissionConfirmer(
        input_func=lambda prompt: prompts.append(prompt) or next(answers), output=StringIO()))
    rec = TraceRecorder()
    with rec.capture(loop.session) as turn:
        assert isinstance(list(loop.run("写入", trace=turn))[-1], AgentFinalAnswer)
    assert len(prompts) == 2 and tool.calls == 1
    assert [f["cause"] for f in fields(rec.history[-1], "confirmation.end")] == ["user_allowed"]
    assert rec.history[-1].capture_completeness == "complete"
    assert not snapshots[0].get(recorder._binding)


@pytest.mark.parametrize("copied", [False, True])
def test_nested_disabled_loop_cannot_claim_parent(tmp_path, copied):
    answers = iter(["n", "o"])
    prompts = []

    class Nested(PermissionManager):
        def check(self, tool_call, context, tool=None):
            if tool_call is outer:
                with ThreadPoolExecutor(1) as pool:
                    if copied:
                        pool.submit(copy_context().run, lambda: list(child.run("内层"))).result(timeout=5)
                    else:
                        list(child.run("内层"))
            return super().check(tool_call, context, tool)

    manager = Nested(confirmer=CliPermissionConfirmer(
        input_func=lambda prompt: prompts.append(prompt) or next(answers), output=StringIO()))
    outer = write_call()
    loops = []
    for path, proposal in [(tmp_path, outer), (tmp_path / "nested", write_call())]:
        path.mkdir(exist_ok=True)
        loop, _ = make_loop(path, [[ToolCallEvent([proposal])], [TextDelta("完成")]], Write())
        loop.permission_manager = manager
        loops.append(loop)
    parent, child = loops
    rec = TraceRecorder()
    with rec.capture(parent.session) as turn:
        events = list(parent.run("外层", trace=turn))
    assert isinstance(events[-1], AgentFinalAnswer) and len(prompts) == 2
    assert (tmp_path / "out.txt").exists() and not (tmp_path / "nested/out.txt").exists()
    report = rec.history[-1]
    assert [f["cause"] for f in fields(report, "confirmation.end")] == ["user_allowed"]
    assert report.capture_completeness == "complete"
    assert recorder._binding.get() is None


def test_repeated_prepare_cannot_silently_drop_context(tmp_path):
    class Twice(ContextManager):
        def prepare(self, generator=None):
            super().prepare(generator)
            return super().prepare(generator)

    loop, _ = make_loop(tmp_path, [[TextDelta("完成")]])
    loop.context_manager = Twice(loop.session, tmp_path)
    rec = TraceRecorder()
    with rec.capture(loop.session) as turn:
        assert list(loop.run("问题", trace=turn))[-1].content == "完成"
    assert rec.history[-1].capture_completeness != "complete"


@pytest.mark.parametrize("fault", [
    "denied", "timeout", "confirm_error", "invalid_cause", "sandbox_allow", "return_error",
    "double_artifact", "during_tool", "truncated_final", "final_length", "no_iteration", "late_claim",
    "default_allow", "no_followup", "success_error_limit", "success_unknown_limit",
])
def test_invalid_facts_block_continuation(tmp_path, fault):
    rec, session = TraceRecorder(), ChatSession()
    with rec.capture(session) as t:
        def at(kind, **values):
            emit(t, kind, iteration=1, index=0, **values)

        def context():
            emit(t, "context.begin", version=0, manual=False)
            for _ in range(2 if fault == "double_artifact" else 1):
                emit(t, "artifact.externalized", version=0, count=0, failures=0)
            emit(t, "context.end", version=0, state="unchanged")

        if fault != "late_claim":
            assert t.claim(session)
        emit(t, "input.accepted", size="short", kind_of_input="plain")
        if fault != "no_iteration":
            emit(t, "iteration.begin", iteration=1)
        if fault == "double_artifact":
            context()
        elif fault not in ("no_iteration", "late_claim", "final_length"):
            at("tool.proposed", tool="write_file", argument_count=1, origin="model")
            if fault == "truncated_final":
                at("call.closed", state="provider_output_truncated")
            else:
                layer = "workspace_sandbox" if fault == "sandbox_allow" else "permission_mode"
                if fault in ("denied", "timeout", "confirm_error", "invalid_cause", "default_allow"):
                    at("confirmation.begin", layer="permission_mode",
                       source="default" if fault == "default_allow" else "cli")
                    state = {"confirm_error": "error", "invalid_cause": "allowed",
                             "default_allow": "allowed"}.get(fault, "denied")
                    cause = {"confirm_error": "unknown", "timeout": "timeout",
                             "default_allow": "user_allowed"}.get(fault, "user_denied")
                    at("confirmation.end", state=state, cause=cause)
                    layer = "hitl_confirmation"
                at("permission.decision", layer=layer, decision="allow")
                for kind in ("tool.queued", "worker.enter", "tool.enter"):
                    at(kind)
                if fault == "during_tool":
                    context()
                at("tool.return", ok=True, code="execution_error" if fault == "return_error" else "none")
                at("call.closed", state="returned")
                if fault not in ("no_followup", "success_error_limit", "success_unknown_limit"):
                    emit(t, "iteration.begin", iteration=2)
        reason, finish = {
            "no_iteration": ("provider_output_truncated", "length"),
            "final_length": ("final_answer", "length"),
            "success_error_limit": ("tool_error_limit", "absent"),
            "success_unknown_limit": ("unknown_tool_limit", "absent"),
        }.get(fault, ("final_answer", "stop"))
        emit(t, "agent.terminal", reason=reason, finish=finish)
        emit(t, "consumer.end", state="exhausted")
        if fault == "late_claim":
            t.claim(session)
    report = rec.history[-1]
    following = capture_reply(tmp_path, rec, session, link=TaskLink("continue", t.identity))
    assert report.capture_completeness != "complete"
    assert following.task_id != t.identity.task_id


def test_close_at_first_tool_start_disposes_whole_batch(tmp_path):
    tool = Write()
    loop, prompts = make_loop(tmp_path, [[ToolCallEvent([write_call(), write_call()])]], tool)
    rec = TraceRecorder()
    with rec.capture(loop.session) as t:
        stream = loop.run("输入", trace=t)
        next(stream)
        assert isinstance(next(stream), AgentToolCallStarted)
        stream.close()
    report = rec.history[-1]
    assert not prompts and not tool.calls and loop.provider.closed == 1
    assert [(f["index"], f["state"]) for f in fields(report, "call.closed")] == [
        (0, "interrupted"), (1, "interrupted")]
    assert report.capture_completeness == "complete"


def test_closed_handle_reuse_invalidates_continuation(tmp_path):
    rec, session = TraceRecorder(), ChatSession()
    loop, _ = make_loop(tmp_path, [[TextDelta("一")], [TextDelta("二")]])
    loop.session = session
    with rec.capture(session, constraints=("read_only",)) as t:
        list(loop.run("第一轮", trace=t))
    snapshot = rec.history[-1]
    assert list(loop.run("第二轮", trace=t))[-1].content == "二"
    third = capture_reply(tmp_path, rec, session, link=TaskLink("continue", t.identity))
    assert rec.history[0] is snapshot and len(loop.provider.requests) == 2
    assert third.boundary == "unlinked" and third.task_id != t.identity.task_id
    assert not third.constraints and rec.refused == 1


@pytest.mark.parametrize("close,expected", [(False, "exhausted"), (True, "closed")])
def test_internal_stop_is_not_a_consumer_exception(tmp_path, close, expected):
    loop, _ = make_loop(tmp_path, [RuntimeError("业务异常")])
    rec = TraceRecorder()
    with rec.capture(loop.session) as t:
        stream = loop.run("输入", trace=t)
        next(stream)
        event = next(stream)
        assert isinstance(event, AgentStopped) and event.reason.value == "internal_error"
        if close:
            stream.close()
        else:
            assert list(stream) == []
    assert [f["state"] for f in fields(rec.history[-1], "consumer.end")] == [expected]
    assert rec.history[-1].capture_completeness == "complete"
