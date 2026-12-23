from threading import Barrier, Event

from newcode.agent import AgentLoopConfig, StopReason
from newcode.providers.base import TextDelta, ToolCallEvent
from newcode.tools.types import ToolCall, ToolResult, ToolSpec
from newcode.trace import TraceRecorder
from test_trace_loop import fields
from test_trace_permissions import Write, make_loop, run, show, write_call


class Read:
    spec = ToolSpec("read_file", "受控读取", {"type": "object"})

    def __init__(self):
        self.calls = []

    def run(self, arguments, context):
        path = arguments["path"]
        self.calls.append(path)
        if path == "missing":
            raise FileNotFoundError("SECRET")
        return ToolResult.success("read_file", {"content": "SECRET"})


def read(path):
    return ToolCall("SECRET", "read_file", {"path": path})


def test_a_same_behavior_on_and_off(tmp_path):
    batches = [[ToolCallEvent([read("a")])], [TextDelta("reply")]]
    tool = Read()
    loop, _ = make_loop(tmp_path, batches, tool)
    baseline, _ = make_loop(tmp_path, batches, Read())
    expected = list(baseline.run("SECRET"))
    events, report = run(loop)
    assert events == expected and loop.session.messages == baseline.session.messages
    assert loop.provider.requests == baseline.provider.requests and len(loop.provider.requests) == 2
    assert tool.calls == baseline.registry.get("read_file").calls == ["a"]
    assert fields(report, "tool.return")[0]["ok"]
    assert report.capture_completeness == "complete"
    show("A", report, len(tool.calls))


def test_c_failed_then_corrected(tmp_path):
    tool = Read()
    loop, _ = make_loop(tmp_path, [[ToolCallEvent([read("missing")])], [ToolCallEvent([read("ok")])],
                                    [TextDelta("done")]], tool)
    _, report = run(loop)
    assert tool.calls == ["missing", "ok"] and len(loop.provider.requests) == 3
    assert [f["ok"] for f in fields(report, "tool.return")] == [False, True]
    assert [f["iteration"] for f in fields(report, "tool.return")] == [1, 2]
    assert report.capture_completeness == "complete"
    show("C", report, len(tool.calls))


