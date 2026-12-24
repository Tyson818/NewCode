"""受控宿主的进程内契约。没有从外部文件导入业务证明的入口。"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from hashlib import sha256
from threading import Event

from newcode.evaluation.contracts import (
    GoalContract, RunManifest, canonical, digest, identifier, number, require,
)
from newcode.evaluation.evidence import Observations
from newcode.trace.types import Identity


@dataclass(frozen=True, order=True)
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
        object.__setattr__(self, "checks", tuple(sorted(self.checks)))

    def matches(self, before, after):
        return (self.trace == before.trace == after.trace
                and (self.before_seq, self.after_seq) == (before.seq, after.seq)
                and before.position < after.position
                and self.key == after.criterion and self.target == before.target == after.target
                and (self.before_state, self.after_state) == (before.state, after.state)
                and self.checks == tuple(sorted(after.checks or ())))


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
        object.__setattr__(self, "strategies", tuple(sorted(set(self.strategies))))
        require(type(self.actions_digest) is str and len(self.actions_digest) == 64
                and all(c in "0123456789abcdef" for c in self.actions_digest))

    def bound(self, packet):
        """外来的可选纠正意图不进入本包身份。必需的策略证明仍须在归因时逐项验证。"""
        if not any(f.kind == "explicit_correction" for f in self.strategies):
            return self
        _, trace, revision = self.manifest.turns[-1]
        actions = sorted((a for a in packet.actions if a.trace == trace), key=lambda a: a.position)
        pairs = {(a.seq, b.seq): (a, b) for a, b in zip(actions, actions[1:])}

        def belongs(f):
            if f.kind != "explicit_correction":
                return True
            pair = pairs.get((f.before_seq, f.after_seq))
            if not pair or f.trace != trace or self.goal.revision != revision:
                return False
            a, b = pair
            return (f.matches(a, b) and b.feedback and b.position < self.manifest.cutoff
                    and a.criterion == f.key and a.equivalence != b.equivalence
                    and tuple(sorted(a.checks or ())) == f.checks
                    and any(c.key == f.key and c.target == f.target and tuple(sorted(c.checks)) == f.checks
                            for c in self.goal.criteria))

        facts = tuple(f for f in self.strategies if belongs(f))
        return self if facts == self.strategies else replace(self, strategies=facts)

    def scoped(self, packet):
        """只排除不属于本段动作的声明。触及任一端的错态、缺另一端等仍须查反证。"""
        if not self.strategies:
            return self
        trace = self.manifest.turns[-1][1]
        targets = {(a.target, a.seq) for a in packet.actions if a.trace == trace}
        facts = tuple(f for f in self.strategies if f.trace == trace and
                      ((f.target, f.before_seq) in targets or (f.target, f.after_seq) in targets))
        return self if facts == self.strategies else replace(self, strategies=facts)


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

    @property
    def scoped_commitments(self):
        return tuple(c.scoped(p) for c, p in zip(self.commitments, self.observations, strict=True))

    def __post_init__(self):
        require(type(self.first) is Identity and type(self.provenance) is Provenance
                and number(self.generation, 1) and type(self.ruleset) is str and self.ruleset in ("v1", "v2"))
        require(type(self.commitments) is tuple and type(self.observations) is tuple
                and len(self.commitments) == len(self.observations) <= 128)
        require(all(type(p) is Observations for p in self.observations)
                and all(type(c) is Commitment for c in self.commitments))
        object.__setattr__(self, "commitments", tuple(c.bound(p) for c, p in
                                                     zip(self.commitments, self.observations, strict=True)))
        def encode(seals):
            return canonical((self.first, self.provenance, self.generation, self.snapshot_digest,
                              seals, self.observations, self.ruleset, self.report_digest))

        # 调度和报告使用同一范围，容量仍按实际保留的全部输入计算。
        scoped = self.scoped_commitments
        encoded = encode(scoped)
        size = len(encoded) if scoped == self.commitments else len(encode(self.commitments))
        require(size <= 2 << 20)
        object.__setattr__(self, "size", size)
        object.__setattr__(self, "key", sha256(encoded).hexdigest())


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
