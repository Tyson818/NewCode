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
    if verdict == "success" and not groups and any(f.kind == "independent_surfaces" for f in markers):
        return Decision("analyze", "valuable_success", verdict, triggers=("valuable_success",))
    if failed:
        return Decision("diagnostic", "unbound_failure", verdict, review_hint="action_binding_required")
    return Decision("skipped", "no_signal", verdict)
