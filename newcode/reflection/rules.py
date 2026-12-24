"""确定性选择。仅分析最终封存片段，不拼接不同修订的动作。"""
from __future__ import annotations

from .contracts import Decision
from .source import Verified


def select(view: Verified) -> Decision:
    report, packet = view.report, view.bundle.final
    verdict = report["task"]["verdict"]
    groups = report["errors"]["groups"]
    markers = view.material.commitments[-1].strategies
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
        if any(f.kind == "explicit_correction" and f.key == g["criterion"] and f.target == g["target"]
               for f in markers):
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


def need(condition):
    if not condition:
        raise Insufficient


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
        need(action and call["origin"] == "model" and not call["invalid"] and
             call["executed"] is True and call["state"] == "returned" and
             call["permission"].get("decision") == "allow" and not call["rewritten"])
        need(action.trace == packet.manifest.turns[-1][1] and action.position < packet.manifest.cutoff)
        if chain:
            prior, last = chain[-1]
            need(prior["iteration"] < call["iteration"] and last.position < action.position)
        chain.append((call, action))
    need(chain)
    return chain


def _receipt(view, action, predicate, observed):
    p = view.bundle.final
    item = next((c for c in p.goal.criteria if c.key == action.criterion), None)
    need(item and item.kind == "delivery" and item.predicate == predicate and item.target == action.target
         and action.checks and set(action.checks) == set(item.checks))
    rows = [r for r in p.receipts if r.key == item.key]
    need(rows and all(r.target_state == action.state and r.position > action.position
                      and r.observed == observed for r in rows))
    return min(r.position for r in rows)


def _write(call):
    states = [d for d in call["evidence"] if d["kind"] == "file.write" and d["state"] == "direct_tool"]
    need(call["ok"] is True and len(states) == 1)
    if call["tool"] == "replace_in_file":
        need(states[0].get("replacements") == 1)


def _strategy(view, kind, before, after):
    markers = view.material.commitments[-1].strategies
    matches = [f for f in markers if f.kind != "explicit_correction"]
    need(len(matches) == 1)
    marker = matches[0]
    need(marker.kind == kind and marker.trace == before.trace == after.trace and
         marker.before_seq == before.seq and marker.after_seq == after.seq and
         marker.key == after.criterion and marker.target == before.target == after.target and
         (marker.before_state, marker.after_state) == (before.state, after.state) and
         set(marker.checks) == set(after.checks or ()))


def _surfaces(view, chain):
    need(len(chain) == 2 and "verify" in view.bundle.roots[-1].identity.constraints)
    (write, a), (command, b) = chain
    need(write["tool"] in ("write_file", "replace_in_file") and command["tool"] == "run_command"
         and command["ok"] is True and a.state == b.state and len(b.checks or ()) >= 2)
    need(any(d["kind"] == "command" and d["state"] == "returned" and d.get("exit_code") == 0
             and d.get("verification") not in ("reported_fail", "skipped_only")
             for d in command["evidence"]))
    _write(write)
    _strategy(view, "independent_surfaces", a, b)
    _receipt(view, a, "artifact_state", "pass")
    _receipt(view, b, "assertion_set", "pass")
    return "S1", "not_applicable", b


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
    if not recovery:
        need(decision.verdict in ("failed", "partial") and not group["recovered"])
        _receipt(view, last, "artifact_state", "fail")
        if group["repeats"]:
            return "N1", first.subtype, last
        need(first.subtype == "many")
        return "N2", "many", last
    call, fixed = chain[-1]
    need(first.subtype == "many" and call["tool"] == "replace_in_file" and fixed.feedback
         and first.criterion == fixed.criterion and first.state != fixed.state
         and first.equivalence != fixed.equivalence and first.checks == fixed.checks)
    _strategy(view, "unique_context", last, fixed)
    _write(call)
    earliest = _receipt(view, fixed, "artifact_state", "pass")
    need(group["recovery_position"] == earliest and any(
        group["recovery_ref"] == f"check:{fixed.trace}:{i}" and r.position == earliest
        and r.key == fixed.criterion for i, r in enumerate(view.bundle.final.receipts)))
    return "R1", "many", fixed


def derive(view, decision):
    need(decision == select(view) and decision.outcome == "analyze")
    chain = _chain(view)
    if decision.reason == "valuable_success":
        return _surfaces(view, chain)
    return _location(view, chain, decision)
