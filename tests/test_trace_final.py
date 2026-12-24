"""终审核验。以实际工具回灌、独立连接和公开查询为断言依据。"""
from contextlib import closing, contextmanager, nullcontext
from contextvars import ContextVar, copy_context
import json
from time import monotonic, time_ns
from types import SimpleNamespace

import pytest

from newcode.agent import AgentFinalAnswer
from newcode.config import AppConfig
from newcode.providers.base import TextDelta, ToolCallEvent
from newcode.providers.deepseek import DeepSeekProvider
from newcode.session import ChatSession
from newcode.tools.file_tools import WriteFileTool
from newcode.tools.types import ToolCall
from newcode.trace import TraceRecorder, flows, usage
from newcode.trace.reader import inspect
from newcode.trace.store import DAY, Store
from newcode.trace.writer import Writer
from test_trace_permissions import make_loop, write_call, Write
from test_trace_persistence_round1 import change_days, facts
from test_trace_scope import authorize
from test_trace_store import rows


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("fault", ["get", "set", "reset_before", "reset_after", "sample"])
def test_usage_fault_never_changes_tool_feedback(tmp_path, monkeypatch, enabled, fault):
    out = tmp_path / "out.txt"
    triggered, calls, writes = [], [], []

    def fail(at):
        if fault == at and not triggered:
            triggered.append(at)
            raise RuntimeError("观察异常")

    class Slot:
        local = ContextVar("test_usage", default=None)

        def get(self):
            fail("get")
            return self.local.get()

        def set(self, value):
            fail("set")
            return self.local.set(value)

        def reset(self, token):
            if out.exists():
                fail("reset_before")
            self.local.reset(token)
            if out.exists():
                fail("reset_after")

    class CountWrite(WriteFileTool):
        def run(self, arguments, context):
            writes.append(1)
            return super().run(arguments, context)

    def create(**request):
        calls.append(request)
        tool = dict(name="write_file", arguments=json.dumps(dict(path="out.txt", content="ok")))
        delta = (dict(tool_calls=[dict(index=0, id="call", function=tool)])
                 if len(calls) == 1 else dict(content="done"))
        finish = "tool_calls" if len(calls) == 1 else "stop"
        return iter([dict(choices=[dict(delta=delta, finish_reason=finish)])])

    sample = usage.Request.sample
    monkeypatch.setattr(usage, "_active", Slot())
    monkeypatch.setattr(usage.Request, "sample", lambda *args: fail("sample") or sample(*args))
    loop, prompts = make_loop(tmp_path, [], CountWrite(), allow=True)
    sdk = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    loop.provider = DeepSeekProvider(AppConfig(model="deepseek-chat"), "offline", sdk)
    rec = TraceRecorder()
    with rec.capture(loop.session) if enabled else nullcontext() as turn:
        events = list(loop.run("write", trace=turn))
    assert isinstance(events[-1], AgentFinalAnswer) and events[-1].content == "done"
    assert len(calls) == 2 and len(prompts) == len(writes) == 1 and out.read_text() == "ok"
    assert [json.loads(m["content"])["ok"] for m in calls[1]["messages"] if m["role"] == "tool"] == [True]
    assert triggered == ([] if not enabled and fault == "sample" else [fault])
    assert Slot.local.get() is None
    if enabled:
        assert rec.history[-1].capture_completeness == "partial" and rec.history[-1].lost


def test_usage_binding_is_local_and_preserves_business_error(monkeypatch):
    rec = TraceRecorder()
    with rec.capture(ChatSession()) as outer, usage.active(outer):
        snapshot = copy_context()
        assert snapshot.run(usage.current)[0] is None
        assert usage.current()[0] is outer
        original = usage._active
        with monkeypatch.context() as patch:
            def fail(value):
                raise RuntimeError("绑定失败")
            patch.setattr(usage, "_active", SimpleNamespace(get=original.get, set=fail, reset=original.reset))
            with pytest.raises(LookupError, match="原业务异常"), usage.active(None):
                assert usage.current()[0] is None
                raise LookupError("原业务异常")
        assert usage.current()[0] is outer
    assert snapshot.run(usage.current)[0] is None


