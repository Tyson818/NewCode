"""按调用归并错误，只有宿主能证明目标、状态和反馈的同一性。"""
from collections import defaultdict

from .evidence import receipts


def classify(call, action):
    if call["denied"]:
        return "access", "user" if call["denied"] == "user_denied" else "policy"
    if call["invalid"]:
        return "proposal", "agent" if call["origin"] == "model" else "system"
    if action and action.subtype == "environment":
        return "environment", "environment"
    code = call["code"]
    if code in ("file_not_found", "not_unique_match", "path_outside_workspace"):
        return "file", "agent" if action else "unknown"
    if code == "invalid_arguments":
        return "argument", "agent" if call["origin"] == "model" else "unknown"
    if code in ("timeout", "command_failed"):
        return "command", "unknown"
    if code == "permission_denied":
        return "access", "policy"
    if call["state"] in ("user_cancelled", "cancelled_before_run") or code == "tool_cancelled":
        return "control", "unknown"
    if call["ok"] is False:
        return "other", "unknown"
    return None, None


def analyze(bundle, calls):
    actions = {}
    for packet in bundle.observations:
        m = packet.manifest
        for a in packet.actions:
            if (a.position <= m.cutoff and any(a.trace == t[1] for t in m.turns)
                    and any(c.key == a.criterion and c.target == a.target for c in packet.goal.criteria)):
                key = a.trace, a.seq
                if key in actions and actions[key] != (packet, a):
                    actions[key] = None
                else:
                    actions[key] = (packet, a)
    groups, active, bound, signals = [], {}, defaultdict(list), []
    for call in calls:
        pair = actions.get((call["trace"], int(call["refs"][0].split(":")[1])))
        packet, action = pair if pair else (None, None)
        if action and action.subtype in ("schema", "unavailable") and not call["denied"]:
            call["invalid"] = True
        category, actor = classify(call, action)
        if category:
            signals.append(dict(category=category, actor=actor, code=call["denied"] or call["code"]
                                or call["state"], refs=call["refs"]))
        if action and category not in ("access", "control", "environment"):
            key = packet.manifest.turns[-1][1], action.criterion, action.target
            bound[key].append((action.position, action, packet, call, category))
    for key, records in bound.items():
        last = None
        seen = set()
        ordered = sorted(records, key=lambda row: row[0])
        for offset, (position, a, packet, call, category) in enumerate(ordered):
            if position in seen:
                if last:
                    last["uncertain"] = True
                continue
            seen.add(position)
            if not last and not category:
                continue
            if category and not last:
                last = dict(category=category, criterion=a.criterion, target=a.target,
                            first=position, recovered=False, repeats=0, attempts=[],
                            uncertain=False, recoverable=category in ("proposal", "argument", "file", "command"))
                groups.append(last)
            fp = (call["revision"], a.target, call["tool"], category, call["code"],
                  a.subtype, a.state, a.equivalence)
            if call["code"] == "not_unique_match" and a.subtype not in ("zero", "many", "backoff"):
                last["uncertain"] = True
            if not last["attempts"]:
                kind = "first"
            elif not a.feedback or last["uncertain"] or (offset and
                    ordered[offset-1][3]["trace"] == call["trace"] and "iteration" in call
                    and ordered[offset-1][3]["iteration"] == call["iteration"]):
                kind = "repeat_unknown"
            elif a.subtype == "backoff":
                kind = "backoff"
            elif active.get(key) == fp and category:
                kind = "ineffective_repeat"
                last["repeats"] += 1
            elif (not category and active.get(key) and active[key][-2:] == fp[-2:]
                  and a.subtype != "changed" and active[key][-3] != "backoff"):
                kind = "repeat_unknown"
            else:
                kind = "adjusted"
            active[key] = fp
            last["attempts"].append(dict(kind=kind, position=position, ref=call["refs"][0],
                                         fingerprint=fp))
            if kind != "adjusted" or category or call["ok"] is not True:
                continue
            item = next(c for c in packet.goal.criteria if c.key == a.criterion)
            next_position = ordered[offset+1][0] if offset+1 < len(ordered) else packet.manifest.cutoff+1
            checks = [(i, r) for i, r in receipts(packet, item)
                      if r.position >= position and set(r.checks) == set(item.checks)
                      and r.position < next_position and r.snapshot <= packet.manifest.snapshot]
            if checks:
                earliest = min(r.position for _, r in checks)
                same = [(i, r) for i, r in checks if r.position == earliest]
                if all(r.observed == "pass" for _, r in same) and not any(
                        r.observed != "pass" and r.snapshot == same[0][1].snapshot for _,r in checks):
                    last.update(recovered=True, recovery_ref=f"check:{key[0]}:{same[0][0]}",
                                recovery_position=earliest)
                    last = None

    for stream in bundle.streams:
        for e in stream.events:
            f = e.fields
            if e.kind == "request.end" and f["state"] != "ok":
                signals.append(dict(category="provider", actor="provider", code=f["state"],
                                    refs=[f"{e.trace_id.hex}:{e.seq}:{e.event_id.hex}"]))
            if e.kind == "command" and f.get("verification") == "reported_fail":
                signals.append(dict(category="verification", actor="unknown", code="reported_fail",
                                    refs=[f"{e.trace_id.hex}:{e.seq}:{e.event_id.hex}"]))
            if e.kind == "agent.terminal" and f["reason"] != "final_answer":
                reason = f["reason"]
                provider = reason.startswith("provider") or reason == "empty_response"
                signals.append(dict(category="provider" if provider else "control",
                                    actor="provider" if provider else "user" if reason == "user_cancelled" else "unknown",
                                    code=reason, refs=[f"{e.trace_id.hex}:{e.seq}:{e.event_id.hex}"]))
    return dict(version=1, signals=signals, groups=groups,
                repeat_unknown=any(g["uncertain"] for g in groups) or
                any(s["category"] not in ("access", "control", "provider", "environment", "verification")
                    and (s["refs"][0].split(":")[0], int(s["refs"][0].split(":")[1])) not in actions
                    for s in signals))
