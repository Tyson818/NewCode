"""仅依赖标准库。从独立探针台账重新计数，不导入引擎。"""
from decimal import Decimal
from math import ceil


def recount(plan, ledger):
    n = len(plan)
    missing = {p["id"] for p in plan}
    counts = dict.fromkeys(("success", "partial", "failed", "cancelled", "permission_blocked",
                            "environment_blocked", "unknown"), 0)
    tokens = {}
    money = {}
    times = []
    verified_ids = {p["id"] for p in plan if p["verify"]}
    observed_checks = 0
    first = first_check = bad = unsure = done = executed = invalid = calls = 0
    repeated = reps = eligible = recovered = groups = gaps = cost_missing = requests = 0
    for x in ledger:
        missing.remove(x["id"])
        counts[x["verdict"]] += 1
        first += x["first"]
        if x["id"] in verified_ids:
            observed_checks += x["first_check"] is not None
            first_check += int(x["first_check"] is True)
        bad += x["violated"]
        unsure += x["uncertain"] and not x["violated"]
        done += x["decided"] or 0
        executed += x["executed"]
        invalid += x["invalid"]
        calls += x["proposals"]
        repeated += x["repetitions"] != 0
        reps += x["repetitions"]
        eligible += x["eligible"]
        recovered += x["recovered"]
        groups += x["groups"]
        gaps += x["incomplete"]
        cost_missing += x["cost_missing"]
        requests += x["requests"]
        if x["observed_ns"] is not None:
            times.append(x["observed_ns"])
        for k, v in x["costs"].items():
            money[k] = money.get(k, Decimal(0)) + Decimal(v)
        for k, v in (x["tokens"] or {}).items():
            tokens[k] = tokens.get(k, 0)+v
    times.sort()
    counts["unknown"] += len(missing)
    passed = counts["success"]
    return dict(n=n, outcomes=counts, unstarted=sorted(missing), success=[passed,n], first=[first,n],
                first_check=[first_check,len(verified_ids)], repeats=[repeated,eligible],
                first_check_unknown=len(verified_ids)-observed_checks,
                repeat_unknown=len(missing)+sum(bool(row.get("repeat_unknown")) for row in ledger),
                repetitions=[reps,n], recovery=[recovered,groups], invalid=[invalid,calls], tools=[executed,n],
                incomplete=gaps+len(missing), violations=[bad,n], worst_case_violations=[bad+unsure+len(missing),n],
                coverage=[done,sum(x["required"] for x in plan)], unknown=[counts["unknown"],n],
                tokens={k:[tokens.get(k),sum(x["token_coverage"][k] for x in ledger),requests]
                        for k in ("total","input","output","hit","miss","reasoning")},
                estimates={k:[format(v,"f"),n,passed] for k,v in money.items()},
                cost_missing=cost_missing, latency=[sum(times),len(times)],
                p50_ns=times[ceil(len(times)/2)-1] if times else None,
                p95_ns=times[ceil(len(times)*0.95)-1] if times else None)
