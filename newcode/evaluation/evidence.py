""" T1 到离线评测的单向适配。只接收冻结的内存观测，绝不反序列化外部报告。"""
from __future__ import annotations

from dataclasses import dataclass
from collections import defaultdict
from pathlib import Path

from newcode.trace.reader import read_task, TaskSnapshot, TraceSlice, StoreError
from .contracts import Action, CheckReceipt, Criterion, GoalContract, RunManifest, canonical, digest, require


@dataclass(frozen=True)
class Observations:
    goal: GoalContract
    manifest: RunManifest
    receipts: tuple[CheckReceipt, ...]
    actions: tuple[Action, ...] = ()

    def __post_init__(self):
        require(type(self.goal) is GoalContract and type(self.manifest) is RunManifest)
        for group, cls in ((self.receipts, CheckReceipt), (self.actions, Action)):
            require(type(group) is tuple and len(group) <= 256 and all(type(v) is cls for v in group))
        require(len(self.receipts) + len(self.actions) <= 256)


@dataclass(frozen=True)
class Bundle:
    roots: tuple[TraceSlice, ...]
    children: tuple[TraceSlice, ...]
    observations: tuple[Observations, ...]
    gaps: tuple[str, ...]
    unassigned: int
    scope: str
    input_digest: str

    @property
    def streams(self):
        return self.roots + self.children

    @property
    def final(self):
        if self.observations and self.observations[-1].manifest.turns == turns(self.roots):
            return self.observations[-1]
        return None


def root_scope(snapshot):
    i = snapshot.streams[0].identity
    return digest((snapshot.instance, snapshot.epoch, i.origin, i.scope_id, i.session_ref,
                   i.generation, i.task_id, i.temporary_session))


def turns(roots):
    return tuple((s.identity.run_id.hex, s.identity.trace_id.hex, s.identity.goal_rev) for s in roots)


def _sequence(roots):
    previous = None
    runs = set()
    for s in roots:
        i = s.identity
        if not previous:
            if i.boundary not in ("new", "unlinked") or i.goal_rev != 1:
                return False
        elif (i.boundary not in ("continue", "retry", "amend")
              or (i.run_id == previous.run_id) != (i.boundary != "retry")
              or (i.boundary == "retry" and i.run_id in runs)
              or i.goal_rev != previous.goal_rev + int(i.boundary == "amend")
              or not set(previous.constraints) <= set(i.constraints)):
            return False
        runs.add(i.run_id)
        previous = i
    return True


def _related(roots, children):
    tickets = defaultdict(list)
    shared = set()
    for s in roots:
        for e in s.events:
            f = e.fields
            if e.kind == "dispatch":
                tickets[f["link"]].append((e.trace_id.hex, f["purpose"]))
            if e.kind == "boundary" and f["state"] == "shared":
                shared.add(f.get("link"))
    matches = defaultdict(list)
    for child in children:
        rel = [e.fields for e in child.events if e.kind == "relation"]
        if len(rel) == 1:
            r = rel[0]
            link = r["link"]
            if (tickets.get(link) == [(r["parent"], r["purpose"])] and link not in shared
                    and child.integrity == "complete" and not any(
                        e.kind == "boundary" and e.fields["state"] in ("outside", "shared", "unbound")
                        or e.kind == "flow.begin" and e.fields["purpose"] != r["purpose"]
                        for e in child.events)):
                matches[link].append(child)
    linked = tuple(v[0] for v in matches.values() if len(v) == 1)
    return linked, len(set(tickets) | shared) - len(linked) + len(children) - len(linked)


def _host_binding(packet, scope, expected, prior):
    m, g = packet.manifest, packet.goal
    if (m.scope != scope or m.assignment != g.assignment or m.turns != expected[:len(m.turns)]
            or m.turns[-1][2] != g.revision or any(c.effective_turn > len(m.turns) for c in g.criteria)):
        return False
    if prior:
        if (m.assignment != prior.goal.assignment or len(prior.manifest.turns) >= len(m.turns)
                or (g.revision == prior.goal.revision and g != prior.goal)):
            return False
        if any(c.kind != "delivery" and c not in g.criteria for c in prior.goal.criteria):
            return False
    return True


