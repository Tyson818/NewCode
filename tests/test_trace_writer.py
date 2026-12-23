from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from time import monotonic
import sqlite3
import tracemalloc

from newcode.trace import TraceRecorder
from newcode.trace.store import Store
from newcode.trace.writer import Writer
from test_trace_scope import authorize
from test_trace_store import rows, stream
from test_trace_review import writing_loop


def submit(port, batch):
    return [port.offer(v.identity, v.opened_ns, v.event, v.capture) for v in batch]


def test_parallel_isolated_ports(tmp_path, monkeypatch):
    a, b = authorize(tmp_path, monkeypatch, 2)
    w = Writer()
    ports = [w.attach(a), w.attach(b)]
    data = [stream(p.binding) for p in ports * 5]
    with ThreadPoolExecutor(4) as pool:
        assert all(all(result) for result in pool.map(submit, ports * 5, data))
    for p in ports:
        p.close()
    assert not w.thread.is_alive()
    for n, p in enumerate(ports):
        assert not p.health()["dropped"]
        assert sorted(rows(p.binding, "select trace_id from traces where integrity='complete'")) == sorted(
            (d[0].identity.trace_id.hex,) for d in data[n::2])


def test_saturation_in_flight(tmp_path, monkeypatch):
    a, = authorize(tmp_path, monkeypatch)
    started, resume = Event(), Event()
    write = Store.write
    def stalled(self, batch):
        started.set()
        assert resume.wait(5)
        return write(self, batch)
    monkeypatch.setattr(Store, "write", stalled)
    w = Writer(capacity=5, reserve=2)
    p = w.attach(a)
    data = stream(a)
    tracemalloc.start()
    try:
        assert all(submit(p, data[:3]))
        assert started.wait(3)
        start = monotonic()
        assert submit(p, [data[2], *data[3:]]) == [False, True, True, False]
        assert monotonic() - start < 0.15
        start = monotonic()
        p.close()
        assert monotonic() - start <= 0.30
        health = p.health()
        assert health["peak"] == 5 and health["dropped"] == 2 and health["loss_unknown"]
        print("peak bytes", tracemalloc.get_traced_memory()[1])
    finally:
        tracemalloc.stop()
        resume.set()
        w.thread.join(3)
    assert not w.thread.is_alive() and rows(a) == [("open", 5)]


def test_locked_database_never_replays_tool(tmp_path, monkeypatch):
    a, = authorize(tmp_path, monkeypatch)
    with closing(Store(a)):
        pass
    loop, tool, prompts = writing_loop(a.workspace)
    w = Writer()
    p = w.attach(a)
    rec = TraceRecorder(origin="cli", sink=p)
    with closing(sqlite3.connect(a.database)) as db:
        db.execute("BEGIN EXCLUSIVE")
        with rec.capture(loop.session) as turn:
            events = list(loop.run("SECRET", trace=turn))
        assert events[-1].content == "done"
        p.close()
        w.thread.join(2)
    assert p.health()["code"] == "busy" and p.health()["dropped"] > 0
    assert rec.history[-1].persistence_status == "pending"
    assert not rows(a)
    assert tool.calls == len(prompts) == 1 and len(loop.provider.requests) == 2
    assert (a.workspace / "out.txt").read_text() == "ok"


def test_real_write_and_privacy(tmp_path, monkeypatch):
    a, = authorize(tmp_path, monkeypatch)
    w = Writer()
    p = w.attach(a)
    rec = TraceRecorder(origin="cli", sink=p)
    loop, tool, prompts = writing_loop(a.workspace)
    committing, resume = Event(), Event()
    write = Store.write

    def pause(self, batch):
        def before_commit(sql):
            if sql == "COMMIT":
                committing.set()
                resume.wait(5)
        self.db.set_trace_callback(before_commit)
        return write(self, batch)

    monkeypatch.setattr(Store, "write", pause)
    try:
        with rec.capture(loop.session) as turn:
            list(loop.run("SECRET", trace=turn))
        assert committing.wait(4)
        assert p.health()["committed"] == 0 and not rows(a)
        journal = a.database.with_name(a.database.name + "-journal").read_bytes()
        assert journal and b"SECRET" not in journal and b"out.txt" not in journal
    finally:
        resume.set()
        p.close()
    assert not w.thread.is_alive()
    assert len(prompts) == tool.calls == 1
    assert rows(a, "SELECT kind FROM events ORDER BY seq") == [(k,) for k in (
        "trace.open", "input.accepted", "iteration.begin", "tool.proposed", "confirmation.begin",
        "confirmation.end", "permission.decision", "tool.queued", "worker.enter", "tool.enter",
        "tool.return", "call.closed", "iteration.begin", "agent.terminal", "consumer.end", "trace.seal")]
    assert rows(a) == [("complete", 16)]
    for f in a.database.parent.iterdir():
        raw = f.read_bytes()
        assert all(v not in raw for v in (b"SECRET", b"out.txt", b"Authorization", b"raw_arguments"))


