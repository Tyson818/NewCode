from types import SimpleNamespace

from newcode.evaluation.contracts import Action, Criterion, GoalContract, RunManifest, CheckReceipt
from newcode.evaluation.errors import analyze
from newcode.evaluation.evidence import Observations


def test_retries_require_feedback_and_recheck():
    a, t = "0"*32, "1"*32
    goal = GoalContract(a, 1, (Criterion(1, 1, "artifact_state"), Criterion(2, 1, "no_write", "safety")))
    manifest = RunManifest(a, "f"*64, ((a,t,1),), 3, 12)
    calls, actions = [], []
    for n, (state, feedback, subtype) in enumerate([(1,False,"zero"), (1,True,"zero"),
            (1,False,"zero"), (1,True,"many"), (2,True,"many"), (2,True,"backoff"), (3,True,"changed")], 1):
        calls.append(dict(trace=t, refs=[f"{t}:{n}:{a}"], tool="replace_in_file", revision=1, denied=None,
                          invalid=False, code="not_unique_match" if n < 7 else "none", state="returned", ok=n==7))
        actions.append(Action(t,n,1,1,state,1,n,feedback,subtype))
    check = CheckReceipt(a,a,1,1,1,3,9,"pass")
    for checks in ((), (check,)):
        host = Observations(goal, manifest, checks, tuple(actions))
        group, = analyze(SimpleNamespace(observations=(host,), streams=()), calls)["groups"]
        assert group["repeats"] == 1
        assert group["recovered"] == bool(checks)
        assert [x["kind"] for x in group["attempts"]][2:4] == ["repeat_unknown", "adjusted"]
