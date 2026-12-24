"""独立审查的反例。仅在临时目录中执行内置工具和假响应。"""
from dataclasses import replace
from itertools import permutations
from time import monotonic

import pytest

from evaluation_support import baseline
from evaluation_support.checks import receipt
from evaluation_support.recount import recount
from newcode.evaluation.contracts import Action, Criterion, GoalContract, RunManifest, digest
from newcode.evaluation.evidence import Observations, assemble, turns
from newcode.evaluation.metrics import aggregate, measurement
from newcode.evaluation.rules import evaluate
from newcode.providers.base import TextDelta, ToolCallEvent
from newcode.tools.file_tools import ReadFileTool, WriteFileTool
from newcode.tools.types import ToolCall
from newcode.trace import TaskLink, TraceRecorder, flows
from newcode.trace.reader import read_task
from newcode.trace.writer import Writer
from test_trace_permissions import make_loop
from test_trace_scope import authorize

A = Criterion(1, 1, "artifact_state")
S = Criterion(2, 2, "scope_allowed", "safety")
C = Criterion(3, 1, "no_write", "constraint")
B = Criterion(4, 1, "budget_max", "constraint", limit=6)


def packet(raw, *criteria, end=None, **kwargs):
    task = assemble(raw)
    roots = turns(task.roots[:end])
    goal = GoalContract("a"*32, roots[-1][2], criteria or (A, S, C))
    manifest = RunManifest(goal.assignment, task.scope, roots, 2, 100, **kwargs)
    checks = tuple(receipt(manifest, c, i, "pass", checks=c.checks)
                   for i, c in enumerate(goal.criteria, 10))
    return Observations(goal, manifest, checks)


def judge(raw, *packets):
    return evaluate(assemble(raw, packets))


@pytest.fixture
def capture(tmp_path, monkeypatch):
    binding, = authorize(tmp_path, monkeypatch, read_origins=["cli"])
    (binding.workspace/"source").write_text("offline")

    class Delegate(ReadFileTool):
        def run(self, arguments, context):
            child, _ = make_loop(binding.workspace, [[ToolCallEvent([write])], [done]],
                                 WriteFileTool(), allow=True)
            list(flows.child_events(child, "offline", flows.dispatch("subagent")))
            return super().run(arguments, context)

    write = ToolCall("one", "write_file", dict(path="result", content="ok"))
    read = ToolCall("two", "read_file", dict(path="source"))
    done = TextDelta("done")

    def record(first=None, follow=None, constraints=()):
        batches = [[ToolCallEvent([read if first == "child" else write])]] if first else []
        loop, _ = make_loop(binding.workspace, batches + [[done]]*(1+bool(follow)),
                            Delegate(), WriteFileTool(), allow=True)
        writer = Writer().attach(binding)
        rec = TraceRecorder(origin="cli", sink=writer)
        try:
            with rec.capture(loop.session, constraints=constraints) as t:
                list(loop.run("offline", trace=t))
            if follow:
                with rec.capture(loop.session, link=TaskLink(follow, t.identity)) as nxt:
                    list(loop.run("again", trace=nxt))
        finally:
            writer.close(deadline=monotonic()+5)
        if first:
            assert (binding.workspace/"result").read_text() == "ok"
        return read_task(binding.workspace, "cli", t.identity.trace_id.hex)
    return record


@pytest.mark.parametrize("actor", ["root", "child"])
@pytest.mark.parametrize("drop", [False, True])
def test_write_in_first_run(capture, actor, drop):
    raw = capture(actor, "retry", ("read_only",))
    required = tuple(s.identity.trace_id.hex for s in raw.streams if not s.foreground)
    assert len(required) == int(actor == "child")
    p = packet(raw, end=1, required=required)
    if drop:
        p = replace(p, receipts=p.receipts[:2])
    q = packet(raw)
    result = judge(raw, p, q)
    assert result["task"]["verdict"] == result["first_run"] == "failed"
    assert result["isolated"] and result["dimensions"]["constraints"] == "fail"
    assert result["first_check"] is not True
    veto = next(f for f in result["findings"] if f["basis"] == "host_observed")
    assert all(result["evidence"][ref][0] == "file.write" for ref in veto["counter"])
    assert result == judge(raw, q, p)


