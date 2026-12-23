from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor

from newcode.session import ChatSession
from newcode.trace import TraceRecorder, TaskLink
from test_trace_loop import capture_reply


def test_explicit_links_and_session_replacement(tmp_path):
    def capture(recorder, session, link=None):
        return capture_reply(tmp_path, recorder, session, link=link)

    recorder = TraceRecorder()
    session = ChatSession(session_id="private")
    first = capture(recorder, session)
    second = capture(recorder, session, TaskLink("continue", first))
    assert first.task_id == second.task_id and first.run_id == second.run_id
    assert first.turn_id != second.turn_id
    amended = capture(recorder, session, TaskLink("amend", second))
    assert amended.goal_rev == 2
    retry = capture(recorder, session, TaskLink("retry", amended))
    assert retry.task_id == first.task_id and retry.run_id != first.run_id
    conflict = replace(retry, goal_rev=99)
    assert capture(recorder, session, TaskLink("continue", conflict)).task_id != first.task_id
    new = capture(recorder, session)
    restored = capture(recorder, ChatSession(session_id="private"), TaskLink("continue", new))
    assert restored.generation > new.generation and restored.task_id != new.task_id
    assert "private" not in repr(recorder.history)


def test_parallel_sessions_have_independent_streams(tmp_path):
    def capture(recorder, session, link=None):
        return capture_reply(tmp_path, recorder, session, link=link)

    recorder = TraceRecorder(max_history=16)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: capture(recorder, ChatSession()), range(12)))
    assert len({item.trace_id for item in results}) == 12
    assert len({item.session_ref for item in results}) == 12
    assert len(recorder.history) == 12
    assert all([e.seq for e in r.events] == [1, 2, 3, 4, 5, 6] for r in recorder.history)
    assert all(r.capture_completeness == "complete" for r in recorder.history)
    other = TraceRecorder()
    assert capture(other, ChatSession(), TaskLink("continue", results[-1])).task_id != results[-1].task_id


def test_duplicate_use_and_wrong_session_never_merge(tmp_path):
    from newcode.agent import AgentLoop
    from newcode.providers.base import TextDelta
    from newcode.tools.types import ToolContext
    from test_trace_loop import Provider

    host = TraceRecorder()
    a, b = ChatSession(), ChatSession()
    provider = Provider([[TextDelta("ok")]] * 3)
    loop = AgentLoop(provider=provider, session=b, tool_context=ToolContext(tmp_path))
    with host.capture(a) as wrong:
        list(loop.run("first", trace=wrong))
    with host.capture(b) as turn:
        list(loop.run("second", trace=turn))
        list(loop.run("third", trace=turn))
    assert len(provider.requests) == 3
    first, second = host.history
    assert first.capture_completeness != "complete" and second.capture_completeness != "complete"
    assert not any(e.kind == "agent.terminal" for e in first.events)
    assert sum(e.kind == "agent.terminal" for e in second.events) == 1


def test_interleaved_real_workers(tmp_path):
    from threading import Barrier

    from newcode.providers.base import TextDelta, ToolCallEvent
    from test_trace_execution import Read, read
    from test_trace_permissions import make_loop, run

    recorder = TraceRecorder()
    barrier = Barrier(2, timeout=5)

    class SyncRead(Read):
        def run(self, arguments, context):
            barrier.wait()
            return super().run(arguments, context)

    def execute(path):
        tool = SyncRead()
        loop, _ = make_loop(tmp_path, [[ToolCallEvent([read(path)])], [TextDelta("ok")]], tool)
        with recorder.capture(loop.session) as turn:
            list(loop.run("input", trace=turn))
        assert tool.calls == [path]
        return turn.identity.trace_id, path

    with ThreadPoolExecutor(max_workers=2) as pool:
        paths = dict(pool.map(execute, ["ok", "missing"]))
    assert len(paths) == len(recorder.history) == 2
    for report in recorder.history:
        assert all(e.trace_id == report.identity.trace_id for e in report.events)
        assert [e.fields["ok"] for e in report.events if e.kind == "tool.return"] == [
            paths[report.identity.trace_id] == "ok"]
