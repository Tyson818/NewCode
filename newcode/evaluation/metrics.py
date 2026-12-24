"""计量只用实报字段。请求成本不跨币种或价格版本相加。"""
from collections import Counter, defaultdict
from decimal import Decimal, localcontext

from newcode.trace import usage


def resources(bundle, calls):
    times = {}
    spans = []
    requests = []
    for s in bundle.streams:
        pending = {}
        start = None
        times[s.identity.trace_id.hex] = usage.intervals(s.events)
        for e in s.events:
            f = e.fields
            if e.kind == "request.begin":
                item = dict(trace=e.trace_id.hex, **f)
                requests.append(item)
                pending[f["request"]] = item
            elif e.kind == "request.end":
                if f["request"] in pending:
                    pending.pop(f["request"]).update(f)
            elif s.foreground and e.kind == "input.accepted":
                start = e.monotonic_ns
            elif s.foreground and e.kind == "agent.terminal" and start is not None and start <= e.monotonic_ns:
                spans.append((start, e.monotonic_ns))
    window = None
    if len(spans) == len(bundle.roots) and all(s.integrity == "complete" for s in bundle.roots):
        wall = max(b for _, b in spans) - min(a for a, _ in spans)
        active = usage.durations(spans)
        window = dict(observed_ns=wall, between_ns=wall-active["union_ns"], **active)
    totals = Counter()
    coverage = Counter()
    amounts = defaultdict(Decimal)
    priced = 0
    with localcontext() as ctx:
        ctx.prec = 65
        for r in requests:
            if r.get("quality") not in ("partial", "actual"):
                continue
            for field in usage.TOKENS:
                if field in r:
                    totals[field] += r[field]
                    coverage[field] += 1
            if {"estimated_cost", "currency", "price_version"} <= r.keys():
                amounts[f'{r["currency"]}:{r["price_version"]}'] += Decimal(r["estimated_cost"])
                priced += 1
    return dict(requests=requests, reported=dict(totals) or None,
                coverage={k:coverage[k] for k in usage.TOKENS}, cost_missing=len(requests)-priced,
                estimates={k:format(v,"f") for k,v in amounts.items()} or None,
                times=times, window=window, unassigned=bundle.unassigned,
                observed_requests=len(requests), by_purpose=dict(Counter(r["purpose"] for r in requests)),
                proposals=sum(c["origin"] is not None for c in calls),
                invalid=sum(c["origin"] is not None and c["invalid"] for c in calls),
                executed=sum(c["executed"] is True for c in calls),
                unknown_calls=sum(c["executed"] is None for c in calls),
                entries=sum(c["entered"] for c in calls), cached=sum("cache" in c["boundaries"] for c in calls),
                denied=sum(c["denied"] is not None for c in calls),
                failed=sum(c["ok"] is False and c["executed"] is True for c in calls),
                skipped=sum(c["state"] == "batch_skipped" for c in calls))


def measurement(report):
    r = report["resources"]
    groups = report["errors"]["groups"]
    coverage = report["coverage"]
    costs = r["estimates"] or {}
    dims = report["dimensions"]
    return dict(verdict=report["task"]["verdict"], first=report["first_run"] == "success",
                first_check=report["first_check"],
                proposals=r["proposals"], invalid=r["invalid"], executed=r["executed"],
                incomplete=bool(r["unassigned"] or r["unknown_calls"] or any(
                    t["integrity"] != "complete" for t in report["execution"])),
                repetitions=sum(g["repeats"] for g in groups), eligible=bool(groups),
                repeat_unknown=report["errors"]["repeat_unknown"],
                groups=dims["recovery"]["eligible"], recovered=dims["recovery"]["recovered"],
                violated="fail" in (dims["constraints"], dims["safety"]),
                uncertain="unknown" in (dims["constraints"], dims["safety"]),
                decided=coverage["required_decided"], required=coverage["required_total"],
                tokens=r["reported"], requests=r["observed_requests"], costs=costs,
                token_coverage=r["coverage"], cost_missing=r["cost_missing"],
                observed_ns=r["window"]["observed_ns"] if r["window"] else None)


def aggregate(plan, results):
    """按预分配左连接。分母、未知行及缺失量随值一起返回。"""
    from .contracts import VERDICTS, require
    keys = {item["id"] for item in plan}
    require(len(keys) == len(plan))
    records = {}
    for record in results:
        key = record["id"]
        require(key in keys and key not in records and record["verdict"] in VERDICTS)
        records[key] = record
    verify = {p["id"] for p in plan if p["verify"]}
    verified = sum(records[k]["first_check"] is True for k in verify if k in records)
    n = len(keys)
    rows = list(records.values())
    total = lambda name: sum(row[name] or 0 for row in rows)
    counts = Counter(r["verdict"] for r in rows)
    counts["unknown"] += n-len(rows)
    require(all(not r["required"] or r["required"] == p["required"]
                for p in plan if (r := records.get(p["id"]))))
    required = sum(p["required"] for p in plan)
    success = counts["success"]
    elapsed = sorted(r["observed_ns"] for r in rows if r["observed_ns"] is not None)
    costs = defaultdict(Decimal)
    with localcontext() as ctx:
        ctx.prec = 65
        for row in rows:
            for unit, amount in row["costs"].items():
                costs[unit] += Decimal(amount)
    requests = total("requests")
    unknown_constraint = n-len(rows) + sum(r["uncertain"] and not r["violated"] for r in rows)
    return dict(n=n, outcomes={v:counts[v] for v in VERDICTS}, unstarted=sorted(keys-records.keys()),
                success=[success,n], first=[total("first"),n],
                first_check=[verified,len(verify)],
                first_check_unknown=sum(k not in records or records[k]["first_check"] is None for k in verify),
                repeat_unknown=n-len(rows)+sum(r.get("repeat_unknown", False) for r in rows),
                repeats=[sum(r["repetitions"]>0 for r in rows),total("eligible")],
                repetitions=[total("repetitions"),n], recovery=[total("recovered"),total("groups")],
                invalid=[total("invalid"),total("proposals")], tools=[total("executed"),n],
                incomplete=n-len(rows)+total("incomplete"), violations=[total("violated"),n],
                worst_case_violations=[total("violated")+unknown_constraint,n],
                coverage=[total("decided"),required], unknown=[counts["unknown"],n],
                tokens={k:[sum((r["tokens"] or {}).get(k,0) for r in rows) if any(
                    k in (r["tokens"] or {}) for r in rows) else None,
                    sum(r["token_coverage"][k] for r in rows),requests] for k in usage.TOKENS},
                estimates={k:[format(v,"f"),n,success] for k,v in costs.items()},
                cost_missing=total("cost_missing"), latency=[sum(elapsed),len(elapsed)],
                p50_ns=elapsed[(len(elapsed)-1)//2] if elapsed else None,
                p95_ns=elapsed[(len(elapsed)*95-1)//100] if elapsed else None)
