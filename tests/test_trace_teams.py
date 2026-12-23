from types import SimpleNamespace
from newcode.trace import flows, TraceRecorder
from newcode.teams.member import TeamMemberRunner
from test_trace_loop import fields


def test_created_vs_activation():
    rec = TraceRecorder()
    with flows.flow("skill", recorder=rec):
        ticket = flows.dispatch("team")
    calls = []
    runner = SimpleNamespace(trace_ticket=ticket,
                             _activate=lambda *a,**k: calls.append(1) or SimpleNamespace(natural=True))
    assert not calls and len(rec.history) == 1
    TeamMemberRunner.activate(runner)
    assert calls == [1]
    assert [f["state"] for f in fields(rec.history[-1], "boundary")] == ["outside","idle"]
    assert fields(rec.history[-1], "relation")[0]["link"] == ticket.link