@pytest.mark.parametrize("values,conflict", [
    ((None, 20, 90, 60, 40, 5), True),
    ((None, 20, 121, 60, 40, 5), True),
    ((100, None, 120, None, None, 25), True),
    ((None, None, 60, 60, None, 1), True),
    ((None, 20, 120, 60, 40, 5), False),
    ((None, None, 120, None, 40, 5), False),
    ((100, None, 120, None, None, 20), False),
])
def test_partial_usage_bounds(values, conflict):
    prompt, completion, total, hit, miss, reasoning = values
    acc = usage.Accumulator()
    acc.update(dict(prompt_tokens=prompt, completion_tokens=completion, total_tokens=total))
    acc.update(dict(prompt_cache_hit_tokens=hit, prompt_cache_miss_tokens=miss,
                    completion_tokens_details=dict(reasoning_tokens=reasoning)))
    result = acc.result()
    prices = [("deepseek-chat", 0, 10, 1, "CNY", (("hit", "1"), ("miss", "2"), ("output", "5")))]
    cost = usage.cost(result, "deepseek-chat", prices, 1)
    summary = usage.totals([SimpleNamespace(kind="request.end", fields=dict(request="x", **result, **cost))])
    if conflict:
        assert result["quality"] == "conflict" and not cost
        assert summary["reported"] is summary["estimates"] is None
        assert summary["cost_missing"] == summary["total_missing"] == 1
    else:
        assert result["quality"] == "partial"
        assert [summary["reported"].get(k) for k in usage.TOKENS] == list(values)
        assert summary["estimates"] == ({"CNY": "0.00024"} if completion else None)


def test_read_time_expiry_applies_to_every_projection(tmp_path, monkeypatch):
    b, = authorize(tmp_path, monkeypatch, read_origins=["cli"])
    now = time_ns()
    start = now - 3 * DAY
    child = facts(b, start + 100)
    ref = child[0].identity
    parent = facts(b, start, ref.scope_id, (ref.trace_id,))
    for days, at, batch in [(14, start, parent), (1, start + 100, child)]:
        with closing(Store(change_days(b, days), clock=lambda: at)) as db:
            assert db.write(batch) == 0
    change_days(b, 14)
    left, right = rows(b, "SELECT integrity,expires_ns FROM traces ORDER BY opened_ns")
    assert left[0] == right[0] == "complete" and left[1] > now > right[1]
    before = b.database.read_bytes()
    assert inspect(b.workspace, "status")["domains"]["cli"]["visible"] == {"partial": 1}
    listed, = inspect(b.workspace, "list")["traces"]
    shown = inspect(b.workspace, "show", parent[0].identity.trace_id.hex)
    assert listed["integrity"] == shown["integrity"] == "partial" and shown["task_times"] is None
    assert b.database.read_bytes() == before


@contextmanager
def writing(binding):
    # 查询只在独立写线程排空后进行。限时关闭另由生产预算用例验证。
    port = Writer().attach(binding)
    try:
        yield port
    finally:
        port.close(deadline=monotonic() + 10)
    assert port.health()["code"] == "ok"


def test_resolved_links_beyond_display_limit(tmp_path, monkeypatch):
    b, = authorize(tmp_path, monkeypatch, read_origins=["cli"])
    with writing(b) as port:
        rec = TraceRecorder(origin="cli", sink=port)
        with flows.flow("skill", recorder=rec) as parent:
            for _ in range(21):
                with flows.flow("hook", ticket=flows.dispatch("hook")):
                    pass
    assert rows(b, "SELECT count(*) FROM traces WHERE integrity='complete'") == [(22,)]
    data = inspect(b.workspace, "show", parent.identity.trace_id.hex)
    assert len(data["children_latest"]) == 20 and data["unresolved_dispatches"] == 0


def test_lost_relation_does_not_make_child_foreground(tmp_path, monkeypatch):
    b, = authorize(tmp_path, monkeypatch, read_origins=["cli"])
    with writing(b) as port:
        rec = TraceRecorder(origin="cli", sink=port, receiver=lambda e: e.kind != "relation")
        with flows.flow("skill", recorder=rec) as parent:
            ticket = flows.dispatch("subagent")
        loop, _ = make_loop(b.workspace, [[TextDelta("done")]])
        assert list(flows.child_events(loop, "child", ticket))[-1].content == "done"
    assert rows(b, "SELECT lost FROM traces WHERE integrity='partial'") == [(1,)]
    assert inspect(b.workspace, "show", parent.identity.trace_id.hex)["unresolved_dispatches"] == 1
    assert inspect(b.workspace, "list")["traces"] == []


@pytest.mark.parametrize("policy", [True, False])
def test_distinct_denial_sources(tmp_path, monkeypatch, policy):
    b, = authorize(tmp_path, monkeypatch, read_origins=["cli"])
    tool = Write()
    call = ToolCall("x", "write_file", {"path": "../escape"}) if policy else write_call()
    loop, prompts = make_loop(b.workspace, [[ToolCallEvent([call])], [TextDelta("done")]], tool)
    with writing(b) as port:
        rec = TraceRecorder(origin="cli", sink=port)
        with rec.capture(loop.session) as turn:
            list(loop.run("write", trace=turn))
    assert tool.calls == 0 and len(prompts) == int(not policy)
    data = inspect(b.workspace, "show", turn.identity.trace_id.hex)
    assert data["permissions"] == dict(policy_deny=int(policy), user_deny=int(not policy),
                                       confirmations=len(prompts))
