"""T1.2 复审反例。用独立连接检查重开前后的事件归属与写入计数。"""
from contextlib import closing
from dataclasses import replace
from time import time_ns
from uuid import uuid4

import pytest

from newcode.trace.store import DAY, Store
from newcode.trace.writer import Writer
from test_trace_persistence_round1 import change_days, facts
from test_trace_scope import authorize
from test_trace_store import rows
from test_trace_writer import submit


def deliver(binding, batch):
    port = Writer().attach(binding)
    try:
        # 固定事务边界，避免线程调度把同一组反例拆成两批。
        with port.writer.cv:
            assert len(batch) < 64 and all(submit(port, batch))
    finally:
        port.close()
        port.writer.thread.join(5)
    health = port.health()
    assert not port.writer.thread.is_alive() and health["pending"] == 0
    return health


@pytest.mark.parametrize("ahead", [0, DAY // 2, DAY + 60 * 10**9, 2 * DAY])
def test_clock_correction_then_shorter_policy(tmp_path, monkeypatch, ahead):
    b, = authorize(tmp_path, monkeypatch)
    t = time_ns()
    with closing(Store(b, clock=lambda: t + ahead)):
        assert not rows(b)
    first, second = facts(b, t), facts(b, t + 1)
    assert deliver(b, first)["committed"] == 6
    b = change_days(b, 1)
    assert deliver(b, second)["committed"] == 6
    # 旧峰值也不能对校时后才创建的短期限流生效。
    with closing(Store(b, clock=lambda: t + 2)) as s:
        assert s.write(second) == 0 and s.last_write.duplicates == 6
        assert rows(b) == [("complete", 6)] * 2
    b = change_days(b, 14)
    with closing(Store(b, clock=lambda: t + DAY + 1)):
        assert rows(b, "select trace_id from traces") == [(first[0].identity.trace_id.hex,)]
    with closing(Store(b, clock=lambda: t + 3)) as s:
        assert s.write(first + second) == 6
        assert (s.last_write.duplicates, s.last_write.expired) == (6, 6)


def test_clock_rollback_with_unpurged_expirations(tmp_path, monkeypatch):
    b, = authorize(tmp_path, monkeypatch, days=1)
    t = time_ns()
    old = [facts(b, t) for _ in range(97)]
    with closing(Store(b, clock=lambda: t)) as s:
        for batch in old:
            s.write(batch[:1])
    b = change_days(b, 14)
    with closing(Store(b, clock=lambda: t + DAY)):
        assert len(rows(b)) == 65
    # 回拨后仍有清理积压，旧前缀不能重新接受尾部。
    with closing(Store(b, clock=lambda: t + 1)) as s:
        assert len(rows(b)) == 65
        assert s.write([batch[1] for batch in old]) == len(old)
        assert s.last_write.expired == len(old)
        assert not rows(b, "select event_id from events where seq=2")
    b = change_days(b, 1)
    fresh = facts(b, t + 2)
    with closing(Store(b, clock=lambda: t + 2)) as s:
        assert s.write(fresh) == 0
    with closing(Store(b, clock=lambda: t + 3)):
        assert rows(b) == [("complete", 6)]


@pytest.mark.parametrize("positions", [(5, 6), (0, 6), (0, 1), (0, 3), (1, 4)])
def test_final_conflict_owners_and_parent(tmp_path, monkeypatch, positions):
    b, = authorize(tmp_path, monkeypatch)
    t = time_ns()
    a = facts(b, t)
    scope = a[0].identity.scope_id
    child = facts(b, t + 1, scope)
    child_id = child[0].identity.trace_id
    parent = facts(b, t + 2, scope, (child_id,))
    x = facts(b, t + 3, scope)
    identity = replace(x[0].identity, turn_id=a[0].identity.turn_id)
    event_id = child[1].event.event_id
    x0 = replace(x[0], identity=identity)
    x1 = replace(x[1], identity=identity, event=replace(x[1].event, event_id=event_id))
    with closing(Store(b)) as s:
        assert s.write(a + child[:1] + parent) == 0
    batch = child[1:]
    batch.insert(positions[0], x0)
    batch.insert(positions[1], x1)
    h = deliver(b, batch)
    assert (h["committed"], h["conflicts"], h["dropped"]) == (5, 2, 2)

    def check():
        assert dict(rows(b, "select trace_id,integrity from traces")) == {
            a[0].identity.trace_id.hex: "damaged", child_id.hex: "damaged",
            parent[0].identity.trace_id.hex: "partial",
        }
        owners = rows(b, "select event_id,trace_id,seq from events")
        assert len(owners) == 18
        assert [r[1:] for r in owners if r[0] == event_id.hex] == [(child_id.hex, 2)]

    check()
    with closing(Store(b)) as s:
        check()
        assert s.write(batch) == 2 and s.last_write.duplicates == 5
    check()


@pytest.mark.parametrize("initial", [2, 6])
@pytest.mark.parametrize("position", [0, 2, 4])
def test_stored_stream_classifies_each_envelope(tmp_path, monkeypatch, initial, position):
    b, = authorize(tmp_path, monkeypatch, days=1)
    t = time_ns()
    valid = facts(b, t)
    first = valid[0]
    stale = replace(first, opened_ns=t - 2 * DAY,
                    event=replace(first.event, utc_ns=first.event.utc_ns - 2 * DAY))
    with closing(Store(b)) as s:
        s.write(valid[:initial])
    batch = valid[2:]
    batch.insert(position, stale)
    h = deliver(b, batch)
    assert (h["committed"], h["duplicates"]) == (6 - initial, initial - 2)
    assert (h["conflicts"], h["expired"], h["failed"], h["dropped"]) == (1, 0, 0, 1)
    with closing(Store(b)):
        assert rows(b, "select integrity,received,opened_ns from traces") == [("damaged", 6, t)]
        assert rows(b, "select event_id,utc_ns from events order by seq") == [
            (v.event.event_id.hex, v.event.utc_ns) for v in valid
        ]


@pytest.mark.parametrize("old_first", [False, True])
def test_unseen_stream_filters_expired_item_individually(tmp_path, monkeypatch, old_first):
    b, = authorize(tmp_path, monkeypatch, days=1)
    t = time_ns()
    valid = facts(b, t)
    old = replace(valid[0], opened_ns=t - 2 * DAY, event=replace(
        valid[0].event, event_id=uuid4(), utc_ns=t - 2 * DAY))
    tail = valid[2:]
    h = deliver(b, [old] + tail if old_first else tail + [old])
    assert (h["expired"], h["committed"], h["dropped"]) == (1, 4, 1)
    assert rows(b, "select opened_ns,received from traces") == [(t, 4)]
    assert set(rows(b, "select event_id from events")) == {(v.event.event_id.hex,) for v in tail}