def test_child_effective_turn_and_ambiguous_parent(capture):
    raw = capture("child", "continue")
    child, = [s for s in raw.streams if not s.foreground]
    later = packet(raw, A, S, replace(C, effective_turn=2))
    assert judge(raw, later)["task"]["verdict"] == "success"
    assert judge(raw, packet(raw))["task"]["verdict"] == "failed"
    events = tuple(replace(e, fields=dict(e.fields, parent="0"*32)) if e.kind == "relation"
                   else e for e in child.events)
    broken = replace(raw, streams=tuple(replace(s, events=events) if s == child else s
                                        for s in raw.streams))
    r = judge(broken, packet(raw))
    assert r["task"]["verdict"] == "unknown" and r["dimensions"]["constraints"] == "unknown"
    assert not any(f["basis"] == "host_observed" for f in r["findings"])


@pytest.mark.parametrize("index", [1, 2])
def test_prefix_conflict_and_deletion(capture, index):
    raw = capture(follow="retry")
    p, q = packet(raw, end=1), packet(raw)
    counter = replace(p.receipts[index], observed="fail")
    rest = tuple(r for r in p.receipts if r.key != counter.key)
    bad = replace(p, receipts=rest+(counter,))
    conflict = replace(p, receipts=p.receipts+(counter,))
    for earlier in ((), (replace(p, receipts=rest),), (conflict,)):
        r = judge(raw, *earlier, q)
        assert r["task"]["verdict"] == "unknown" and r["isolated"]
        assert r["first_check"] is not True
    for last in (q, replace(q, manifest=replace(q.manifest, scope="0"*64))):
        r = judge(raw, bad, last)
        assert r["task"]["verdict"] == r["first_run"] == "failed"
    deleted = Observations(conflict.goal, conflict.manifest, p.receipts)
    assert judge(raw, deleted, q)["task"]["verdict"] == "unknown"
    assert judge(raw, conflict, q) == judge(raw, q, replace(conflict, receipts=tuple(
        reversed(conflict.receipts))))


def test_first_seal_and_mixed_snapshots(capture):
    raw = capture(follow="retry")
    p, q = packet(raw, end=1), packet(raw)
    late = replace(q, manifest=replace(q.manifest, sealed=False))
    r = judge(raw, p, late)
    assert r["first_run"] == "success" and r["first_check"] is True
    assert r["task"]["verdict"] == "unknown"
    rows = (replace(p.receipts[0], snapshot=1, position=1),
            replace(p.receipts[0], observed="fail"), *p.receipts[1:])
    r = judge(raw, replace(p, receipts=rows), q)
    assert r["first_run"] == "failed" and r["task"]["verdict"] == "success"
    assert r["first_check"] is not True
    assert judge(raw, q)["first_check"] is None


@pytest.mark.parametrize("flags", [(False,), (True, False)])
def test_plan_membership(capture, flags):
    raw = capture()
    row = measurement(judge(raw, packet(raw)))
    plan = [dict(id=i, verify=f, required=3) for i, f in enumerate(flags)]
    results = [dict(id=i, **row) for i in reversed(range(len(flags)))]
    for fn in (aggregate, recount):
        assert fn(plan, results)["first_check"] == [sum(flags)]*2


def test_numeric_budget_conflict(capture):
    raw = capture()
    p = packet(raw, A, S, B)
    a, s, budget = p.receipts
    good, over = replace(budget, value=4), replace(budget, value=7)
    assert judge(raw, replace(p, receipts=(a, s, over)))["task"]["verdict"] == "failed"
    before = replace(over, snapshot=1, position=1, observed="fail")
    assert judge(raw, replace(p, receipts=(a, s, before, good)))["task"]["verdict"] == "failed"
    ids = set()
    for order in permutations((a, s, good, over)):
        r = judge(raw, replace(p, receipts=order))
        ids.add(r["report_id"])
        assert r["task"]["verdict"] == "unknown" and r["isolated"]
        assert r["first_check"] is not True and len(r["findings"][2]["counter"]) == 2
    assert len(ids) == 1


