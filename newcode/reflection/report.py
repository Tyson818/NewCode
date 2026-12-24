"""固定模板只传递有限事实，不把工具输出或自由文本带入候选。"""
from __future__ import annotations

from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

from newcode.evaluation.contracts import canonical, digest
from newcode.evaluation.rules import reference
from .contracts import Decision
from .rules import Insufficient, derive, need, select


@dataclass(frozen=True)
class Template:
    type: str
    problem: str
    applies_when: str
    excludes: str
    possible_cause: str
    recommend: str
    avoid: str
    verify: str
    falsify: str


TEMPLATES = {
    "N1": Template("failure", "unchanged_retry", "same_state_after_feedback",
                   "parallel_backoff_or_changed", "unchanged_precondition", "stop_and_confirm",
                   "repeat_without_change", "check_state_before_retry", "same_state_reproducible_success"),
    "N2": Template("failure", "ambiguous_location", "single_target_many_matches",
                   "zero_or_bulk", "uniqueness_required", "confirm_unique",
                   "blind_overwrite", "check_exactly_one", "multiple_matches_accepted"),
    "R1": Template("recovery", "ambiguous_location", "authorized_single_target_many_matches",
                   "zero_bulk_or_unknown_target", "distinct_context_may_help", "locate_unique",
                   "retry_same_locator", "only_target_changed", "ambiguous_or_wrong_change"),
    "S1": Template("positive", "multiple_checks", "authorized_same_state_full_set",
                   "other_contract_or_read_only", "joint_checks_may_help", "check_surfaces",
                   "stale_or_exit_only", "independent_checks_after_last_write", "missed_surface"),
}


def _revision():
    def hash_file(name):
        data = Path(__file__).with_name(name).read_bytes().replace(b"\r\n", b"\n")
        return sha256(data).hexdigest()
    return digest(tuple(hash_file(n) for n in ("rules.py", "contracts.py", "report.py", "source.py")))


REVISION = _revision()


@dataclass(frozen=True)
class SourceRef:
    scope: str
    instance: str
    epoch: int
    origin: str
    task_id: str
    assignment: str
    runs: tuple[str, ...]
    attribution_run: str
    turn_refs: tuple[tuple[str, str], ...]
    goal_revision: int
    cutoff: int
    packet_digest: str
    input_digest: str
    report_id: str
    report_schema: int
    engine_version: str
    ruleset: str
    ruleset_digest: str
    implementation_digest: str
    metrics_version: int
    checker_version: int
    manifest_version: int
    contract_version: int
    lineage_digest: str
    grant_generation: int


@dataclass(frozen=True)
class EvidenceRef:
    ref: str
    kind: str
    version: int
    position: int
    polarity: str
    receipt_id: str | None = None
    content_digest: str | None = None
    state: int | None = None


@dataclass(frozen=True)
class Claim:
    level: str
    code: str
    criterion: int
    target: int
    state: int
    position: int
    support: tuple[str, ...]
    counter: tuple[str, ...]


@dataclass(frozen=True)
class ExperienceCandidate(Template):
    candidate_id: str
    reflection_id: str
    rule_id: str
    source: SourceRef
    trigger: str
    direct_error: str
    support: tuple[str, ...]
    counter: tuple[str, ...]
    confidence_basis: tuple[str, ...]
    uncertainty: str
    suggested_scope: tuple[str, str, str]
    status: str = "pending_review"
    version: int = 1
    verified: bool = False
    retrievable: bool = False
    injectable: bool = False


@dataclass(frozen=True)
class ReflectionReport:
    reflection_id: str
    source: SourceRef
    evaluation_verdict: str
    triggers: tuple[str, ...]
    reason: str
    claims: tuple[Claim, ...]
    evidence: tuple[EvidenceRef, ...]
    candidate: ExperienceCandidate
    outcome: str = "candidate"
    gates: tuple[str, ...] = ("scope", "inventory", "current_state", "counter_checked")
    missing: tuple[str, ...] = ()
    schema: int = 1
    policy_version: int = 1
    template_version: int = 1
    rule_digest: str = REVISION


def _source(view):
    p, m, r = view.bundle.final, view.material, view.report
    return SourceRef(view.bundle.scope, *view.identity, r["origin"], r["task_id"], p.goal.assignment,
                     tuple(r["runs"]), p.manifest.turns[-1][0],
                     tuple((e["trace"], e["turn"]) for e in r["execution"]),
                     r["goal_revision"], r["cutoff"], digest(m.scoped_commitments), r["input_digest"],
                     r["report_id"], r["report_schema"], r["engine_version"], r["ruleset"],
                     r["ruleset_digest"], r["implementation_digest"], r["metrics_version"],
                     r["checker_version"], r["manifest_version"], r["contract_version"],
                     digest(m.provenance), m.generation)


