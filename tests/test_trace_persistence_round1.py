"""独立构造事件，不依赖 Recorder 的完整性结论。"""
from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event
from time import time_ns
from uuid import uuid4

import pytest

from newcode.trace.contract import Envelope
from newcode.trace.policy import load_binding
from newcode.trace.store import DAY, Store, StoreError
from newcode.trace.types import Identity, TraceEvent
from newcode.trace.writer import Writer
from test_trace_lifecycle import cli
from test_trace_scope import authorize
from test_trace_store import rows
from test_trace_writer import submit


def facts(b, at, scope=None, required=()):
    i = Identity(scope or uuid4(), "cli", uuid4(), 1, uuid4(), uuid4(), 1,
                 uuid4(), uuid4(), "new", (), "unavailable", True)
    events = [
        ("trace.open", {}),
        ("input.accepted", {"size": "short", "kind_of_input": "plain"}),
        ("iteration.begin", {"iteration": 1}),
        ("agent.terminal", {"reason": "final_answer", "finish": "stop"}),
        ("consumer.end", {"state": "exhausted"}),
        ("trace.seal", {"expected": 6, "lost": 0}),
    ]
    return [Envelope(b.instance, b.epoch, i, at, TraceEvent(uuid4(), i.trace_id, k, kind, k,
                     at + k, fields), "complete" if k == 6 else None, required if k == 6 else ())
            for k, (kind, fields) in enumerate(events, 1)]


def change_days(b, days):
    p = b.root / "policy.json"
    config = json.loads(p.read_text())
    config["bindings"][0]["days"] = days
    p.write_text(json.dumps(config))
    return load_binding(b.workspace)


@pytest.mark.parametrize("rollback", [False, True])
def test_old_expiry_survives_reopen_and_extension(tmp_path, monkeypatch, rollback):
    b, = authorize(tmp_path, monkeypatch, days=1)
    t = time_ns()
    batch = facts(b, t)
    with closing(Store(b, clock=lambda: t)) as s:
        s.write(batch)
    b = change_days(b, 14)
    with closing(Store(b, clock=lambda: t + DAY)):
        assert rows(b) == []
    now = t + (100 if rollback else DAY + 100)
    with closing(Store(b, clock=lambda: now)) as s:
        assert s.write(batch) == 6
    assert not rows(b) and not rows(b, "select * from events")


