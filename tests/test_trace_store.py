from contextlib import closing
import sqlite3
import pytest

from newcode.session import ChatSession
from newcode.trace import TraceRecorder
from newcode.trace.contract import Envelope
from newcode.trace.store import Store, StoreError
from test_trace_scope import authorize
from test_trace_loop import capture_reply


def stream(binding):
    rec = TraceRecorder(origin="cli")
    identity = capture_reply(binding.workspace, rec, ChatSession(session_id="SECRET"))
    events = rec.history[-1].events
    return [Envelope(binding.instance, binding.epoch, identity, events[0].utc_ns, e,
                     "complete" if e.kind == "trace.seal" else None) for e in events]


def rows(binding, sql="SELECT integrity,received FROM traces"):
    with closing(sqlite3.connect(binding.database.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(sql).fetchall()


def test_restart_schema_and_scope(tmp_path, monkeypatch):
    a, b = authorize(tmp_path, monkeypatch, 2)
    events = stream(a)
    with closing(Store(a)) as storage:
        assert storage.write(events) == 0
        assert rows(a) == [("complete", len(events))]
        with pytest.raises(sqlite3.IntegrityError):
            storage.db.execute("UPDATE events SET scope_id='other'")
        assert rows(a, "PRAGMA user_version") == [(1,)]
        assert "expiry" in dict(rows(a, "select name,sql from sqlite_master where type='index'"))
    with closing(Store(b)) as other:
        with pytest.raises(ValueError):
            other.write(events)
        assert rows(b) == []
    with closing(Store(a)):
        assert rows(a, "SELECT count(*) FROM events") == [(len(events),)]
    assert b"SECRET" not in a.database.read_bytes()


def test_future_and_wrong_binding(tmp_path, monkeypatch):
    a, = authorize(tmp_path, monkeypatch)
    with closing(Store(a)) as s:
        s.write(stream(a))
        s.db.execute("UPDATE meta SET epoch=7")
    with pytest.raises(StoreError, match="unsafe_scope"):
        Store(a)
    with closing(sqlite3.connect(a.database, isolation_level=None)) as db:
        db.execute("PRAGMA user_version=90")
    before = a.database.read_bytes()
    with pytest.raises(StoreError, match="unsupported_version"):
        Store(a)
    assert before == a.database.read_bytes()


def test_initial_migration_rolls_back(tmp_path, monkeypatch):
    a, = authorize(tmp_path, monkeypatch)
    def interrupt(db, binding, **kwargs):
        raise RuntimeError
    monkeypatch.setattr("newcode.trace.store._check_schema", interrupt)
    with pytest.raises(RuntimeError):
        Store(a)
    # 初始化失败时，正式路径和私有临时文件都不应残留。
    assert not a.database.exists()
    assert not list(a.database.parent.iterdir())


def test_rollback_batch(tmp_path, monkeypatch):
    a, = authorize(tmp_path, monkeypatch)
    events = stream(a)
    with closing(Store(a)) as s:
        s.write(events[:1])
        def fail(*args):
            assert rows(a) == [("open", 1)]
            raise sqlite3.OperationalError("disk full")
        with monkeypatch.context() as m:
            m.setattr("newcode.trace.store._project", fail)
            with pytest.raises(sqlite3.OperationalError):
                s.write(events[1:])
        assert rows(a) == [("open", 1)]
        s.write(events)
        assert rows(a) == [("complete", len(events))]