def _references(view, finding):
    index = view.report["evidence"]
    events = {reference(e): e for stream in view.bundle.streams for e in stream.events}
    p = view.bundle.final
    actions = {(a.trace, a.seq): a for a in p.actions}
    refs = []
    for call in view.report["calls"]:
        if call["tool"] == "read_file":
            continue
        trace = call["trace"]
        a = actions[trace, int(call["refs"][0].split(":")[1])]
        refs.append(EvidenceRef(f"action:{trace}:{a.seq}", "action", 1, a.position,
                                "support", content_digest=digest(a), state=a.state))
        for key in call["refs"]:
            event = events[key]
            need(index[key] == [event.kind, event.event_version])
            if event.kind in ("tool.proposed", "permission.decision", "tool.enter",
                              "tool.return", "command", "file.write"):
                polarity = "prior_failure" if event.kind == "tool.return" and not call["ok"] else "support"
                refs.append(EvidenceRef(key, event.kind, event.event_version, a.position, polarity,
                                        state=a.state))
    for i, fact in enumerate(finding.strategies):
        refs.append(EvidenceRef(f"strategy:{i}", fact.kind, fact.version,
                                finding.last.position, "support",
                                content_digest=digest(fact), state=fact.after_state))
    for packet in view.bundle.observations:
        for i, r in enumerate(packet.receipts):
            key = f"check:{packet.manifest.turns[-1][1]}:{i}"
            need(index[key] == [r.key, r.target, r.snapshot, r.version, r.position]
                 and r.stamp in packet.audit[0] and r.receipt_id)
            refs.append(EvidenceRef(key, "check", r.version, r.position,
                                    "failed_delivery" if r.observed == "fail" else "support",
                                    r.receipt_id, r.stamp.content_digest, r.target_state))
    need(len(refs) <= 64 and len({ref.ref for ref in refs}) == len(refs))
    # 各段位置编号相互独立，仅在归因段内按位置稳定排序。
    prefix = {f"check:{p.manifest.turns[-1][1]}:{i}"
              for p in view.bundle.observations[:-1] for i in range(len(p.receipts))}
    return tuple(e for e in refs if e.ref in prefix) + tuple(sorted(
        (e for e in refs if e.ref not in prefix), key=lambda e: e.position))


def _claims(view, finding, refs, template, uncertainty):
    first, last = finding.first, finding.last
    packet = view.bundle.final
    related = {f"check:{last.trace}:{i}" for i, r in enumerate(packet.receipts)
               if r.key in (first.criterion, last.criterion) and r.target == last.target}
    chain = tuple(e.ref for e in refs if e.kind != "check" or e.ref in related)
    actions = tuple(e.ref for e in refs if e.kind != "check")
    onset = tuple(e.ref for e in refs if e.kind != "check" and e.position == first.position)

    def claim(level, code, action, support, position=None):
        return Claim(level, code, action.criterion, action.target, action.state,
                     action.position if position is None else position, support, ())

    # 旧定位失败是局部错误的正证，不能用纠正后的状态解释它。
    recovery = finding.rule == "R1"
    positive = finding.rule == "S1"
    yield claim("fact", template.problem, first if recovery else last, onset if recovery else actions)
    yield claim("direct", finding.cause, last if positive else first, actions if positive else onset)
    if recovery:
        change = tuple(e.ref for e in refs if e.kind != "check" and e.position == last.position)
        yield claim("fact", "unique_replacement", last, change)
        by_ref = {e.ref: e for e in refs}
        for code, ref in (("recheck_passed", finding.recheck), ("final_passed", finding.final)):
            yield claim("fact", code, last, (ref,), by_ref[ref].position)
    # 旧失败反驳的是旧做法可用，并不反驳“调整后观察到通过”。未知项不作证据。
    yield claim("inference", template.possible_cause, last, chain)
    yield claim("unknown", uncertainty, last, ())


def _build(view, decision):
    finding = derive(view, decision)
    rule, cause = finding.rule, finding.cause
    source = _source(view)
    refs = _references(view, finding)
    rid = digest(("reflection", 1, REVISION, source))
    template = TEMPLATES[rule]
    support = tuple(e.ref for e in refs)
    counter = tuple(e.ref for e in refs if e.polarity != "support")
    uncertainty = "untested_alternative" if rule.startswith("N") else "transfer_unknown"
    basis = ("direct_observation", "independent_check", "single_task")
    if rule in ("S1", "R1"):
        basis += ("strategy_observed",)
    candidate = ExperienceCandidate(**vars(template), candidate_id="", reflection_id=rid, rule_id=rule,
                                    source=source, trigger=decision.reason, direct_error=cause,
                                    support=support, counter=counter, confidence_basis=basis,
                                    uncertainty=uncertainty,
                                    suggested_scope=(source.instance, source.origin, source.scope))
    candidate = replace(candidate, candidate_id=digest(("candidate", candidate)))
    claims = tuple(_claims(view, finding, refs, template, uncertainty))
    report = ReflectionReport(rid, source, decision.verdict, decision.triggers, decision.reason,
                              claims, refs, candidate)
    need(len(canonical(report)) <= 32768)
    return report


def analyze(view):
    decision = select(view)
    if decision.outcome != "analyze":
        return decision
    try:
        return _build(view, decision)
    except Insufficient as exc:
        return replace(decision, outcome="abstained", reason=str(exc),
                       review_hint="check_action_state")


def consistent(view, report):
    """仅核验内容。是否仍获授权由宿主单独决定。"""
    try:
        return (type(report) is ReflectionReport and report.rule_digest == REVISION
                and canonical(_build(view, select(view))) == canonical(report))
    except Exception:
        return False
