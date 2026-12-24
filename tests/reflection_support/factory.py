"""仅供隔离复核。真正的任务执行与独立检查发生在宿主侧。"""
from dataclasses import replace
import json
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4
from newcode.agent import AgentLoopConfig

from newcode.evaluation.contracts import (Action, CheckReceipt, Criterion, GoalContract,
                                          RunManifest, canonical, digest)
from newcode.evaluation.evidence import Observations, assemble, turns
from newcode.evaluation.rules import evaluate
from newcode.providers.base import TextDelta, ToolCallEvent
from newcode.reflection.contracts import Decision, Commitment, Material, Provenance, StrategyFact
from newcode.reflection.source import _review, inspect, policy
from newcode.tools.file_tools import ReadFileTool, ReplaceInFileTool, WriteFileTool
from newcode.tools.types import ToolCall, ToolResult, ToolSpec
from newcode.trace import TraceRecorder, evidence
from newcode.trace.reader import read_task
from newcode.trace.writer import Writer
from test_trace_permissions import make_loop
from test_trace_scope import authorize


def setup(tmp_path, monkeypatch, mode="auto"):
    b, = authorize(tmp_path, monkeypatch, read_origins=["cli"])
    path = b.root / "reflection-policy.json"
    path.write_text(json.dumps(dict(version=1, enabled=True, bindings=[
        dict(instance=b.instance.hex, epoch=b.epoch, generation=1, origin="cli", mode=mode)])))
    path.chmod(0o600)
    access = policy(b.workspace)
    assert access
    return b, access


class Check:
    spec = ToolSpec("run_command", "受控断言", {"type": "object"})

    def __init__(self):
        self.checked = []

    def run(self, arguments, context):
        evidence.command("attempt", "pytest")
        actual = (context.workspace_root / "item.txt").read_text()
        self.checked = [actual.startswith("done"), actual.endswith("ok"), len(actual) == 7]
        assert all(self.checked)
        evidence.command("returned", "pytest", SimpleNamespace(returncode=0), "3 passed in 0.1s")
        return ToolResult.success(self.spec.name, {})


class Replace(ReplaceInFileTool):
    def __init__(self):
        self.matches = []

    def run(self, arguments, context):
        result = super().run(arguments, context)
        self.matches.append(1 if result.ok else result.error.details["matches"])
        return result


def execute(b, case, audit=None):
    parts = case.split()
    kind = parts[0]
    path = b.workspace / "item.txt"
    path.write_text("one old\ntwo old")
    count = 1
    if kind == "repeat":
        count = 3 if "triple" in parts or "third" in parts else 2
    if "twice" in parts:
        count = 2
    steps = []
    probe, edit = Check(), Replace()
    if kind in ("repeat", "repair", "single"):
        steps = [("replace_in_file", dict(path=path.name, old_text="none" if "zero" in parts else "old",
                                          new_text="ok"))] * count
        if kind == "repair":
            steps.append(("replace_in_file", dict(path=path.name, old_text="one old", new_text="one ok")))
    if kind in ("verify", "plain_write", "denied"):
        steps.append(("write_file", dict(path=path.name, content="done ok")))
        if kind == "verify":
            steps.append(("run_command", dict(command="pytest")))
    if kind == "read":
        steps.append(("read_file", dict(path=path.name)))
    batches = [[ToolCallEvent([ToolCall(str(i), name, args)])] for i, (name, args) in enumerate(steps)]
    loop, confirmations = make_loop(b.workspace, batches + [[TextDelta("done")]], probe, edit,
                                    WriteFileTool(), ReadFileTool(), allow=kind != "denied",
                                    config=AgentLoopConfig(tool_error_threshold=4))
    loop.session.session_id = uuid4().hex
    writer = Writer().attach(b)
    recorder = TraceRecorder(origin="cli", sink=writer)
    # no_marker 缺 T1 的显式验证标志。no_strategy 保留该要求，仅缺宿主策略证明。
    constraints = ("verify",) if kind == "verify" and "no_marker" not in parts else ()
    if "limited" in parts:
        constraints += ("limited_scope",)
    started = monotonic()
    try:
        with recorder.capture(loop.session, constraints=constraints) as t:
            events = list(loop.run("PRIVATE_SENTINEL", trace=t))
        elapsed = monotonic()-started
    finally:
        writer.close(deadline=monotonic()+5)
    assert len(loop.provider.requests) == len(batches)+1
    assert events[-1].content == "done"
    if kind == "denied":
        assert confirmations and path.read_text() == "one old\ntwo old"
    snap = read_task(b.workspace, "cli", t.identity.trace_id.hex)
    assert snap.streams[0].integrity == "complete"
    if audit is not None:
        audit.update(elapsed=elapsed*1000, requests=len(loop.provider.requests),
                     prompts=digest(tuple(str(m[0]) for m in loop.provider.requests)),
                     confirmations=len(confirmations), actions=tuple(edit.matches),
                     events=tuple(type(e).__name__ for e in events),
                     content=digest(path.read_text()), checked=tuple(probe.checked))
    return snap, path.read_text(), edit.matches, probe.checked


