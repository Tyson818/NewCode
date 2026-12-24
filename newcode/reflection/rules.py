"""确定性选择。仅分析最终封存片段，不拼接不同修订的动作。"""
from __future__ import annotations

from dataclasses import dataclass

from newcode.evaluation.contracts import Action
from .contracts import Decision, StrategyFact
from .source import Verified


def _trusted(call):
    return (call["origin"] == "model" and not call["invalid"] and call["executed"] is True
            and call["state"] == "returned" and call["permission"].get("decision") == "allow"
            and not call["rewritten"])


def _correction(view, group, markers):
    # 封存时已核对动作对。触发前还要确认它们是本根轮同一错误簇的实际前后尝试。
    root = view.bundle.roots[-1].identity
    if group["uncertain"] or root.task_id != view.material.first.task_id:
        return False
    attempts = group["attempts"]
    for fact in markers:
        if fact.kind != "explicit_correction" or fact.trace != root.trace_id.hex:
            continue
        calls = {c["refs"][0]: c for c in view.report["calls"]
                 if c["trace"] == fact.trace and _trusted(c)}
        for left, right in zip(attempts, attempts[1:]):
            a, b = calls.get(left["ref"]), calls.get(right["ref"])
            if (a and b and a["ok"] is False and right["kind"] == "adjusted"
                    and a["iteration"] < b["iteration"]
                    and (fact.key, fact.target) == (group["criterion"], group["target"])
                    and (fact.before_seq, fact.after_seq) ==
                    (int(left["ref"].split(":")[1]), int(right["ref"].split(":")[1]))):
                return True
    return False


def select(view: Verified) -> Decision:
    report, packet = view.report, view.bundle.final
    verdict = report["task"]["verdict"]
    groups = report["errors"]["groups"]
    markers = view.material.scoped_commitments[-1].strategies
    keys = {(a.trace, a.seq) for a in packet.actions}
    failed = {(f["key"], f["target"]) for f in report["findings"]
              if f["dimension"] == "delivery" and f["status"] == "fail"}
    choices = []
    for n, g in enumerate(groups):
        first = g["attempts"][0]["ref"]
        trace, seq, _ = first.split(":")
        if (trace, int(seq)) not in keys:
            continue
        triggers = []
        if verdict == "success" and g["recoverable"] and g["recovered"] and not g["uncertain"]:
            triggers.append("recovery")
        if g["repeats"]:
            triggers.append("repeat")
        if _correction(view, g, markers):
            triggers.append("correction")
        if (g["criterion"], g["target"]) in failed:
            triggers.append("failure")
        if triggers:
            priority = ("recovery", "repeat", "correction", "failure").index(triggers[0])
            choices.append((priority, g["criterion"], g["target"], g["first"], first, n, triggers))
    if choices:
        *_, n, triggers = min(choices)
        return Decision("analyze", triggers[0], verdict, triggers=tuple(triggers), group=n)
    planned = ("verify" in view.bundle.roots[-1].identity.constraints and
               any(c.predicate == "assertion_set" and len(c.checks) > 1 for c in packet.goal.criteria)
               and any(d["kind"] == "file.write" and d["state"] == "direct_tool"
                       for c in report["calls"] for d in c["evidence"]))
    if verdict == "success" and not groups and (planned or any(
            f.kind == "independent_surfaces" for f in markers)):
        return Decision("analyze", "valuable_success", verdict, triggers=("valuable_success",))
    if failed:
        return Decision("diagnostic", "unbound_failure", verdict, review_hint="action_binding_required")
    return Decision("skipped", "no_signal", verdict)


class Insufficient(Exception):
    """无法排除其他解释。"""


def need(condition, reason="insufficient_chain"):
    if not condition:
        raise Insufficient(reason)


@dataclass(frozen=True)
class Finding:
    rule: str
    cause: str
    first: Action
    last: Action
    recheck: str | None = None
    final: str | None = None
    strategies: tuple[StrategyFact, ...] = ()


def _chain(view):
    packet = view.bundle.final
    actions = {(a.trace, a.seq): a for a in packet.actions}
    need(len(actions) == len(packet.actions) and not view.report["errors"]["repeat_unknown"])
    # 首版只接受能逐一解释的单一写入链。跨片段、子流、未绑定写入一律不拼接。
    chain = []
    for call in view.report["calls"]:
        if call["tool"] == "read_file" and call["ok"] and not call["evidence"]:
            continue
        key = call["trace"], int(call["refs"][0].split(":")[1])
        action = actions.get(key)
        need(action, "insufficient_evidence")
        need(_trusted(call) and action.trace == packet.manifest.turns[-1][1], "untrusted_source")
        need(action.position < packet.manifest.cutoff)
        if chain:
            prior, last = chain[-1]
            need(prior["iteration"] < call["iteration"] and last.position < action.position)
        chain.append((call, action))
    need(chain)
    return chain


