from contextlib import closing
from dataclasses import replace
import json
import sqlite3
from time import time_ns
from uuid import uuid4

import pytest

from newcode.trace.reader import read_task, inspect
from newcode.trace.store import Store, StoreError
from test_trace_persistence_round1 import facts
from test_trace_scope import authorize
from test_trace_store import rows


def seed(tmp_path, monkeypatch, length=0, at=None):
    b, = authorize(tmp_path, monkeypatch, read_origins=["cli"])
    batch = facts(b, at or time_ns())
    ident = batch[0].identity
    events = [e.event for e in batch]
    for n in range(length):
        events.insert(-3, replace(events[2], event_id=uuid4(), kind="boundary",
                                   fields={"state": "denied" if n == 125 else "guard"}))
    events[-1] = replace(events[-1], fields={"expected":len(events), "lost":0})
    data = [replace(batch[-1 if e.kind == "trace.seal" else 0],
                    event=replace(e, seq=i, monotonic_ns=i)) for i, e in enumerate(events, 1)]
    with closing(Store(b)) as db:
        assert db.write(data) == 0
    return b, ident.trace_id.hex


def test_full_read_without_writes(tmp_path, monkeypatch):
    b, key = seed(tmp_path, monkeypatch, 130)
    before = {p:p.read_bytes() for p in b.database.parent.iterdir()}
    assert len(inspect(b.workspace, "show", key)["events"]) == 128
    stream, = read_task(b.workspace, "cli", key).streams
    assert stream.events[-3].kind == "agent.terminal"
    assert stream.events[128].fields["state"] == "denied"
    assert len(stream.events) == rows(b, "select count(*) from events")[0][0] == 136
    assert before == {p:p.read_bytes() for p in b.database.parent.iterdir()}
    for domain in ("web", "webhook"):
        with pytest.raises(StoreError, match="not_visible"):
            read_task(b.workspace, domain, key)
    policy = b.root / "policy.json"
    data = json.loads(policy.read_text())
    data["bindings"][0]["read_origins"] = []
    policy.write_text(json.dumps(data))
    with pytest.raises(StoreError, match="not_visible"):
        read_task(b.workspace, "cli", key)


def test_replace_between_reads(tmp_path, monkeypatch):
    from newcode.evaluation.evidence import read_current
    b, key = seed(tmp_path, monkeypatch)
    def swap(_):
        temp = b.database.with_suffix(".copy")
        temp.write_bytes(b.database.read_bytes())
        temp.replace(b.database)
    with pytest.raises(StoreError, match="stale"):
        read_current(b.workspace, "cli", key, swap)


def test_read_task_lock(tmp_path, monkeypatch):
    b, key = seed(tmp_path, monkeypatch)
    with closing(sqlite3.connect(b.database)) as db:
        db.execute("BEGIN EXCLUSIVE")
        with pytest.raises(StoreError, match="busy"):
            read_task(b.workspace, "cli", key)
        db.rollback()
    assert read_task(b.workspace, "cli", key).streams[0].integrity == "complete"


def test_budget_and_lost_sequence(tmp_path, monkeypatch):
    b, key = seed(tmp_path, monkeypatch)
    with closing(sqlite3.connect(b.database)) as db:
        db.execute("UPDATE events SET payload=? WHERE kind='trace.seal'", (json.dumps(dict(expected=6,lost=1)),))
        db.commit()
    with pytest.raises(StoreError, match="corrupt"):
        read_task(b.workspace, "cli", key)
    from newcode.trace import reader
    ticks = iter([0, 1])
    monkeypatch.setattr(reader, "monotonic", lambda: next(ticks, 1))
    with closing(sqlite3.connect(b.database)) as db:
        db.execute("UPDATE events SET payload=? WHERE kind='trace.seal'", (json.dumps(dict(expected=6,lost=0)),))
        db.commit()
    with pytest.raises(StoreError, match="limit_exceeded"):
        read_task(b.workspace, "cli", key)


@pytest.mark.parametrize(("sql","reason"), [
    ("UPDATE traces SET expires_ns=1", "not_visible"),
    ("UPDATE events SET payload='{}' WHERE seq=2", "corrupt"),
    ("DELETE FROM events WHERE seq=3", "corrupt"),
    ("UPDATE traces SET constraints_json='[\"SECRET\"]'", "corrupt"),
    ("PRAGMA user_version=2", "unsupported_version"),
])
def test_invalid_record(tmp_path, monkeypatch, sql, reason):
    b, key = seed(tmp_path, monkeypatch)
    with closing(sqlite3.connect(b.database)) as db:
        db.execute(sql)
        db.commit()
    with pytest.raises(StoreError, match=reason):
        read_task(b.workspace, "cli", key)
