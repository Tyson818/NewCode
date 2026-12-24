from newcode.evaluation.contracts import DIMENSIONS, canonical
from newcode.evaluation.evidence import assemble
from newcode.evaluation.rules import evaluate, compare
from newcode.trace.reader import read_task
from test_evaluation_reader import seed


def test_deterministic_diagnostics(tmp_path, monkeypatch):
    b, key = seed(tmp_path, monkeypatch)
    def read():
        return assemble(read_task(b.workspace, "cli", key))
    report = evaluate(read())
    assert report["task"]["verdict"] == "unknown"
    assert report["execution"][0]["reason"] == "final_answer"
    assert set(report["dimensions"]) == set(DIMENSIONS)
    assert report["coverage"]["required_total"] is None
    assert canonical(report) == canonical(evaluate(read()))
    diff = compare(read(), "v1", "v2")
    assert diff["left"] != diff["right"]
    assert list(diff["changed"]) == ["verification"]


def test_multiple_runs(tmp_path, monkeypatch):
    from newcode.trace import TraceRecorder
    from newcode.trace.types import TaskLink
    from newcode.trace.writer import Writer
    from newcode.evaluation.evidence import Observations
    from newcode.evaluation.contracts import GoalContract, Criterion
    from evaluation_support.observer import seal
    from evaluation_support.checks import receipt
    from test_trace_permissions import make_loop
    from test_trace_scope import authorize
    from newcode.providers.base import TextDelta
    from time import monotonic
    goal = GoalContract("a"*32,1,(Criterion(1,1,"artifact_state"),Criterion(2,1,"scope_allowed","safety")))
    b, = authorize(tmp_path,monkeypatch,read_origins=["cli"])
    loop,_ = make_loop(b.workspace, [[TextDelta("reply")],[TextDelta("retry")]])
    port = Writer().attach(b)
    rec = TraceRecorder(origin="cli",sink=port)
    ids, packets = [], []
    try:
        for index in range(2):
            with rec.capture(loop.session,link=TaskLink("retry",ids[-1]) if ids else None) as t:
                ids.append(t.identity)
                list(loop.run("offline",trace=t))
            m = seal(b,goal.assignment,ids,index+1,4)
            packets.append(Observations(goal,m,(receipt(m,goal.criteria[0],2,"pass" if index else "fail"),
                                                receipt(m,goal.criteria[1],3,"pass"))))
    finally:
        port.close(deadline=monotonic()+4)
    snapshot = read_task(b.workspace,"cli",ids[-1].trace_id.hex)
    report = evaluate(assemble(snapshot,tuple(packets)))
    assert report["first_run"] == "failed" and report["task"]["verdict"] == "success"
    assert not report["first_check"]
    assert evaluate(assemble(snapshot,(packets[-1],)))["first_run"] == "unknown"