def test_logical_expiry_before_cleanup_and_older_active_parent(tmp_path, monkeypatch):
    b, = authorize(tmp_path, monkeypatch)
    now = t = time_ns()
    child = facts(b, t)
    ref = child[0].identity
    parent = facts(b, t - DAY // 24, ref.scope_id, (ref.trace_id,))
    with closing(Store(b, clock=lambda: now)) as s:
        s.write(parent[:2])
    b = change_days(b, 1)
    with closing(Store(b, clock=lambda: now)) as s:
        for index in range(32):
            s.write(facts(b, t - 100 + index))
        s.write(child)
    b = change_days(b, 14)
    with closing(Store(b, clock=lambda: now)) as s:
        now += DAY
        s.write(parent[2:])
        assert rows(b, "select integrity from traces where expires_ns > %d" % now) == [("partial",)]
        now -= DAY
        s.write([])
        assert s.write(child) == 6
        assert s.write(parent) == 0
    assert rows(b) == [("partial", 6)]


def test_turn_collision_preserves_original_and_damages_owners(tmp_path, monkeypatch):
    b, = authorize(tmp_path, monkeypatch)
    t = time_ns()
    one = facts(b, t)
    other = facts(b, t, one[0].identity.scope_id)
    healthy = facts(b, t)
    with closing(Store(b)) as s:
        s.write(one + other)
    x = one[0]
    new = uuid4()
    conflict = replace(x, identity=replace(x.identity, trace_id=new),
                       event=replace(x.event, trace_id=new))
    second = replace(conflict, event=replace(conflict.event, event_id=other[0].event.event_id))
    with closing(Store(b)) as s:
        assert s.write([conflict, second] + healthy) == 2
    assert sorted(rows(b)) == [("complete", 6), ("damaged", 6), ("damaged", 6)]
    assert rows(b, "select count(distinct event_id) from events") == [(18,)]


def test_commit_stats_use_independent_rows(tmp_path, monkeypatch):
    b, = authorize(tmp_path, monkeypatch)
    batch = facts(b, time_ns())
    x = batch[1]
    bad = replace(x, event=replace(x.event, event_id=uuid4(),
                  fields=dict(x.event.fields, size="medium")))
    p = Writer().attach(b)
    assert all(submit(p, batch + batch + [bad]))
    p.close()
    p.writer.thread.join(3)
    h = p.health()
    assert set(rows(b, "select event_id from events")) == {(v.event.event_id.hex,) for v in batch}
    assert rows(b) == [("damaged", 6)]
    assert h["committed"] == 6 and h["dropped"] == 1 and h["code"] != "ok"
    assert (h["duplicates"], h["conflicts"], h["failed"]) == (6, 1, 0)


def test_commit_failure_never_publishes_staged_counts(tmp_path, monkeypatch):
    b, = authorize(tmp_path, monkeypatch)
    batch = facts(b, time_ns())
    with closing(Store(b)) as s:
        s.write(batch[:1])
    entered, resume = Event(), Event()
    write = Store.write

    def fail_commit(self, group):
        def authorize_sql(action, arg, *_):
            if action == sqlite3.SQLITE_TRANSACTION and arg == "COMMIT":
                entered.set()
                resume.wait(5)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        self.db.set_authorizer(authorize_sql)
        return write(self, group)

    monkeypatch.setattr(Store, "write", fail_commit)
    p = Writer().attach(b)
    try:
        assert all(submit(p, batch)) and entered.wait(4)
        assert p.health()["committed"] == 0 and rows(b) == [("open", 1)]
    finally:
        resume.set()
        p.close()
        p.writer.thread.join(3)
    h = p.health()
    assert rows(b) == [("open", 1)]
    assert h["committed"] == h["duplicates"] == 0
    assert h["dropped"] == h["failed"] == 6


@pytest.mark.parametrize("phase", ["initialize", "connect"])
def test_concurrent_first_open(tmp_path, monkeypatch, phase):
    b, = authorize(tmp_path, monkeypatch, days=1)
    t = time_ns()
    batch = facts(b, t)
    # 分别暂停在初始化事务内和正式连接前，第二个进程须能独立提交。
    code = """
import sqlite3
from pathlib import Path
from newcode.trace.policy import load_binding
from newcode.trace.store import Store
from test_trace_persistence_round1 import facts, time_ns
import sys
import newcode.trace.store as store
target, attr = (store, "_initialize") if sys.argv[1] == "initialize" else (sqlite3, "connect")
original = getattr(target, attr)
def pause(*args, **kwargs):
    setattr(target, attr, original)
    print('ready', flush=True)
    input()
    return original(*args, **kwargs)
setattr(target, attr, pause)
b = load_binding(Path.cwd())
s = Store(b)
assert s.write(facts(b, time_ns())) == 0
s.close()
"""
    root = Path(__file__).resolve().parents[1]
    home = str(b.root.parent.parent)
    env = dict(os.environ, HOME=home, USERPROFILE=home,
               PYTHONPATH=os.pathsep.join(map(str, (root, root / "tests"))))
    with subprocess.Popen([sys.executable, "-B", "-c", code, phase], cwd=b.workspace, env=env,
                          text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        try:
            assert child.stdout.readline().strip() == "ready"
            if phase == "initialize":
                assert not b.database.exists()
            p = Writer().attach(b)
            assert all(submit(p, batch))
            p.close()
            p.writer.thread.join(3)
        finally:
            child.communicate("\n", timeout=15)
    assert child.returncode == 0 and p.health()["committed"] == 6, p.health()
    with closing(Store(b)) as s:
        assert rows(b) == [("complete", 6)] * 2
        new = uuid4()
        x = batch[0]
        conflict = replace(x, identity=replace(x.identity, trace_id=new),
                           event=replace(x.event, trace_id=new))
        assert s.write([conflict] + batch) == 1
        assert sorted(rows(b)) == [("complete", 6), ("damaged", 6)]
    b = change_days(b, 14)
    with closing(Store(b, clock=lambda: time_ns() + DAY)):
        assert not rows(b)
    with closing(Store(b, clock=lambda: t)) as s:
        assert s.write(batch) == len(batch)
        assert not rows(b, "pragma foreign_key_check") and not rows(b)


def test_unknown_empty_file_is_not_adopted(tmp_path, monkeypatch):
    b, = authorize(tmp_path, monkeypatch)
    b.check(create=True)
    b.database.touch(mode=0o600)
    with pytest.raises(StoreError, match="unsupported_version"):
        Store(b)
    assert b.database.read_bytes() == b""


def test_cli_rejects_original_link(tmp_path, monkeypatch):
    b, = authorize(tmp_path, monkeypatch)
    alias = tmp_path / "alias"
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(b.workspace), str(alias))
    else:
        alias.symlink_to(b.workspace, target_is_directory=True)
    app, _, _ = cli(alias)
    assert not app.owns_resource("trace") and not b.database.parent.exists()


def test_real_full_keeps_prior_transactions(tmp_path, monkeypatch):
    b, = authorize(tmp_path, monkeypatch, budget=512 << 10)
    t = time_ns()
    with closing(Store(b)) as s:
        for n in range(128):
            batch = facts(b, t + n)
            try:
                s.write(batch)
            except sqlite3.OperationalError as exc:
                assert "full" in str(exc).lower()
                break
        else:
            pytest.fail("未触发 SQLite 页数上限")
    assert rows(b, "pragma integrity_check") == [("ok",)]
    assert rows(b, "select count(*) from events") == [(6 * n,)]
    assert rows(b) == [("complete", 6)] * n
    assert sum(p.stat().st_size for p in b.database.parent.iterdir()) <= b.budget


def test_lost_commit_confirmation_is_unknown(tmp_path, monkeypatch):
    b, = authorize(tmp_path, monkeypatch)
    connect = sqlite3.connect

    class LostReply(sqlite3.Connection):
        def commit(self):
            has_data = self.execute("select count(*) from events").fetchone()[0]
            super().commit()
            if has_data:
                raise sqlite3.OperationalError("模拟提交确认丢失")

    def connect_writer(*args, **kwargs):
        return connect(*args, **kwargs, factory=LostReply)

    with monkeypatch.context() as m:
        m.setattr(sqlite3, "connect", connect_writer)
        p = Writer().attach(b)
        assert all(submit(p, facts(b, time_ns())))
        p.close()
        p.writer.thread.join(3)
    assert rows(b) == [("complete", 6)]
    h = p.health()
    assert h["loss_unknown"] and h["code"] == "unknown"
    assert h["committed"] == h["failed"] == h["dropped"] == 0