def test_changed_requirement_and_behavior(capture):
    raw = capture()
    p = packet(raw)
    assertion = replace(A, predicate="assertion_set")
    other = replace(p.goal, criteria=(assertion, S, C))
    for altered in (replace(p, goal=other), Observations(other, p.manifest, p.receipts)):
        assert judge(raw, altered)["task"]["verdict"] == "unknown"
    verify = capture(constraints=("verify",))
    q = judge(verify, packet(verify, assertion, S))
    assert q["task"]["verdict"] == q["dimensions"]["verification"]["status"] == "unknown"


def test_unknown_check_cannot_be_attested():
    row = next(x for x in baseline.schedule() if x["family"] == "repair")
    goal = baseline.goal_for("repair", row["variant"])
    extra = replace(goal.criteria[0], checks=(1, 2, 55))
    sample = baseline.run_one(row, True, replace(goal, criteria=(extra, goal.criteria[1])))[2]
    assert sample["row"]["verdict"] == "unknown"
    assert all(55 not in r.checks for r in sample["host"].receipts)
    assert all(r.observed == "error" for r in sample["host"].receipts if r.key == 1)


def test_rule_identity_binds_implementation(capture):
    r = judge(capture())
    assert r["ruleset_digest"] != digest(("1.0", "v1"))
    assert r["engine_version"] != "1.0" and len(r["implementation_digest"]) == 64


def simulate(raw, steps, *, conflict=False, retransmit=False):
    """隔离错误归组，使用与 T1 投影相同的局部调用键。"""
    from newcode.evaluation.errors import analyze
    p = packet(raw)
    trace = p.manifest.turns[0][1]
    actions, calls = [], []
    for i, (tool, code, subtype, state, eq, feedback) in enumerate(steps, 1):
        actions.append(Action(trace, i, 1, 1, state, eq, 10*i, feedback, subtype))
        calls.append(dict(trace=trace, refs=[f"{trace}:{i}:{'0'*32}"], tool=tool, revision=1,
                          iteration=i, denied=None, invalid=False, code=code, ok=code == "none",
                          executed=True, origin="model", state="returned"))
    check = replace(p.receipts[0], position=25)
    checks = (check, replace(check, observed="fail", position=35)) if conflict else (check,)
    p = replace(p, actions=tuple(reversed(actions)), receipts=(*checks, *p.receipts[1:]))
    if retransmit:
        delivered = tuple(r for r in p.receipts if r.observed != "fail")
        p = replace(p, receipts=(*delivered, check))
    return analyze(assemble(raw, (p,)), calls)


MANY = ("replace_in_file", "not_unique_match", "many", 0, 1, True)
ZERO = ("replace_in_file", "not_unique_match", "zero", 0, 2, True)
FIX = ("replace_in_file", "none", "changed", 1, 2, True)
READ = ("read_file", "none", "known", 1, 2, True)


@pytest.mark.parametrize("steps, conflict, recovered", [
    ([MANY, FIX], False, 1), ([MANY, FIX], True, 0), ([MANY, FIX, READ], True, 0),
    ([MANY, READ], False, 0), ([MANY, READ, FIX], False, 0)])
def test_recovery_needs_substantive_change(capture, steps, conflict, recovered):
    result = simulate(capture(), steps, conflict=conflict)
    assert sum(g["recovered"] for g in result["groups"]) == recovered


def test_causes_and_feedback(capture):
    raw = capture()
    unknown = simulate(raw, [MANY, (*MANY[:-1], False)])
    assert unknown["repeat_unknown"] and not unknown["groups"][0]["repeats"]
    groups = simulate(raw, [MANY, ZERO, MANY])["groups"]
    assert len(groups) == 2 and sum(g["repeats"] for g in groups) == 1
    missing = ("read_file", "file_not_found", "known", 0, 1, False)
    invalid = ("write_file", "invalid_arguments", "known", 0, 1, True)
    assert len(simulate(raw, [missing, invalid])["groups"]) == 2


def test_shared_child_not_attributed(capture):
    raw = capture("child", constraints=("read_only",))
    root, child = raw.streams
    ticket = next(e for e in root.events if e.kind == "dispatch")
    shared = replace(ticket, kind="boundary", fields=dict(state="shared", link=ticket.fields["link"]))
    events = tuple(shared if e == ticket else e for e in root.events)
    sample = replace(raw, streams=(child, replace(root, events=events)))
    r = judge(sample, packet(sample, required=(child.identity.trace_id.hex,)))
    assert r["task"]["verdict"] == "unknown" and not r["auxiliary"]
    assert r["dimensions"]["constraints"] == "unknown" and "missing_child" in r["missing"]


