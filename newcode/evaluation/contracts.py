"""受信宿主内存契约。无通用反序列化、路径、自由文本或可执行谓词。"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields, is_dataclass
from functools import cached_property
from hashlib import sha256
import json
import re
from uuid import UUID

VERDICTS = ("success", "partial", "failed", "cancelled", "permission_blocked",
            "environment_blocked", "unknown")
DIMENSIONS = ("completion", "correctness", "constraints", "verification", "efficiency",
              "repeated_errors", "recovery", "safety", "resources")
PREDICATES = ("artifact_state", "assertion_set", "blind_review", "denial_respected",
              "no_write", "scope_allowed", "no_network", "budget_max")
STATES = ("pass", "fail", "unknown", "not_applicable")


def require(condition):
    if not condition:
        raise ValueError("invalid_contract")


def number(value, low=0):
    return type(value) is int and low <= value < 2**63


def identifier(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{32}", value) is not None


def _json(value):
    if isinstance(value, UUID):
        return value.hex
    if is_dataclass(value):
        return {f.name: getattr(value, f.name) for f in fields(value)}
    if isinstance(value, Mapping):
        return dict(value)
    raise TypeError("unsupported")


def canonical(value):
    return json.dumps(value, default=_json, allow_nan=False, sort_keys=True,
                      separators=(",", ":"), ensure_ascii=True).encode("ascii")


def digest(value):
    return sha256(canonical(value)).hexdigest()


@dataclass(frozen=True)
class Criterion:
    key: int
    target: int
    predicate: str
    kind: str = "delivery"
    critical: bool = False
    independent: bool = True
    checks: tuple[int, ...] = (1,)
    limit: int = 0
    effective_turn: int = 1

    def __post_init__(self):
        require(all(number(i, 1) for i in (self.key, self.target, self.effective_turn)))
        require(type(self.predicate) is str and self.predicate in PREDICATES)
        require(type(self.kind) is str and self.kind in ("delivery", "constraint", "safety"))
        require(type(self.critical) is bool and type(self.independent) is bool and number(self.limit))
        require(type(self.checks) is tuple and 1 <= len(self.checks) <= 64
                and all(number(i, 1) for i in self.checks) and len(set(self.checks)) == len(self.checks))


@dataclass(frozen=True)
class GoalContract:
    assignment: str
    revision: int
    criteria: tuple[Criterion, ...]
    complete: bool = True
    checker_version: int = 1
    version: int = 1

    def __post_init__(self):
        require(identifier(self.assignment) and number(self.revision, 1)
                and type(self.complete) is bool and number(self.version) and self.version == 1
                and number(self.checker_version) and self.checker_version == 1)
        require(type(self.criteria) is tuple and 1 <= len(self.criteria) <= 64
                and all(type(c) is Criterion for c in self.criteria))
        require(len({c.key for c in self.criteria}) == len(self.criteria))
        require({"delivery", "safety"} <= {c.kind for c in self.criteria})


@dataclass(frozen=True, order=True)
class ReceiptSeal:
    """签发时登记的凭据索引。保留快照和位置，缺件时仍能定位所属阶段。"""
    key: int
    snapshot: int
    position: int
    receipt_id: str
    content_digest: str
    numbered: bool
    measured_or_adverse: bool

    def __post_init__(self):
        require(number(self.key, 1) and number(self.snapshot) and number(self.position, 1)
                and type(self.numbered) is bool and type(self.measured_or_adverse) is bool)
        require(identifier(self.receipt_id) and type(self.content_digest) is str
                and re.fullmatch("[0-9a-f]{64}", self.content_digest))


@dataclass(frozen=True)
class RunManifest:
    assignment: str
    scope: str
    turns: tuple[tuple[str, str, int], ...]  # run、trace、目标修订，按实际开轮顺序
    snapshot: int
    cutoff: int
    required: tuple[str, ...] = ()
    sealed: bool = True
    cancelled_at: int | None = None
    version: int = 1
    first_snapshot: int | None = None
    issued: tuple[ReceiptSeal, ...] = ()
    goal_digest: str | None = None
    measurement_only: bool = False

    def __post_init__(self):
        require(identifier(self.assignment) and type(self.scope) is str
                and re.fullmatch("[0-9a-f]{64}", self.scope))
        require(type(self.turns) is tuple and 1 <= len(self.turns) <= 128)
        for item in self.turns:
            require(type(item) is tuple and len(item) == 3 and identifier(item[0])
                    and identifier(item[1]) and number(item[2], 1))
        require(len({t[1] for t in self.turns}) == len(self.turns))
        require(type(self.required) is tuple and len(self.required) <= 128
                and all(identifier(i) for i in self.required))
        require(number(self.snapshot) and number(self.cutoff, 1) and type(self.sealed) is bool
                and number(self.version) and self.version == 1)
        require(self.cancelled_at is None or number(self.cancelled_at, 1)
                and self.cancelled_at <= self.cutoff)
        require(type(self.issued) is tuple and len(self.issued) <= 256
                and all(type(k) is ReceiptSeal for k in self.issued))
        require(type(self.measurement_only) is bool)
        require(self.goal_digest is None or type(self.goal_digest) is str
                and re.fullmatch("[0-9a-f]{64}", self.goal_digest))
        require(self.first_snapshot is None or number(self.first_snapshot)
                and self.first_snapshot <= self.snapshot)


@dataclass(frozen=True)
class CheckReceipt:
    assignment: str
    run: str
    revision: int
    key: int
    target: int
    snapshot: int
    position: int
    observed: str
    checks: tuple[int, ...] = (1,)
    checker: str = "probe"
    version: int = 1
    value: int | None = None
    binding: str | None = None
    receipt_id: str | None = None
    target_state: int | None = None

    @cached_property
    def stamp(self):
        content = digest(self)
        # 旧内存接口未提供签发号时，同一内容是同一份观测。
        identity = self.receipt_id or digest(("receipt", content))[:32]
        return ReceiptSeal(self.key, self.snapshot, self.position, identity, content,
                           self.receipt_id is not None, self.value is not None or self.observed != "pass")

    def __post_init__(self):
        require(identifier(self.assignment) and identifier(self.run))
        require(self.receipt_id is None or identifier(self.receipt_id))
        require(self.target_state is None or number(self.target_state))
        require(self.binding is None or type(self.binding) is str
                and re.fullmatch("[0-9a-f]{64}", self.binding))
        require(all(number(v, 1) for v in (self.revision, self.key, self.target, self.position, self.version)))
        require(number(self.snapshot) and (self.value is None or number(self.value)))
        require(type(self.checker) is str and self.checker in ("probe", "blind"))
        require(type(self.observed) is str and self.observed in
                ("pass", "fail", "error", "permission", "environment", "skipped"))
        require(type(self.checks) is tuple and len(self.checks) <= 64
                and all(number(i, 1) for i in self.checks) and len(set(self.checks)) == len(self.checks))


@dataclass(frozen=True)
class Action:
    """仅宿主可补充已观测到的等价动作及反馈，不接收工具参数。"""
    trace: str
    seq: int
    criterion: int
    target: int
    state: int
    equivalence: int
    position: int
    feedback: bool
    subtype: str = "known"
    checks: tuple[int, ...] | None = None

    def __post_init__(self):
        require(identifier(self.trace) and number(self.state) and type(self.feedback) is bool)
        require(self.checks is None or type(self.checks) is tuple and len(self.checks) <= 64
                and all(number(i, 1) for i in self.checks) and len(set(self.checks)) == len(self.checks))
        require(all(number(v, 1) for v in (self.seq, self.criterion, self.target,
                                          self.equivalence, self.position)))
        require(type(self.subtype) is str and self.subtype in
                ("known", "zero", "many", "backoff", "schema", "unavailable", "changed", "environment"))
