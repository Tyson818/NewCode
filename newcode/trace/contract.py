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


@dataclass(frozen=True)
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


def freeze(item: Envelope, binding) -> Envelope:
    i, e = item.identity, item.event
    if (type(item) is not Envelope or type(i) is not Identity or type(e) is not TraceEvent
            or not number(item.epoch, 1) or item.epoch != binding.epoch
            or item.instance != binding.instance or not choice(i.origin, (binding.domain,)) or binding.reading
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
    # 固定信封中最多 25 个 UUID、受限枚举及整数，给字段单独保留 1 KiB。
    if len(json.dumps(dict(fields))) > 1024:
        raise ValueError("oversize")
    frozen = TraceEvent(e.event_id, e.trace_id, e.seq, e.kind, e.monotonic_ns, e.utc_ns,
                        fields, e.event_version, e.policy_version)
    return Envelope(item.instance, item.epoch, i, item.opened_ns, frozen, item.capture, item.required)
