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