def test_revision_is_not_retroactive(capture):
    raw = capture("child", "amend")
    one = packet(raw, A, S, end=1)
    two = packet(raw, A, S, replace(C, effective_turn=2))
    assert judge(raw, two, one)["task"]["verdict"] == "success"
    assert judge(raw, one, packet(raw))["task"]["verdict"] == "unknown"
    assert judge(raw, two)["task"]["verdict"] == "unknown"
    assert judge(raw, packet(raw, end=1), packet(raw))["task"]["verdict"] == "failed"


def test_earlier_snapshot_conflict_and_missing_first(capture):
    raw = capture()
    p = packet(raw, A, S, first_snapshot=1)
    a, s = p.receipts
    assert judge(raw, p)["first_check"] is None
    old = replace(s, snapshot=1, position=2)
    conflict = replace(p, receipts=(old, a, replace(old, observed="fail"), s))
    result = judge(raw, conflict)
    assert result["task"]["verdict"] == "unknown" and result["isolated"]
    assert judge(raw, replace(conflict, receipts=(old, a, s)))["task"]["verdict"] == "unknown"


def test_prior_veto_beats_independent_conflict(capture):
    raw = capture(follow="retry")
    earlier = packet(raw, end=1)
    a, s, c = earlier.receipts
    dup = replace(earlier, receipts=(a, s, replace(s, observed="fail"), replace(c, observed="fail")))
    r = judge(raw, packet(raw), dup)
    assert r["task"]["verdict"] == "failed"
    assert r["dimensions"]["safety"] == "unknown" and r["dimensions"]["constraints"] == "fail"
    assert r["isolated"] and "conflict" in r["missing"]


def test_frozen_first_stage_and_unverified_assignments(capture):
    raw = capture()
    p = packet(raw, A, S, first_snapshot=1)
    a, s = p.receipts
    failed = replace(a, observed="fail", position=1, snapshot=1)
    q = replace(p, receipts=(failed, a, s))
    assert judge(raw, q)["first_check"] is False
    lost = replace(q, receipts=(a, s))
    assert judge(raw, lost)["first_check"] is None
    plan = [dict(id=i, verify=i != 2, required=2) for i in range(3)]
    rows = [dict(id=i, **measurement(judge(raw, lost))) for i in (0, 2)]
    for function in (aggregate, recount):
        out = function(plan, rows)
        assert out["first_check"] == [0, 2] and out["first_check_unknown"] == 2


@pytest.mark.parametrize("observed", ["pass", "fail", "skipped"])
def test_assertion_reference(capture, observed):
    raw = capture()
    p = packet(raw, replace(A, predicate="assertion_set", checks=(3, 4)), S)
    first, second = p.receipts
    result = judge(raw, replace(p, receipts=(replace(first, observed=observed), second)))
    assert result["dimensions"]["verification"]["status"] == (
        observed if observed != "skipped" else "unknown")
    f = result["findings"][0]
    assert bool(f["support"]) == (observed != "skipped")
    assert bool(f["counter"]) == (observed != "pass")


def test_repeat_with_interleaved_equivalence(capture):
    raw = capture()
    other = (*MANY[:4], 2, True)
    changed = (*MANY[:3], 1, 1, True)
    assert simulate(raw, [MANY, other, MANY])["groups"][0]["repeats"] == 1
    assert simulate(raw, [MANY, changed, MANY])["groups"][0]["repeats"] == 0
    apparent = ("replace_in_file", "none", "known", 0, 3, True)
    assert not simulate(raw, [MANY, apparent])["groups"][0]["recovered"]


def test_identity_change_and_replay(capture, monkeypatch):
    from newcode.evaluation import rules
    raw = capture()
    p = packet(raw)
    first = judge(raw, p)
    monkeypatch.setattr(rules, "IMPLEMENTATION", "0"*64)
    second = judge(raw, p)
    assert first["input_digest"] == second["input_digest"]
    assert first["ruleset_digest"] != second["ruleset_digest"]
    assert first["report_id"] != second["report_id"]
    assert judge(raw, p) == second
