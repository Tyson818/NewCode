"""入队与落库共用同一白名单。禁止泛化序列化业务对象。"""
from __future__ import annotations

from dataclasses import dataclass
import json
from uuid import UUID

from .privacy import constraints, validate
from .types import Identity, TraceEvent

# 除可重建的阶段细节外，优先保留执行与收尾事实。
NORMAL = frozenset({"iteration.begin", "context.begin", "context.end", "artifact.externalized",
                    "history.compacted", "tool.queued", "worker.enter", "checkpoint"})


@dataclass(frozen=True, slots=True)
class Envelope:
    instance: UUID
    epoch: int
    identity: Identity
    opened_ns: int
    event: TraceEvent
    capture: str | None = None
    required: tuple[UUID, ...] = ()


def number(value, minimum=0):
    return type(value) is int and minimum <= value < 2**63


def choice(value, allowed):
    return type(value) is str and value in allowed


@dataclass(frozen=True, slots=True, init=False)
class _FrozenEnvelope(Envelope):
    """只能由原始信封按白名单构造，队列与写端复用同一份有界编码。"""
    payload: str

    def __init__(self, item):
        e = item.event
        fields = _checked_fields(item)
        payload = json.dumps(dict(fields), sort_keys=True)
        if len(payload) > 1024:
            raise ValueError("oversize")
        event = TraceEvent(e.event_id, e.trace_id, e.seq, e.kind, e.monotonic_ns, e.utc_ns,
                           fields, e.event_version, e.policy_version)
        Envelope.__init__(self, item.instance, item.epoch, item.identity, item.opened_ns,
                          event, item.capture, item.required)
        object.__setattr__(self, "payload", payload)


def freeze(item: Envelope, binding) -> _FrozenEnvelope:
    if (item.instance != binding.instance or item.epoch != binding.epoch
            or item.identity.origin != binding.domain or binding.reading):
        raise ValueError("invalid_binding")
    if type(item) is _FrozenEnvelope:
        return item
    return _FrozenEnvelope(item)


def _checked_fields(item):
    i, e = item.identity, item.event
    if (type(item) is not Envelope or type(i) is not Identity or type(e) is not TraceEvent
            or not number(item.epoch, 1) or type(i.origin) is not str
            or not number(i.generation, 1) or not number(i.goal_rev, 1)
            or not choice(i.boundary, ("new", "unlinked", "continue", "retry", "amend"))
            or not choice(i.semantics, ("not_retained",))
            or not choice(i.constraint_coverage, ("host_supplied", "omitted", "unavailable"))
            or type(i.temporary_session) is not bool or type(i.constraints) is not tuple
            or len(i.constraints) > 8 or any(type(v) is not str for v in i.constraints)
            or constraints(i.constraints) != i.constraints
            or type(item.required) is not tuple or len(item.required) > 16
            or not all(type(v) is UUID for v in (i.scope_id, i.session_ref, i.task_id, i.run_id,
                       i.turn_id, i.trace_id, e.trace_id, e.event_id, item.instance, *item.required))
            or e.trace_id != i.trace_id or i.trace_id in item.required
            or not number(item.opened_ns) or not number(e.utc_ns) or not number(e.monotonic_ns)
            or not number(e.seq, 1) or e.seq > 4096
            or not number(e.event_version) or not number(e.policy_version)
            or e.event_version != 1 or e.policy_version != 1):
        raise ValueError("invalid_contract")
    fields = validate(e.kind, dict(e.fields))
    if i.origin == "webhook" and not (
            e.kind in {"trace.open","trace.seal","flow.end"} or
            (e.kind == "flow.begin" and fields["purpose"] == "webhook") or
            (e.kind == "boundary" and fields["state"] in {"accepted","delivered","timeout","cancel","error"})):
        raise ValueError("restricted")
    if e.kind == "trace.seal":
        if not choice(item.capture, ("complete", "partial", "unknown")):
            raise ValueError("invalid_seal")
    elif item.capture is not None or item.required:
        raise ValueError("invalid_contract")
    return fields
