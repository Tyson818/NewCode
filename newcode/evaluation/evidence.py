""" T1 到离线评测的单向适配。只接收冻结的内存观测，绝不反序列化外部报告。"""
from __future__ import annotations

from dataclasses import dataclass, replace
from collections import Counter, defaultdict
from functools import cached_property
from pathlib import Path

from newcode.trace.reader import read_task, TaskSnapshot, TraceSlice, StoreError
from .contracts import Action, CheckReceipt, Criterion, GoalContract, RunManifest, canonical, digest, require


def _inventory(manifest, rows, goal):
    stamps = {r.stamp for r in rows}
    if not manifest.issued:
        return tuple(sorted(stamps))
    if any(s.numbered for s in manifest.issued):
        # 正式签发已封存。投递侧不得增加、重签或替换任何一项。
        return manifest.issued
    # 旧受信内存构造器允许用新观测构造另一个单项草稿。已有多份签发记录时
    # 保留每份承诺，删减、重排或重投已有观测不产生新的签发。
    previous = set(manifest.issued)
    counts = Counter(s.key for s in previous)
    changed = {s.key for s in stamps - previous}
    hard = {c.key for c in goal.criteria if c.kind != "delivery" or c.critical}
    retain = {s for s in previous if s.key not in changed or counts[s.key] > 1
              or s.key in hard and s.measured_or_adverse}
    return tuple(sorted(stamps | retain))


@dataclass(frozen=True)
class Observations:
    goal: GoalContract
    manifest: RunManifest
    receipts: tuple[CheckReceipt, ...]
    actions: tuple[Action, ...] = ()

    @cached_property
    def binding(self):
        m = self.manifest
        scope = (self.goal, m.scope, m.turns, m.snapshot, m.cutoff, m.first_snapshot,
                 sorted(m.required), m.cancelled_at)
        return digest((scope, "measurement_only") if m.measurement_only else scope)

    def __post_init__(self):
        require(type(self.goal) is GoalContract and type(self.manifest) is RunManifest)
        for group, cls in ((self.receipts, CheckReceipt), (self.actions, Action)):
            require(type(group) is tuple and len(group) <= 256 and all(type(v) is cls for v in group))
        require(len(self.receipts) + len(self.actions) <= 256)
        # 受信宿主首次装配时绑定标准和尝试，重新装配不得重签旧回执。
        binding = self.binding
        rows = tuple(r if r.binding else replace(r, binding=binding) for r in self.receipts)
        m = self.manifest
        inventory = _inventory(m, rows, self.goal)
        object.__setattr__(self, "manifest", replace(
            m, issued=inventory, required=tuple(sorted(m.required)),
            goal_digest=m.goal_digest or digest(self.goal)))
        ordered = tuple(sorted(set(rows), key=lambda r: (r.position, r.key, canonical(r))))
        if self.receipts != ordered:
            object.__setattr__(self, "receipts", ordered)
        criteria = {c.key: c for c in self.goal.criteria}
        # 未显式给出集合的受信旧动作，在原修订首次装配时固定，不随新契约扩张。
        legacy = not any(stamp.numbered for stamp in inventory)
        actions = tuple(replace(a, checks=criteria[a.criterion].checks)
                        if legacy and a.checks is None and a.criterion in criteria else a for a in self.actions)
        object.__setattr__(self, "actions", tuple(sorted(actions, key=canonical)))

    @cached_property
    def audit(self):
        """返回核验通过的索引与每个缺失或冲突的承诺。仅同号、同摘要重投幂等。"""
        issued = set(self.manifest.issued)
        delivered = {r.stamp for r in self.receipts}
        ids = Counter(s.receipt_id for s in issued)
        present = {s.receipt_id for s in delivered}
        # 未登记的同号异文不能抹去仍可与原摘要核对的违规。
        verified = frozenset(s for s in issued & delivered if ids[s.receipt_id] == 1)
        problems = tuple((s, "missing_receipt" if s.receipt_id not in present else "receipt_conflict")
                         for s in sorted((issued | delivered) - verified))
        return verified, problems


@dataclass(frozen=True)
class Bundle:
    roots: tuple[TraceSlice, ...]
    children: tuple[TraceSlice, ...]
    observations: tuple[Observations, ...]
    gaps: tuple[str, ...]
    unassigned: int
    scope: str
    input_digest: str
    issues: tuple[tuple[int, str], ...]
    parents: tuple[int, ...]  # 每条已归属子流对应的派发轮，从 1 开始
    uncertain_turns: tuple[int, ...]

    @property
    def streams(self):
        return self.roots + self.children

    @property
    def final(self):
        if self.observations and self.observations[-1].manifest.turns == turns(self.roots):
            return self.observations[-1]
        return None


