from dataclasses import replace
from newcode.evaluation.evidence import assemble
from newcode.trace import TraceRecorder, flows
from newcode.trace.types import TaskLink
from newcode.trace.reader import read_task, StoreError
from newcode.trace.writer import Writer
from test_trace_permissions import make_loop
from newcode.providers.base import TextDelta
from test_trace_scope import authorize
from time import monotonic
import pytest


def test_real_chain(tmp_path, monkeypatch):
    b, = authorize(tmp_path, monkeypatch, read_origins=["cli"])
    port = Writer().attach(b)
    recorder = TraceRecorder(origin="cli", sink=port)
    loop, _ = make_loop(b.workspace, [[TextDelta("ok")]] * 4)
    link = None
    expected = []
    try:
        for action in ("continue", "amend", "retry", None):
            with recorder.capture(loop.session, link=link) as t:
                expected.append(t.identity)
                list(loop.run("test", trace=t))
                if action == "amend":
                    from newcode.trace.usage import active
                    with active(t):
                        for _ in range(21):
                            with flows.flow("hook", ticket=flows.dispatch("hook")):
                                pass
            link = TaskLink(action, t.identity)
    finally:
        port.close(deadline=monotonic()+5)
    raw = read_task(b.workspace, "cli", expected[0].trace_id.hex)
    bundle = assemble(raw)
    assert [s.identity for s in bundle.roots] == expected
    assert len({i.run_id for i in expected}) == 2
    assert [i.goal_rev for i in expected] == [1, 1, 2, 2]
    assert len(bundle.children) == 21 and bundle.unassigned == 0
    assert len({s.identity.scope_id for s in bundle.children}) == 21
    from evaluation_support.observer import seal
    from newcode.evaluation.contracts import Criterion, GoalContract
    from newcode.evaluation.evidence import Observations
    goal = GoalContract("e"*32, 2, (Criterion(1,1,"artifact_state"),Criterion(2,1,"no_write","safety")))
    m = seal(b, goal.assignment, expected, 0, 11, required=(bundle.children[-1].identity.trace_id.hex,))
    host = (Observations(goal, m, ()),)
    assert "missing_child" not in assemble(raw, host).gaps
    assert "missing_child" in assemble(replace(raw, streams=raw.streams[:-1]), host).gaps
    assert "incomplete_sequence" in assemble(replace(raw, streams=raw.streams[1:])).gaps
    assert assemble(replace(raw, streams=raw.streams[:-1])).unassigned == 1
    child = raw.streams[-1]
    assert child.integrity == "complete"
    for change in (dict(parent="0"*32), dict(purpose="team"), dict(link="f"*32),
                   dict(parent=child.identity.trace_id.hex)):
        events = tuple(replace(e, fields=dict(e.fields, **change)) if e.kind == "relation" else e
                       for e in child.events)
        modified = assemble(replace(raw, streams=raw.streams[:-1]+(replace(child,events=events),)))
        assert modified.unassigned and len(modified.children) == 20
    with pytest.raises(StoreError, match="not_visible"):
        read_task(b.workspace,"cli",child.identity.trace_id.hex)
    first = raw.streams[0]
    for attr, value in (("generation", 8), ("origin", "web")):
        with pytest.raises(ValueError):
            assemble(replace(raw, streams=(first, replace(first, identity=replace(first.identity, **{attr:value})))))