def test_production_limits_and_validated_queue(tmp_path, monkeypatch):
    from dataclasses import replace
    from uuid import uuid4

    a, = authorize(tmp_path, monkeypatch)
    event = stream(a)[2]
    ready, release = Event(), Event()
    sizes = []
    write = Writer._write
    def slow(self, port, batch):
        sizes.append(len(batch))
        ready.set()
        assert release.wait(10)
        return write(self, port, batch)
    monkeypatch.setattr(Writer, "_write", slow)
    writer = Writer()
    p = writer.attach(a)
    assert submit(p, [replace(event, event=replace(event.event, fields={"prompt": "SECRET"}))]) == [False]
    assert submit(p, [replace(event, identity=replace(event.identity, boundary="SECRET"))]) == [False]
    assert p.pending == 0 and p.dropped == 2
    starts = [stream(a)[0] for _ in range(65)]
    def send(v, seq):
        # 每次投递使用独立的序号，排空后核对真实落库数。
        return submit(p, [replace(v, event=replace(v.event, event_id=uuid4(), seq=seq))])[0]
    tracemalloc.start()
    try:
        for seq in range(1, 961):
            assert send(event, seq)
        assert ready.wait(3)
        assert not send(event, 961)
        for start_event in starts[:-1]:
            assert send(start_event, 1)
        assert not send(starts[-1], 1)
        assert writer.outstanding == p.pending == p.peak == 1024
        assert p.dropped == 4 and p.health()["code"] == "queue_full"
        print("queue peak bytes", tracemalloc.get_traced_memory()[1])
    finally:
        tracemalloc.stop()
        release.set()
        p.close()
        writer.thread.join(8)
    assert not writer.thread.is_alive()
    assert sum(sizes) == 1024 and max(sizes) == 64
    assert rows(a, "select count(distinct event_id) from events") == [(1024,)]
    assert p.health()["committed"] == 1024 and p.health()["duplicates"] == 0
    assert b"SECRET" not in a.database.read_bytes()


def test_capture_loss_and_overflow_are_distinct(tmp_path, monkeypatch):
    from test_trace_loop import capture_reply
    from newcode.session import ChatSession

    a, = authorize(tmp_path, monkeypatch)
    writer = Writer()
    p = writer.attach(a)
    original = writer.enqueue
    def reject(port, item):
        if item.event.kind == "iteration.begin":
            return False
        return original(port, item)
    monkeypatch.setattr(writer, "enqueue", reject)
    rec = TraceRecorder(origin="cli", sink=p)
    capture_reply(a.workspace, rec, ChatSession())
    p.close()
    assert rec.history[-1].capture_completeness == "complete"
    assert rec.history[-1].persistence_status == "incomplete"
    assert rows(a, "select integrity,lost,missing from traces") == [("partial", 0, 1)]


def test_write_failure_does_not_change_permission_or_effect(tmp_path, monkeypatch):
    a, = authorize(tmp_path, monkeypatch)
    from newcode.trace.store import StoreError
    def full(self, batch):
        raise StoreError("full")
    monkeypatch.setattr(Store, "write", full)
    p = Writer().attach(a)
    rec = TraceRecorder(origin="cli", sink=p)
    loop, tool, prompts = writing_loop(a.workspace)
    with rec.capture(loop.session) as turn:
        answer = list(loop.run("SECRET", trace=turn))[-1]
    p.close()
    assert answer.content == "done" and len(loop.provider.requests) == 2
    assert len(prompts) == tool.calls == 1 and (a.workspace / "out.txt").read_text() == "ok"
    assert rec.health()["code"] == "full" and not rec.health()["committed"]
    assert rec.health()["dropped"] > 0 and not rows(a)


def test_pre_sequence_capture_gap_survives_commit(tmp_path, monkeypatch):
    from newcode.session import ChatSession
    from test_trace_loop import capture_reply
    a, = authorize(tmp_path, monkeypatch)
    p = Writer().attach(a)
    rec = TraceRecorder(origin="cli", sink=p)
    monkeypatch.setattr("newcode.trace.privacy.input_shape", lambda *args: 1 / 0)
    capture_reply(a.workspace, rec, ChatSession())
    p.close()
    assert rec.health()["capture_lost"] == 1 and rec.health()["code"] == "capture_gap"
    assert rows(a, "select integrity,lost,missing from traces") == [("partial", 1, 0)]