def root_scope(snapshot):
    i = next(s.identity for s in snapshot.streams if s.foreground)
    return digest((snapshot.instance, snapshot.epoch, i.origin, i.scope_id, i.session_ref,
                   i.generation, i.task_id, i.temporary_session))


def turns(roots):
    return tuple((s.identity.run_id.hex, s.identity.trace_id.hex, s.identity.goal_rev) for s in roots)


def _sequence(roots):
    previous = None
    runs = set()
    for turn, s in enumerate(roots, 1):
        i = s.identity
        if not previous:
            if i.boundary not in ("new", "unlinked") or i.goal_rev != 1:
                return turn
        elif (i.boundary not in ("continue", "retry", "amend")
              or (i.run_id == previous.run_id) != (i.boundary != "retry")
              or (i.boundary == "retry" and i.run_id in runs)
              or i.goal_rev != previous.goal_rev + int(i.boundary == "amend")
              or not set(previous.constraints) <= set(i.constraints)):
            return turn
        runs.add(i.run_id)
        previous = i
    return None


def _related(roots, children):
    tickets, candidates = defaultdict(list), defaultdict(list)
    shared, uncertain = set(), set()
    for turn, s in enumerate(roots, 1):
        for e in s.events:
            f = e.fields
            if e.kind == "dispatch":
                tickets[f["link"]].append((turn, s.identity.trace_id.hex, f["purpose"]))
            if e.kind == "boundary" and f["state"] == "shared":
                shared.add(f.get("link"))
                uncertain.add(turn)
    for child in children:
        relations = [e.fields for e in child.events if e.kind == "relation"]
        for r in relations:
            candidates[r["link"]].append((child, r, len(relations)))
    # 有子关系却找不到原始票据时，也不能声称该轮观测完整。
    turns_by_id = {s.identity.trace_id.hex: n for n, s in enumerate(roots, 1)}
    for link in candidates.keys() - tickets.keys():
        uncertain.update(turns_by_id[r["parent"]] for _, r, _ in candidates[link]
                         if r["parent"] in turns_by_id)
    linked, parents = [], []
    for link, owners in tickets.items():
        if len(owners) == len(candidates[link]) == 1 and link not in shared:
            turn, parent, purpose = owners[0]
            child, rel, count = candidates[link][0]
            if (count == 1 and (parent, purpose) == (rel["parent"], rel["purpose"])
                    and child.integrity == "complete" and not any(
                        e.kind == "boundary" and e.fields["state"] in ("outside", "shared", "unbound")
                        or e.kind == "flow.begin" and e.fields["purpose"] != purpose
                        for e in child.events)):
                linked.append(child)
                parents.append(turn)
                continue
        uncertain.update(t for t, _, _ in owners)
    unassigned = len(set(tickets) | shared) + len(children) - 2*len(linked)
    pairs = sorted(zip(linked, parents), key=lambda pair: pair[0].identity.trace_id.hex)
    return (tuple(s for s, _ in pairs), tuple(n for _, n in pairs),
            unassigned, tuple(sorted(uncertain)))


