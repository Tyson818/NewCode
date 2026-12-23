"""T1.1 只包含已筛选的内存事实。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping
from uuid import UUID


@dataclass(frozen=True)
class Identity:
    scope_id: UUID
    origin: str
    session_ref: UUID
    generation: int
    task_id: UUID
    run_id: UUID
    goal_rev: int
    turn_id: UUID
    trace_id: UUID
    boundary: str
    constraints: tuple[str, ...]
    constraint_coverage: str
    temporary_session: bool
    semantics: str = "not_retained"


@dataclass(frozen=True)
class TaskLink:
    action: str
    previous: Identity


@dataclass(frozen=True)
class TraceEvent:
    event_id: UUID
    trace_id: UUID
    seq: int
    kind: str
    monotonic_ns: int
    utc_ns: int
    fields: Mapping[str, str | int | bool]
    event_version: int = 1
    policy_version: int = 1


@dataclass(frozen=True)
class Capture:
    identity: Identity
    events: tuple[TraceEvent, ...]
    lost: int
    capture_completeness: str
    persistence_status: str = "not_applicable"

    @property
    def trace_integrity(self) -> str:
        return "capture_only" if self.capture_completeness == "complete" else "incomplete"
