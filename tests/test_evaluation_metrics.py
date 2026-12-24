import pytest
from evaluation_support.recount import recount
from newcode.evaluation.metrics import aggregate


def test_six_assignments():
    plan = [dict(id=i, required=2, verify=True) for i in range(6)]
    rows = []
    for i, result in enumerate(("success","success","failed","permission_blocked","cancelled")):
        rows.append(dict(id=i, verdict=result, first=i==0, first_check=i==0, eligible=i in (1,2),
                         repetitions=int(i==1), groups=int(i in (1,2)), recovered=int(i==1), violated=i==2,
                         uncertain=False, proposals=(1,3,2,1,1)[i], invalid=int(i in (1,2)), executed=1,
                         incomplete=False, decided=(2,2,2,1,0)[i], required=2,
                         observed_ns=i, costs={}, requests=0, cost_missing=0, tokens=None,
                         token_coverage=dict.fromkeys(("input","output","total","reasoning","hit","miss"),0)))
    report = aggregate(plan, rows)
    assert report == recount(plan, rows)
    for name, pair in dict(success=[2,6], first=[1,6], repeats=[1,2], recovery=[1,2], invalid=[2,8],
                           violations=[1,6], coverage=[7,12], unknown=[1,6], tools=[5,6]).items():
        assert report[name] == pair
    assert aggregate([], []) == recount([], [])
    with pytest.raises(ValueError):
        aggregate(plan, rows + rows[:1])