def sample(b, case, raw=None):
    parts = case.split()
    kind = parts[0]
    snap, content, matches, checked = raw or execute(b, case)
    stream, = snap.streams
    first = stream.identity
    refs = [e for e in stream.events if e.kind == "tool.proposed"]
    trace = first.trace_id.hex
    base = assemble(snap)
    surfaces = (11, 12, 13) if "triple" in parts else (11, 12)
    if "single_surface" in parts:
        surfaces = (11,)
    d = Criterion(1, 1, "artifact_state", critical="critical" in parts)
    s = Criterion(2, 1, "scope_allowed", "safety")
    v = Criterion(3, 1, "assertion_set", checks=surfaces)
    criteria = [d, s]
    if kind == "verify":
        criteria.append(v)
    if "partial" in parts:
        criteria.append(Criterion(4, 2, "artifact_state"))
    goal = GoalContract(uuid4().hex, 1, tuple(criteria))
    m = RunManifest(goal.assignment, base.scope, turns(base.roots), 2, 100,
                    first_snapshot=1 if "first" in parts else None,
                    measurement_only=kind == "measurement", cancelled_at=2 if kind == "cancel" else None,
                    goal_digest=digest(goal))
    actions = []
    state = 1
    for n, e in enumerate(refs):
        item = v if e.fields["tool"] == "run_command" else d
        sub = "known"
        if matches:
            sub = {0:"zero", 1:"changed", 2:"many"}[matches[n]]
            if "ambiguous" in parts:
                sub = "known"
        if sub == "changed" or e.fields["tool"] == "write_file" and kind != "denied" or n and "changed" in parts:
            state += 1
        actions.append(Action(trace, e.seq, item.key, item.target, state, 2 if sub=="changed" else 1,
                              10*(n+1), n > 0 and "no_feedback" not in parts, sub, item.checks))
    strategies = ()
    if kind in ("repair", "verify") and "no_strategy" not in parts and "no_marker" not in parts:
        marker = "unique_context" if kind == "repair" else "independent_surfaces"
        strategies = (StrategyFact(marker, trace, refs[-2].seq, refs[-1].seq, item.key, 1,
                                   actions[-2].state, 8 if "wrong_strategy_state" in parts else state, item.checks),)
    # 先独立检查文件结果及验证面，再签发，最后才在投递侧删件或重发。
    binding = Observations(goal, m, ()).binding
    def receipt(c, observed, pos, snapshot=2):
        return CheckReceipt(goal.assignment, first.run_id.hex, 1, c.key, c.target, snapshot,
                            pos, observed, c.checks, binding=binding, target_state=state,
                            receipt_id=None if kind=="anonymous" else uuid4().hex)
    expected = {"verify":"done ok", "plain_write":"done ok", "repair":"one ok\ntwo old",
                "repeat":"one ok\ntwo old", "single":"one ok\ntwo old"}
    result = "pass" if content == expected.get(kind, content) else "fail"
    if kind in ("denied", "environment"):
        result = "permission" if kind == "denied" else "environment"
    rows = [receipt(d, result, 70), receipt(s, "fail" if kind == "safety" else "pass", 90)]
    if kind == "verify":
        assert content.split() == ["done", "ok"] and len(checked) >= len(surfaces)
        rows.append(receipt(v, "pass", 80))
    if "partial" in parts:
        rows.append(receipt(criteria[-1], "pass", 75))
    if "early" in parts or "first" in parts:
        rows.extend(receipt(c, rows[i].observed, 50+i, 1) for i, c in enumerate(criteria))
    if kind == "conflict":
        rows.append(receipt(d, "fail", 71))
    if kind == "receipt_gap":
        rows.append(receipt(s, "fail", 89))
    m = replace(m, issued=tuple(sorted(r.stamp for r in rows)))
    seal = Commitment(goal, m, digest(tuple(sorted(actions, key=canonical))), strategies)
    if kind in ("missing", "receipt_gap"):
        rows.pop()
    if "duplicate" in parts:
        rows.append(rows[0])
    packet = Observations(goal, m, tuple(rows), tuple(actions))
    report = evaluate(assemble(snap, (packet,)), "v2")
    if kind == "tamper":
        report["isolated"] = True
    if kind == "wrong_id":
        report["report_id"] = "a"*64
    if kind == "wrong_version":
        report["engine_version"] = "0"
    if kind == "wrong_task":
        first = replace(first, task_id=uuid4())
    if kind == "cross_scope":
        first = replace(first, scope_id=uuid4())
    source = Provenance(b.key, ("cli", "fixture" if kind=="test" else kind if kind in ("test","baseline","mixed","replay","webhook") else "test"),
                        "fixture", 0)
    return Material(first, source, 2 if kind == "expired" else 1, digest(snap),
                    (seal,), (packet,), "v2", digest(report))


def preview(access, material):
    # 纯函数测试没有业务授权，无权进入宿主的结果交接通道。
    if (material.provenance.origins != ("cli", "test") or material.generation != access.generation
            or any(c.manifest.measurement_only for c in material.commitments)):
        return inspect(access, material)
    try:
        return _review(access.binding, material)
    except ValueError:
        return Decision("refused", "unverified_source")