def _host_binding(packet, scope, expected, prior):
    m, g = packet.manifest, packet.goal
    if (m.goal_digest != digest(g) or m.scope != scope or m.assignment != g.assignment or m.turns != expected[:len(m.turns)]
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
    issues = set()
    invalid = _sequence(roots)
    if invalid:
        issues.add((invalid, "incomplete_sequence"))
    for n, s in enumerate(roots, 1):
        if s.integrity != "complete":
            issues.add((n, "incomplete"))
        if s.identity.constraint_coverage == "omitted":
            issues.add((n, "omitted_constraint"))
    auxiliary = tuple(sorted((s for s in snapshot.streams if not s.foreground),
                             key=lambda s: s.identity.trace_id.hex))
    children, parents, unassigned, uncertain = _related(roots, auxiliary)
    # Run 和修订的截止来自 T1 身份链，不由实际剩下的包决定。
    ends = {n for n, s in enumerate(roots) if n and s.identity.boundary in ("retry", "amend")}
    ends.add(len(roots))
    valid = []
    ordered = sorted(observations, key=lambda p: (len(p.manifest.turns), canonical(p)))
    for packet in ordered:
        m = packet.manifest
        end = len(m.turns)
        prior = valid[-1] if valid else None
        if not _host_binding(packet, scope, expected, prior):
            issues.add((min(end, len(roots)), "wrong_binding"))
            continue
        if not m.sealed or not packet.goal.complete:
            issues.add((end, "unsealed"))
        if prior and prior.goal.revision != packet.goal.revision:
            if (packet.goal.revision != prior.goal.revision + 1 or any(
                    c.kind != "delivery" and c not in prior.goal.criteria
                    and c.effective_turn <= len(prior.manifest.turns) for c in packet.goal.criteria)):
                issues.add((end, "invalid_revision"))
                continue
        if not set(m.required) <= {s.identity.trace_id.hex for s, t in zip(children, parents) if t <= end}:
            issues.add((end, "missing_child"))
        if any(e.kind == "agent.terminal" and e.fields["reason"] == "user_cancelled"
               for e in roots[end-1].events) and m.cancelled_at is None:
            issues.add((end, "unconfirmed_cancellation"))
        valid.append(packet)
        ends.discard(end)
    for end in ends:
        issues.add((end, "no_contract" if end == len(roots) else "missing_checkpoint"))
    gaps = tuple(sorted({reason for _, reason in issues}))
    key = (1, scope, roots + auxiliary, ordered, gaps)
    if len(canonical(key)) > 8 << 20:
        raise StoreError("limit_exceeded")
    return Bundle(roots, children, tuple(valid), gaps, unassigned, scope, digest(key),
                  tuple(sorted(issues)), parents, uncertain)


def receipts(packet: Observations, item: Criterion):
    m = packet.manifest
    binding = packet.binding
    verified, _ = packet.audit
    for index, r in enumerate(packet.receipts):
        if (r.stamp in verified and r.binding == binding and r.key == item.key and r.assignment == m.assignment and r.run == m.turns[-1][0]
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


def snapshot_checks(rows, item):
    """只在同一对象、同一快照内判定，先查冲突再判断标签。"""
    valid = [(i, r) for i, r in rows if set(r.checks) == set(item.checks)
             and r.observed not in ("skipped", "error")]
    if not valid:
        return (), ("unobserved_surface" if rows else "missing_receipt",)
    states = {r.observed for _, r in valid}
    if item.predicate == "budget_max":
        values = {r.value for _, r in valid}
        if len(values) != 1 or len(states) != 1:
            return (), ("conflict",)
        value = next(iter(values))
        if value is None:
            return (), ("unobserved_surface",)
        # 可信的实测超限足以否决。限内数值本身不能覆盖失败标签。
        if value > item.limit:
            return tuple((i, replace(r, observed="fail")) for i, r in valid), (
                () if states == {"fail"} else ("numeric_conflict",))
        if states != {"pass"}:
            return (), ("conflict",)
    if len(states) != 1:
        return (), ("conflict",)
    if len(valid) != len(rows) and states != {"fail"}:
        return (), ("unobserved_surface",)
    return tuple(valid), ()


def accepted_checks(packet, item, *, snapshot=None):
    """终态、首验与复验共用判据。跨快照只继承硬性违规和未解决的硬冲突。"""
    final = packet.manifest.snapshot
    selected = final if snapshot is None else snapshot
    grouped = defaultdict(list)
    for i, r in receipts(packet, item):
        grouped[r.snapshot].append((i, r))
    # 终态核对整个签发清单。首验和恢复只核对各自阶段，不能让晚到缺件改写先前事实。
    def applies(row):
        return row.key == item.key and (snapshot is None or row.snapshot == snapshot)
    _, problems = packet.audit
    incomplete = {why for stamp, why in problems if applies(stamp)}
    if not grouped or selected > final:
        return (), tuple(sorted(incomplete or {"missing_receipt"}))
    matched = {r.stamp for group in grouped.values() for _, r in group}
    if any(applies(s) and s not in matched for s in packet.manifest.issued):
        incomplete.add("missing_receipt")
    if selected not in grouped:
        grouped[selected] = []
    current = ()
    veto = []
    reasons = set()
    for version, rows in sorted(grouped.items()):
        if version != selected and (snapshot is not None or item.kind == "delivery" or version > final):
            continue
        found, gaps = snapshot_checks(rows, item)
        if version == selected:
            current = found
            reasons.update(gaps if rows else ("stale_snapshot",))
        elif "conflict" in gaps:
            reasons.add("conflict")
        if found and found[0][1].observed == "fail":
            veto.extend(found)
            reasons.update(gaps)
    if veto:
        return tuple(veto), tuple(sorted(reasons))
    reasons.update(incomplete)
    return (() if reasons else current), tuple(sorted(reasons))