def test_d_parallel_reverse_and_filtered_duplicate_ids(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    barrier, finished = Barrier(2, timeout=5), Event()
    returns = []

    class Parallel(Read):
        def run(self, arguments, context):
            barrier.wait()
            if arguments["path"] == "slow":
                assert finished.wait(5)
            result = super().run(arguments, context)
            returns.append(arguments["path"])
            return result

    # 快工具的真实 Future 完成后才释放慢工具，信号不依赖 Trace。
    class OrderedPool(ThreadPoolExecutor):
        def submit(self, fn, *args, **kwargs):
            future = super().submit(fn, *args, **kwargs)
            if args[-1].arguments["path"] == "fast":
                future.add_done_callback(lambda _: finished.set())
            return future

    monkeypatch.setattr("newcode.agent.scheduler.ThreadPoolExecutor", OrderedPool)

    calls = [read("slow"), write_call(), read("fast")]
    baseline, before = make_loop(tmp_path, [[ToolCallEvent(calls)], [TextDelta("done")]], Parallel(), Write())
    expected = list(baseline.run("SECRET"))
    assert len(before) == 1 and returns == ["fast", "slow"]
    finished.clear()
    returns.clear()
    read_tool, write = Parallel(), Write()
    loop, confirmations = make_loop(tmp_path, [[ToolCallEvent(calls)], [TextDelta("done")]], read_tool, write)
    events, report = run(loop)
    assert events == expected and loop.provider.requests == baseline.provider.requests
    assert loop.session.messages == baseline.session.messages
    assert len(confirmations) == 1 and not write.calls and returns == ["fast", "slow"]
    assert [f["index"] for f in fields(report, "tool.proposed")] == [0, 1, 2]
    assert [f["index"] for f in fields(report, "tool.return")] == [2, 0]
    assert len([m for m in loop.session.messages if m.role == "tool"]) == 3
    assert report.capture_completeness == "complete"
    show("D", report, len(read_tool.calls))


def test_e_recorder_failure_after_write(tmp_path):
    write = Write()
    loop, confirmations = make_loop(tmp_path, [[ToolCallEvent([write_call()])], [TextDelta("done")]],
                                    write, allow=True)
    seen = []

    def broken(event):
        if event.kind == "tool.return":
            seen.append((tmp_path / "out.txt").read_text(encoding="utf-8"))
            raise RuntimeError("SECRET")
        return True

    events, report = run(loop, TraceRecorder(receiver=broken))
    assert seen == ["ok"] and write.calls == len(confirmations) == 1
    assert len(loop.provider.requests) == 2 and events[-1].content == "done"
    assert len(fields(report, "tool.enter")) == 1
    assert report.capture_completeness == "partial" and report.lost == 1
    assert all(f["state"] == "returned" for f in fields(report, "call.closed"))
    show("E", report, write.calls)


def test_cancel_after_effect(tmp_path):
    flag = Event()

    class Cancel(Write):
        def run(self, arguments, context):
            result = super().run(arguments, context)
            flag.set()
            return result

    tool = Cancel()
    loop, _ = make_loop(tmp_path, [[ToolCallEvent([write_call(), write_call()])]], tool, allow=True)
    events, report = run(loop, cancel_flag=flag)
    assert events[-1].reason is StopReason.USER_CANCELLED
    assert (tmp_path / "out.txt").exists() and tool.calls == 1
    assert [f["state"] for f in fields(report, "call.closed")] == ["returned", "cancelled_before_run"]
    assert len(fields(report, "tool.return")) == 1


def test_iteration_limit(tmp_path):
    loop, _ = make_loop(tmp_path, [[ToolCallEvent([read("a")])]], Read(), config=AgentLoopConfig(max_iterations=1))
    events, report = run(loop)
    assert events[-1].reason is StopReason.MAX_ITERATIONS
    assert len(loop.provider.requests) == 1 and fields(report, "agent.terminal")[0]["reason"] == "max_iterations"


def test_close_at_first_visible_result_preserves_whole_batch(tmp_path):
    from newcode.agent import AgentToolResult

    tool = Read()
    loop, _ = make_loop(tmp_path, [[ToolCallEvent([read("a"), read("b")])]], tool)
    recorder = TraceRecorder()
    with recorder.capture(loop.session) as turn:
        stream = loop.run("read", trace=turn)
        for event in stream:
            if isinstance(event, AgentToolResult):
                stream.close()
                break
    report = recorder.history[-1]
    assert sorted(tool.calls) == ["a", "b"]
    assert sorted(f["index"] for f in fields(report, "tool.return")) == [0, 1]
    assert fields(report, "agent.terminal")[0]["reason"] == "interrupted"
    assert len(loop.provider.requests) == 1


def test_tool_failure_and_broken_observer_do_not_repeat_action(tmp_path, monkeypatch):
    from newcode.tools.types import ToolFailure
    from newcode.trace import Turn

    class BrokenRead(Read):
        def run(self, arguments, context):
            self.calls.append(arguments["path"])
            raise ToolFailure("invalid_arguments", "SECRET", {"key": "SECRET"})

    tool = BrokenRead()
    loop, _ = make_loop(tmp_path, [[ToolCallEvent([read("a")])], [TextDelta("done")]], tool)
    original = Turn._record

    def fail_once(self, kind, extract, values):
        if kind == "tool.enter":
            raise RuntimeError("SECRET")
        return original(self, kind, extract, values)

    monkeypatch.setattr(Turn, "_record", fail_once)
    events, report = run(loop)
    assert tool.calls == ["a"] and events[-1].content == "done"
    assert fields(report, "tool.return")[0]["code"] == "invalid_arguments"
    assert fields(report, "call.closed")[0]["state"] == "returned"
    assert report.capture_completeness == "partial" and report.lost == 1
