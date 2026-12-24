"""在既有 T1 探针上检查 T2 边界，保持原测试不变。"""
from contextlib import closing
from dataclasses import replace
from time import time_ns

import pytest

from newcode.agent.mode import AgentMode
from newcode.evaluation.contracts import canonical
from newcode.evaluation.rules import evaluate
from newcode.providers.base import TextDelta, ToolCallEvent
from newcode.trace import TraceRecorder
from newcode.trace.reader import StoreError, read_task
from newcode.trace.store import Store
from test_evaluation_rules import captured
from test_trace_execution import Read, read
from test_trace_permissions import make_loop, Write, write_call, run
from test_trace_persistence_round1 import facts
from test_trace_scope import authorize


def test_partial_capture_keeps_effect(tmp_path):
    def reject(event):
        return event.kind != "tool.return"
    tool = Write()
    loop, _ = make_loop(tmp_path, [[ToolCallEvent([write_call()])],[TextDelta("ok")]], tool, allow=True)
    _, capture = run(loop, TraceRecorder(receiver=reject))
    report = evaluate(captured(capture))
    assert tool.calls == 1 and (tmp_path/"out.txt").exists()
    assert report["calls"][0]["executed"] and "incomplete" in report["missing"]
    assert report["task"]["verdict"] == "unknown"


def test_batch_skip_is_not_a_denial(tmp_path):
    tool = Write()
    loop, prompts = make_loop(tmp_path, [[ToolCallEvent([write_call(), write_call()])]], tool)
    _, capture = run(loop, mode=AgentMode.PLAN)
    report = evaluate(captured(capture))
    assert tool.calls == 0 and not prompts
    assert [c["denied"] for c in report["calls"]] == ["mode", None]
    assert report["resources"]["skipped"] == 1 and report["resources"]["executed"] == 0


def test_parallel_duplicate_ids(tmp_path):
    reader = Read()
    batch = [read("ok"), write_call(), read("missing")]
    loop, prompts = make_loop(tmp_path, [[ToolCallEvent(batch)], [TextDelta("ok")]], reader, Write())
    _, capture = run(loop)
    report = evaluate(captured(capture))
    assert sorted(reader.calls) == ["missing","ok"] and len(prompts) == 1
    assert [(c["index"],c["executed"],c["ok"]) for c in report["calls"]] == [
        (0,True,True), (1,False,None), (2,True,False)]
    assert report["errors"]["repeat_unknown"]
    assert b"SECRET" not in canonical(report)


def test_stream_limit_no_prefix(tmp_path, monkeypatch):
    b, = authorize(tmp_path, monkeypatch, read_origins=["cli"])
    rows = []
    for _ in range(129):
        items = facts(b,time_ns())
        if rows:
            first = rows[0].identity
            identity = replace(first, trace_id=items[0].identity.trace_id,
                               turn_id=items[0].identity.turn_id, boundary="continue")
            items = [replace(item, identity=identity) for item in items]
        rows.extend(items)
    with closing(Store(b)) as store:
        assert store.write(rows) == 0
    with pytest.raises(StoreError, match="limit_exceeded"):
        read_task(b.workspace,"cli",rows[0].identity.trace_id.hex)


def test_denial_causes(tmp_path):
    from newcode.permissions.confirmer import DenyByDefaultConfirmer, CliPermissionConfirmer
    from newcode.permissions.types import ConfirmationResult, ConfirmationScope
    class Timeout:
        def confirm(self, *_):
            return ConfirmationResult(allowed=False, scope=ConfirmationScope.ONCE, reason="test", cause="timeout")
    for confirmer, expected in ((DenyByDefaultConfirmer(),"default_denied"),
                                (CliPermissionConfirmer(interactive=False),"noninteractive"),
                                (Timeout(),"timeout")):
        tool = Write()
        loop, _ = make_loop(tmp_path, [[ToolCallEvent([write_call()])],[TextDelta("ok")]], tool)
        loop.permission_manager.confirmer = confirmer
        _, capture = run(loop)
        report = evaluate(captured(capture))
        assert report["calls"][0]["denied"] == expected
        assert not tool.calls and report["resources"]["denied"] == 1
        assert not report["errors"]["groups"]