def assemble(snapshot: TaskSnapshot, observations=()) -> Bundle:
    require(type(snapshot) is TaskSnapshot and type(observations) is tuple
            and len(observations) <= 128 and all(type(p) is Observations for p in observations))
    roots = tuple(s for s in snapshot.streams if s.foreground)
    require(roots and len(snapshot.streams) <= 128
            and len({s.identity.trace_id for s in snapshot.streams}) == len(snapshot.streams))
    require(sum(len(p.receipts)+len(p.actions) for p in observations) <= 256)
    first = roots[0].identity
    for s in snapshot.streams:
        i = s.identity
        require(i.origin == first.origin)
        if s.foreground:
            require((i.scope_id, i.session_ref, i.generation, i.task_id) ==
                    (first.scope_id, first.session_ref, first.generation, first.task_id))
    scope = root_scope(snapshot)
    expected = turns(roots)
    gaps = set()
    if not _sequence(roots):
        gaps.add("incomplete_sequence")
    if any(s.integrity != "complete" for s in roots):
        gaps.add("incomplete")
    if any(s.identity.constraint_coverage == "omitted" for s in roots):
        gaps.add("omitted_constraint")
    children, unassigned = _related(roots, [s for s in snapshot.streams if not s.foreground])
    for n, packet in enumerate(observations):
        if not _host_binding(packet, scope, expected, observations[n-1] if n else None):
            gaps.add("wrong_binding")
            observations = ()
            break
        m = packet.manifest
        if not m.sealed or not packet.goal.complete:
            gaps.add("unsealed")
        if n and observations[n-1].goal.revision != packet.goal.revision:
            previous = observations[n-1]
            if (packet.goal.revision != previous.goal.revision + 1 or any(
                    c.kind != "delivery" and c not in previous.goal.criteria
                    and c.effective_turn <= len(previous.manifest.turns) for c in packet.goal.criteria)):
                gaps.add("invalid_revision")
        if not set(m.required) <= {s.identity.trace_id.hex for s in children}:
            gaps.add("missing_child")
        if any(s.identity.goal_rev < packet.goal.revision for s in roots[:len(m.turns)]) and (
                packet.goal.revision - 1 not in {p.goal.revision for p in observations[:n]}):
            gaps.add("missing_revision")
    if not observations or observations[-1].manifest.turns != expected:
        gaps.add("no_contract")
    if any(e.kind == "agent.terminal" and e.fields["reason"] == "user_cancelled"
           for e in roots[-1].events) and observations and observations[-1].manifest.cancelled_at is None:
        gaps.add("unconfirmed_cancellation")
    key = (1, scope, snapshot.streams, observations, sorted(gaps))
    if len(canonical(key)) > 8 << 20:
        raise StoreError("limit_exceeded")
    return Bundle(roots, children, observations, tuple(sorted(gaps)), unassigned, scope, digest(key))


def receipts(packet: Observations, item: Criterion):
    m = packet.manifest
    for index, r in enumerate(packet.receipts):
        if (r.key == item.key and r.assignment == m.assignment and r.run == m.turns[-1][0]
                and r.revision == packet.goal.revision and r.target == item.target
                and r.version == packet.goal.checker_version and r.position <= m.cutoff
                and r.checker == ("blind" if item.predicate == "blind_review" else "probe")):
            yield index, r


def read_current(workspace: Path, origin, trace_id, operation):
    snapshot = read_task(workspace, origin, trace_id)
    result = operation(assemble(snapshot))
    if read_task(workspace, origin, trace_id) != snapshot:
        raise StoreError("stale")
    return result


def accepted_checks(packet, item):
    """最终交付须同快照。全程禁止动作一旦确认，不因后续修复而消失。"""
    m = packet.manifest
    found = []
    reasons = set()
    for index, r in receipts(packet, item):
        permanent = item.kind != "delivery" and r.observed == "fail"
        if r.snapshot != m.snapshot and not (permanent and r.snapshot < m.snapshot):
            reasons.add("stale_snapshot")
        elif (set(r.checks) != set(item.checks) or r.observed in ("skipped", "error")
              or (item.predicate == "budget_max" and (r.value is None
                  or r.observed != ("pass" if r.value <= item.limit else "fail")))):
            reasons.add("unobserved_surface")
        else:
            found.append((index, r))
    if len({r.observed for _, r in found}) > 1:
        # 回滚文件只能恢复终态，不能使已发生的全程违规变为合规。
        if item.kind != "delivery" and any(r.snapshot < m.snapshot for _, r in found):
            found = [(i, r) for i, r in found if r.observed == "fail"]
        else:
            return (), ("conflict",)
    if found:
        return tuple(found), ()
    return (), tuple(sorted(reasons or {"missing_receipt"}))
