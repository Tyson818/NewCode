from contextlib import closing
from dataclasses import replace
from uuid import uuid4

import pytest

from newcode.trace.store import Store
from test_trace_scope import authorize
from test_trace_store import stream, rows


@pytest.mark.parametrize("missing", [0, 2, -1])
def test_late_duplicate_and_gap(tmp_path, monkeypatch, missing):
    a, = authorize(tmp_path, monkeypatch)
    batch = stream(a)
    gap = batch.pop(missing)
    with closing(Store(a)) as s:
        s.write(batch[::-1] * 2)
        assert rows(a) == [("open" if missing == -1 else "partial", len(batch))]
        s.write([gap, gap])
        assert rows(a) == [("complete", len(batch)+1)]
        s.write([replace(gap, event=replace(gap.event, event_id=uuid4()))])
        s.write([gap])
        assert rows(a) == [("damaged", len(batch)+1)]


def test_collision_across_streams(tmp_path, monkeypatch):
    a, = authorize(tmp_path, monkeypatch)
    first = stream(a)
    other = stream(a)
    other = [replace(v, identity=replace(v.identity, scope_id=first[0].identity.scope_id)) for v in other]
    other[0] = replace(other[0], event=replace(other[0].event, event_id=first[0].event.event_id))
    with closing(Store(a)) as s:
        s.write(first+other)
        assert rows(a, "select integrity from traces") == [("damaged",)] * 2


def test_late_after_seal(tmp_path, monkeypatch):
    a, = authorize(tmp_path, monkeypatch)
    batch = stream(a)
    with closing(Store(a)) as s:
        s.write(batch)
        new = replace(batch[0], event=replace(batch[0].event, seq=len(batch)+1, event_id=uuid4()))
        s.write([new])
        assert rows(a)[0][0] == "damaged"


def test_required_child_and_conflict(tmp_path, monkeypatch):
    a, = authorize(tmp_path, monkeypatch)
    parent, child = stream(a), stream(a)
    child = [replace(v, identity=replace(v.identity, scope_id=parent[0].identity.scope_id))
             for v in child]
    parent[-1] = replace(parent[-1], required=(child[0].identity.trace_id,))
    with closing(Store(a)) as s:
        s.write(parent)
        assert rows(a) == [("partial", 6)]
        s.write(child)
        assert rows(a) == [("complete", 6)] * 2
        s.write([replace(child[0], event=replace(child[0].event, event_id=uuid4()))])
        assert sorted(rows(a)) == [("damaged", 6), ("partial", 6)]


@pytest.mark.parametrize("mode,expected", [("json", "parse_json"), ("dsml", "parse_dsml"),
                                           ("unknown", "other")])
def test_parse_failure_categories(tmp_path, monkeypatch, mode, expected):
    from types import SimpleNamespace
    from newcode.config import AppConfig
    from newcode.providers.deepseek import DeepSeekProvider, DSML_TOOL_CALLS_START
    from newcode.trace.writer import Writer
    from newcode.trace import TraceRecorder
    from test_trace_review import writing_loop

    def create(**kwargs):
        call = {"index": 0, "id": "SECRET", "type": "function",
                "function": {"name": "SECRET", "arguments": "SECRET" if mode == "json" else "{}"}}
        delta = {"content": DSML_TOOL_CALLS_START + "SECRET"} if mode == "dsml" else {"tool_calls": [call]}
        return iter([{"choices": [{"delta": delta, "finish_reason": "length"}]}])

    a, = authorize(tmp_path, monkeypatch)
    loop, tool, prompts = writing_loop(a.workspace)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    loop.provider = DeepSeekProvider(AppConfig(model="offline"), api_key="unused", client=client)
    port = Writer().attach(a)
    rec = TraceRecorder(origin="cli", sink=port)
    with rec.capture(loop.session) as turn:
        list(loop.run("SECRET", trace=turn))
    port.close()
    import json
    assert not prompts and not tool.calls
    assert [json.loads(r[0])["tool"] for r in rows(a, "select payload from events where kind='tool.proposed'")] == [expected]
    assert b"SECRET" not in a.database.read_bytes()