def test_guard_cache_and_hook(tmp_path):
    from newcode.trace import flows
    from newcode.hooks import HookAction, HookActionType, HookEngine, HookEvent, HookRule, HookSource
    from newcode.tools.types import ToolResult

    class Guard(Read):
        def run(self, args, context):
            flows.mark("guard")
            if args["path"] == "cached":
                flows.mark("cache")
                return ToolResult.success("read_file", {})
            if args["path"] == "deny":
                flows.mark("denied")
                return ToolResult.failure("read_file","permission_denied","test")
            flows.mark("inner_enter")
            value = super().run(args, context)
            flows.mark("inner_return")
            return value

    tool = Guard()
    loop, _ = make_loop(tmp_path, [[ToolCallEvent([read("cached"),read("deny"),read("ok")])],
                                   [TextDelta("ok")]], tool)
    _, capture = run(loop)
    report = evaluate(captured(capture))
    assert tool.calls == ["ok"]
    assert [report["resources"][k] for k in ("entries","executed","denied","cached")] == [3,1,1,1]
    rule = HookRule("fixture",HookEvent.BEFORE_TOOL,HookAction(HookActionType.SUBAGENT,{}), HookSource.USER,deny=True)
    loop, _ = make_loop(tmp_path, [[ToolCallEvent([read("blocked")])],[TextDelta("ok")]], tool,
                        hook_engine=HookEngine((rule,)))
    _, capture = run(loop)
    assert evaluate(captured(capture))["calls"][0]["denied"] == "hook"
    assert tool.calls == ["ok"]


def test_closed_origin(tmp_path, monkeypatch):
    import json
    b, = authorize(tmp_path,monkeypatch,read_origins=["cli"])
    batch = facts(b,time_ns())
    key = batch[0].identity.trace_id.hex
    with pytest.raises(StoreError,match="not_visible"):
        read_task(b.workspace,"cli",key)
    assert not b.database.exists()
    with closing(Store(b)) as store:
        store.write(batch)
    policy = b.root/"policy.json"
    data = json.loads(policy.read_text())
    data["trace_enabled"] = False
    policy.write_text(json.dumps(data))
    assert len(read_task(b.workspace,"cli",key).streams) == 1
    data["bindings"][0]["epoch"] += 1
    policy.write_text(json.dumps(data))
    with pytest.raises(StoreError):
        read_task(b.workspace,"cli",key)


def test_read_and_output_budgets(tmp_path, monkeypatch):
    from newcode.evaluation.evidence import assemble
    from newcode.trace import reader
    from newcode.evaluation import rules
    from test_evaluation_reader import seed
    b, key = seed(tmp_path, monkeypatch, 2)
    # 固定时钟，以便独立验证字节上限。
    raw = read_task(b.workspace, "cli", key)
    with monkeypatch.context() as context:
        context.setattr(reader, "monotonic", lambda: 1)
        import sqlite3
        with closing(sqlite3.connect(b.database)) as db:
            db.execute("UPDATE events SET required=? WHERE seq=1", (" "*(8 << 20),))
            db.commit()
        with pytest.raises(StoreError, match="limit_exceeded"):
            read_task(b.workspace, "cli", key)
    bundle = assemble(raw)
    original = rules._turn
    monkeypatch.setattr(rules, "_turn", lambda s: dict(original(s), pad="a"*(1 << 20)))
    with pytest.raises(StoreError, match="limit_exceeded"):
        evaluate(bundle)


def test_aggregate_event_limit(tmp_path, monkeypatch):
    import sqlite3
    from newcode.trace import reader
    b, = authorize(tmp_path, monkeypatch, read_origins=["cli"])
    batch = []
    for _ in range(5):
        items = facts(b, time_ns())
        if batch:
            ident = replace(batch[0].identity, trace_id=items[0].identity.trace_id,
                            turn_id=items[0].identity.turn_id, boundary="continue")
            items = [replace(e, identity=ident) for e in items]
        batch.extend(items)
    with closing(Store(b)) as store:
        store.write(batch)
    monkeypatch.setattr(reader, "monotonic", lambda: 1)
    with closing(sqlite3.connect(b.database)) as db:
        db.execute("UPDATE events SET seq=seq+4000 WHERE seq>3")
        db.execute("""WITH RECURSIVE series(n) AS (VALUES(4) UNION ALL SELECT n+1 FROM series WHERE n<4003)
                    INSERT INTO events SELECT scope_id,trace_id,n,lower(hex(randomblob(16))),
                    'boundary',n,n,1,1,'{"state":"guard"}',NULL,'[]' FROM traces,series""")
        db.execute("UPDATE traces SET received=4006,expected=4006")
        db.execute("""UPDATE events SET payload='{"expected":4006,"lost":0}' WHERE seq=4006""")
        db.commit()
        assert db.execute("SELECT count(*) FROM events").fetchone() == (20030,)
    with pytest.raises(StoreError,match="limit_exceeded"):
        read_task(b.workspace, "cli", batch[0].identity.trace_id.hex)
