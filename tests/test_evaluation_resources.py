from types import SimpleNamespace
from uuid import uuid4
from newcode.evaluation.metrics import resources
from newcode.trace.types import TraceEvent


def test_cost_and_clocks():
    tid = uuid4()
    events = []
    def add(n, kind, **f):
        events.append(TraceEvent(uuid4(), tid, len(events)+1, kind, n, n, f))
    add(0, "input.accepted")
    for i, extra in enumerate((dict(total=7, input=5, output=2, reasoning=1, hit=3),
                               dict(total=0), dict(total=80))):
        add(i, "request.begin", request=i, purpose="main")
        add(i, "request.end", request=i, quality=("actual", "partial", "conflict")[i],
            estimated_cost="0.012", price_version=2, currency=("CNY", "USD", "CNY")[i], **extra)
    for n, k, i in [(0,"enter",1),(2,"enter",2),(5,"return",1),(7,"return",2)]:
        add(n,"tool."+k,iteration=1,index=i)
    add(9,"agent.terminal")
    s = SimpleNamespace(identity=SimpleNamespace(trace_id=tid), events=events, foreground=True, integrity="complete")
    report = resources(SimpleNamespace(streams=[s], roots=[s], unassigned=0), [])
    assert report["reported"]["total"] == 7 and report["coverage"]["total"] == 2
    assert report["estimates"] == {"CNY:2":"0.012", "USD:2":"0.012"}
    assert report["cost_missing"] == 1
    assert report["times"][tid.hex]["tool.return"] == {"work_ns":10, "union_ns":7}
    assert report["window"]["observed_ns"] == 9
