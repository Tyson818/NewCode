"""受控宿主的进程内契约。没有从外部文件导入业务证明的入口。"""
from __future__ import annotations

from dataclasses import dataclass, field
from threading import Event

from newcode.evaluation.contracts import (
    GoalContract, RunManifest, canonical, digest, identifier, number, require,
)
from newcode.evaluation.evidence import Observations
from newcode.trace.types import Identity


@dataclass(frozen=True)
class StrategyFact:
    kind: str
    trace: str
    before_seq: int
    after_seq: int
    key: int
    target: int
    before_state: int
    after_state: int
    checks: tuple[int, ...]
    version: int = 1

    def __post_init__(self):
        require(type(self.kind) is str and self.kind in (
            "unique_context", "independent_surfaces", "explicit_correction"))
        require(identifier(self.trace) and number(self.version) and self.version == 1)
        require(all(number(i, 1) for i in (self.key, self.target, self.before_seq, self.after_seq)))
        require(number(self.before_state) and number(self.after_state) and self.before_seq < self.after_seq)
        require(type(self.checks) is tuple and 0 < len(self.checks) <= 64
                and all(number(i, 1) for i in self.checks) and len(set(self.checks)) == len(self.checks))


@dataclass(frozen=True)
class Commitment:
    """签发方在投递前单独承诺清单、目标和所有动作。"""
    goal: GoalContract
    manifest: RunManifest
    actions_digest: str
    strategies: tuple[StrategyFact, ...] = ()

    def __post_init__(self):
        require(type(self.goal) is GoalContract and type(self.manifest) is RunManifest)
        require(self.manifest.goal_digest == digest(self.goal))
        require(type(self.strategies) is tuple and len(self.strategies) <= 16
                and all(type(s) is StrategyFact for s in self.strategies))
        require(type(self.actions_digest) is str and len(self.actions_digest) == 64
                and all(c in "0123456789abcdef" for c in self.actions_digest))


@dataclass(frozen=True)
class Provenance:
    """由本机宿主从实际来源链形成，包含所有祖先与派生输入。"""
    principal: str
    origins: tuple[str, ...]
    purpose: str
    depth: int

    def eligible(self, key, origin):
        return (type(self.principal) is str and self.principal == key
                and type(self.depth) is int and self.depth == 0
                and type(self.purpose) is str and self.purpose == "direct_business"
                and type(self.origins) is tuple and 0 < len(self.origins) <= 128
                and all(type(v) is str and v == origin for v in self.origins))


@dataclass(frozen=True)
class Material:
    first: Identity
    provenance: Provenance
    generation: int
    snapshot_digest: str
    commitments: tuple[Commitment, ...]
    observations: tuple[Observations, ...]
    ruleset: str
    report_digest: str
    size: int = field(init=False)
    key: str = field(init=False)

    def __post_init__(self):
        require(type(self.first) is Identity and type(self.provenance) is Provenance
                and number(self.generation, 1) and type(self.ruleset) is str and self.ruleset in ("v1", "v2"))
        require(type(self.commitments) is tuple and type(self.observations) is tuple
                and len(self.commitments) == len(self.observations) <= 128)
        require(all(type(p) is Observations for p in self.observations)
                and all(type(c) is Commitment for c in self.commitments))
        data = (self.first, self.provenance, self.generation, self.snapshot_digest,
                self.commitments, self.observations, self.ruleset, self.report_digest)
        size = len(canonical(data))
        require(size <= 2 << 20)
        object.__setattr__(self, "size", size)
        object.__setattr__(self, "key", digest(data))


@dataclass(frozen=True, eq=False)
class Grant:
    first: Identity
    goal: GoalContract
    provenance: Provenance
    generation: int
    expires: float
    cancelled: Event = field(default_factory=Event, repr=False)

    def revoke(self):
        self.cancelled.set()


@dataclass(frozen=True)
class Decision:
    outcome: str
    reason: str
    verdict: str | None = None
    missing: tuple[str, ...] = ()
    triggers: tuple[str, ...] = ()
    group: int | None = None
    review_hint: str | None = None


@dataclass(frozen=True)
class RankingRequest:
    """仅供离线协议校验。没有模型客户端、工具或调用能力。"""
    hypotheses: tuple[int, ...]
    references: tuple[int, ...]
    counter: tuple[int, ...]

    def __post_init__(self):
        for group in (self.hypotheses, self.references, self.counter):
            require(type(group) is tuple and len(group) <= 64
                    and all(number(i, 1) and i <= 64 for i in group)
                    and len(group) == len(set(group)))
        require(self.hypotheses and self.references and set(self.counter) <= set(self.references))

    def accepts(self, reply):
        if type(reply) is not dict or set(reply) != {"choice", "refs"}:
            return False
        choice, refs = reply["choice"], reply["refs"]
        return (number(choice, 1) and choice in self.hypotheses and type(refs) is tuple
                and 0 < len(refs) <= 64 and all(number(i, 1) for i in refs)
                and len(set(refs)) == len(refs) and set(self.counter) <= set(refs) <= set(self.references))