def _receipt(view, action, predicate, observed, *, failures=(), after=None):
    """清单及每个快照已经过来源层核验。这里按真实动作分段，不按末条标签裁剪。"""
    p = view.bundle.final
    item = next((c for c in p.goal.criteria if c.key == action.criterion), None)
    need(item and item.kind == "delivery" and item.predicate == predicate and item.target == action.target
         and action.checks and set(action.checks) == set(item.checks), "state_mismatch")
    boundary = action.position if after is None else after
    current = []
    snapshot = -1
    for i, r in enumerate(p.receipts):
        if r.key != item.key:
            continue
        need(r.target == item.target and set(r.checks) == set(item.checks), "state_mismatch")
        need(r.snapshot >= snapshot and r.position != boundary)
        snapshot = r.snapshot
        if r.position < boundary:
            need(failures and failures[0].position < r.position and snapshot < p.manifest.snapshot
                 and all(r.position != a.position for a in failures))
            need(r.target_state == failures[0].state, "state_mismatch")
            need(r.observed == "fail", "counterevidence")
            continue
        need(r.target_state == action.state, "state_mismatch")
        need(r.observed == observed, "counterevidence")
        current.append((f"check:{action.trace}:{i}", r))
    need(current and current[-1][1].snapshot == p.manifest.snapshot, "insufficient_evidence")
    return current[0], current[-1]


def _write(call):
    states = [d for d in call["evidence"] if d["kind"] == "file.write" and d["state"] == "direct_tool"]
    need(call["ok"] is True and len(states) == 1, "insufficient_evidence")
    if call["tool"] == "replace_in_file":
        need(states[0].get("replacements") == 1, "insufficient_evidence")


def _strategies(view, kind, before, after, *, correction=False):
    """筛出规则允许的策略，只有动作与独立验收均通过才随 Finding 输出。"""
    markers = view.material.scoped_commitments[-1].strategies
    if kind is None:
        # 单次或等价重复失败没有成功替换、联合验证或有效调整。
        need(not markers, "counterevidence")
        return ()
    if not markers and view.material.commitments[-1].strategies:
        raise Insufficient("untrusted_source")
    expected = {kind}
    if correction:
        expected.add("explicit_correction")
    need(any(f.kind == kind for f in markers), "counterevidence" if markers else "insufficient_chain")
    need(len(markers) == len(expected) and {f.kind for f in markers} == expected, "counterevidence")
    need(all(f.matches(before, after) for f in markers), "state_mismatch")
    return markers


def _surfaces(view, chain):
    need(len(chain) == 2 and "verify" in view.bundle.roots[-1].identity.constraints)
    (write, a), (command, b) = chain
    need(write["tool"] in ("write_file", "replace_in_file") and command["tool"] == "run_command"
         and command["ok"] is True and a.state == b.state and len(b.checks or ()) >= 2)
    need(any(d["kind"] == "command" and d["state"] == "returned" and d.get("exit_code") == 0
             and d.get("verification") not in ("reported_fail", "skipped_only")
             for d in command["evidence"]))
    _write(write)
    facts = _strategies(view, "independent_surfaces", a, b)
    _receipt(view, a, "artifact_state", "pass", after=b.position)
    _receipt(view, b, "assertion_set", "pass")
    return Finding("S1", "not_applicable", a, b, strategies=facts)


def _location(view, chain, decision):
    groups = view.report["errors"]["groups"]
    need(len(groups) == 1 and decision.group == 0)
    group = groups[0]
    need(group["category"] == "file" and not group["uncertain"])
    need([a["ref"] for a in group["attempts"]] == [c["refs"][0] for c, _ in chain])
    recovery = decision.reason == "recovery"
    failures = chain[:-1] if recovery else chain
    need(failures)
    first = failures[0][1]
    need(first.subtype in ("many", "zero"))
    for n, (call, action) in enumerate(failures):
        need(call["tool"] == "replace_in_file" and call["code"] == "not_unique_match"
             and call["ok"] is False and not call["evidence"] and (not n or action.feedback))
        need((action.criterion, action.target, action.state, action.equivalence, action.subtype,
              action.checks) == (first.criterion, first.target, first.state, first.equivalence,
                                first.subtype, first.checks))
    need(group["repeats"] == len(failures)-1)
    last = failures[-1][1]
    history = tuple(a for _, a in failures)
    if not recovery:
        need(decision.verdict in ("failed", "partial") and not group["recovered"])
        _receipt(view, last, "artifact_state", "fail", failures=history)
        _strategies(view, None, first, last)
        if group["repeats"]:
            return Finding("N1", first.subtype, first, last)
        need(first.subtype == "many")
        return Finding("N2", "many", first, last)
    call, fixed = chain[-1]
    need(first.subtype == "many" and call["tool"] == "replace_in_file" and fixed.feedback
         and fixed.subtype == "changed"
         and first.criterion == fixed.criterion and first.state != fixed.state
         and first.equivalence != fixed.equivalence and first.checks == fixed.checks)
    facts = _strategies(view, "unique_context", last, fixed, correction="correction" in decision.triggers)
    _write(call)
    (proof, row), (final, _) = _receipt(view, fixed, "artifact_state", "pass", failures=history)
    need(group["recovery_position"] == row.position and group["recovery_ref"] == proof)
    return Finding("R1", "many", first, fixed, proof, final, facts)


def derive(view, decision):
    need(decision == select(view) and decision.outcome == "analyze")
    chain = _chain(view)
    if decision.reason == "valuable_success":
        return _surfaces(view, chain)
    return _location(view, chain, decision)
