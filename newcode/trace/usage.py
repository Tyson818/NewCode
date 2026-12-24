"""SDK 只读观察。每次实际 create 拥有独立的累计快照。"""
from __future__ import annotations

from contextvars import ContextVar
from decimal import Decimal, localcontext
from uuid import uuid4

from .recorder import ObserverScope, emit, observe
from .privacy import category

MODELS = {"deepseek-chat", "deepseek-reasoner", "deepseek-flash", "deepseek-v4-flash", "deepseek-v4-pro"}
PURPOSES = {"main", "search", "compact_auto", "compact_manual", "auto_memory", "team", "skill", "subagent"}
TOKENS = ("input", "output", "total", "hit", "miss", "reasoning")
_active = ContextVar("trace_request", default=None)
_requests = ObserverScope()


def active(turn, purpose="main", ref=None):
    return _requests.bind(_active, turn, (turn, purpose, ref) if turn is not None else None)


def current():
    return _requests.read(_active) or (None, None, None)


def _get(obj, name):
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def cost(values, model, prices, utc):
    if model not in MODELS or values["quality"] in ("missing", "conflict"):
        return {}
    matches = [p for p in prices if p[0] == model and p[1] <= utc < p[2]]
    if len(matches) != 1:
        return {}
    _, _, _, version, currency, rates = matches[0]
    if any(k not in values for k, _ in rates):
        return {}
    with localcontext() as ctx:
        ctx.prec = 60
        amount = sum(Decimal(rate) * values[k] for k, rate in rates) / 1000000
    return dict(estimated_cost=format(amount, "f"), currency=currency, price_version=version)


class Accumulator:
    def __init__(self):
        self.values = {}
        self.conflicts = set()

    def update(self, usage):
        if usage is None:
            return
        for key, value in (
            ("input", _get(usage, "prompt_tokens")), ("output", _get(usage, "completion_tokens")),
            ("total", _get(usage, "total_tokens")), ("hit", _get(usage, "prompt_cache_hit_tokens")),
            ("miss", _get(usage, "prompt_cache_miss_tokens")),
            ("hit", _get(_get(usage, "prompt_tokens_details"), "cached_tokens")),
            ("reasoning", _get(_get(usage, "completion_tokens_details"), "reasoning_tokens")),
        ):
            if value is None:
                continue
            if type(value) is not int or not 0 <= value < 2**63 or self.values.get(key, value) != value:
                self.conflicts.add(key)
            else:
                self.values[key] = value

    def result(self):
        v = {k: n for k, n in self.values.items() if k not in self.conflicts}
        # 仅在校验时使用下界。缓存分项齐全可确定输入，推理量只能给出输出下界。
        cache = v.get("hit", 0) + v.get("miss", 0)
        split = "hit" in v and "miss" in v
        prompt = v.get("input", cache)
        completion = v.get("output", v.get("reasoning", 0))
        if cache > prompt or (split and cache != prompt):
            self.conflicts.update(("input", "hit", "miss"))
        if v.get("reasoning", 0) > completion:
            self.conflicts.add("reasoning")
        if "total" in v:
            minimum = prompt + completion
            exact = ("input" in v or split) and "output" in v
            if minimum > v["total"] or (exact and minimum != v["total"]):
                self.conflicts.update(("input", "output", "total"))
        for name in self.conflicts:
            v.pop(name, None)
        quality = ("conflict" if self.conflicts else "actual" if {"input","output","total"} <= v.keys()
                   else "partial" if v else "missing")
        return dict(v, quality=quality)


class Request:
    def __init__(self, turn, purpose, model):
        self.turn = turn
        self.key = uuid4().hex
        self.model = category(model, MODELS)
        self.returned = "absent"
        self.usage = Accumulator()
        self.times = {}
        self.start = turn._owner.clock()
        self.utc = turn._owner.utc()
        emit(turn, "request.begin", request=self.key, purpose=purpose, model=self.model, provider="deepseek")

    def sample(self, chunk):
        if "first_ns" not in self.times:
            self.times["first_ns"] = self.turn._owner.clock() - self.start
        model = _get(chunk, "model")
        if model is not None:
            value = category(model, MODELS)
            self.returned = value if self.returned in ("absent", value) else "other"
        self.usage.update(_get(chunk, "usage"))

    def output(self):
        if "output_ns" not in self.times:
            self.times["output_ns"] = self.turn._owner.clock() - self.start

    def end(self, state):
        values = self.usage.result()
        model = self.model if self.returned == "absent" else self.returned
        binding = getattr(self.turn._owner.sink, "binding", None)
        prices = getattr(binding, "prices", ())
        emit(self.turn, "request.end", request=self.key, state=state, returned=self.returned,
             duration_ns=self.turn._owner.clock() - self.start, **self.times, **values,
             **cost(values, model, prices, self.utc))


def begin(model, purpose=None):
    turn, caller, _ = current()
    return observe(turn, Request, turn, purpose or caller, model)


def note(request, method, *args):
    if request is not None:
        observe(request.turn, lambda: getattr(request, method)(*args))


def totals(events):
    # 按请求去重。缺报只计缺口，分币种显示已知估价。
    requests = {e.fields["request"]: None for e in events if e.kind == "request.begin"}
    for e in events:
        if e.kind == "request.end":
            requests[e.fields["request"]] = e.fields
    values = [v for v in requests.values() if v and v["quality"] != "conflict"]
    counts = {k: sum(v[k] for v in values if k in v) for k in TOKENS if any(k in v for v in values)}
    amounts = {}
    with localcontext() as ctx:
        ctx.prec = 65
        for v in values:
            if "estimated_cost" in v and "currency" in v:
                unit = v["currency"]
                amounts[unit] = amounts.get(unit, Decimal(0)) + Decimal(v["estimated_cost"])
    return dict(requests=len(requests), reported=counts or None,
                total_missing=len(requests)-sum("total" in v for v in values),
                cost_missing=len(requests)-sum("estimated_cost" in v for v in values),
                estimates={k: format(v, "f") for k,v in amounts.items()} or None)


def intervals(events):
    """调用方只传入同一流，不跨时钟域求差。"""
    pending, spans = {}, {}
    pairs = {"tool.enter": "tool.return", "confirmation.begin": "confirmation.end",
             "context.begin": "context.end", "input.accepted": "agent.terminal",
             "flow.begin": "flow.end", "request.begin": "request.end", "tool.queued": "worker.enter"}
    for e in events:
        f = e.fields
        key = (f.get("iteration"), f.get("index"), f.get("request"))
        if e.kind in pairs:
            pending[pairs[e.kind], key] = e.monotonic_ns
        start = pending.pop((e.kind, key), None)
        if start is not None and start <= e.monotonic_ns:
            spans.setdefault(e.kind, []).append((start, e.monotonic_ns))
    return {key: durations(value) for key, value in spans.items()}


def durations(spans):
    work = union = end = 0
    for a, b in sorted(spans):
        work += b-a
        union += max(0, b-max(a, end))
        end = max(end, b)
    return {"work_ns": work, "union_ns": union}
