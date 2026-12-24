"""按调用归并错误，只有宿主能证明目标、状态和反馈的同一性。"""
from collections import Counter, defaultdict

from .evidence import accepted_checks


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


def _recheck(packet, action, until):
    """先核对该快照的全部证据，再确认复验位于纠正后、下次实质尝试前。"""
    item = next(c for c in packet.goal.criteria if c.key == action.criterion)
    # 由已签发清单选择最早复验，不得在缺件后跳到较晚的成功回执。
    rows = [r for r in packet.manifest.issued
            if r.key == item.key and action.position < r.position < until]
    if not rows:
        return None
    first = min(r.position for r in rows)
    snapshots = {r.snapshot for r in rows if r.position == first}
    if len(snapshots) != 1:
        return None
    passed, gaps = accepted_checks(packet, item, snapshot=snapshots.pop())
    if not gaps:
        return next(((i, first) for i, r in passed if r.position == first and r.observed == "pass"), None)


def _track(records):
    """成因决定活动组，状态和等价操作决定一次尝试是否无效重复。"""
    groups, active, previous = [], {}, {}
    ordered = sorted(records, key=lambda row: row[0])
    positions = Counter(row[0] for row in ordered)
    last_cause, fingerprints = {}, defaultdict(set)
    for offset, (position, a, packet, call, category) in enumerate(ordered):
        tool = call["tool"]
        fp = (call["revision"], a.target, tool, category, call["code"], a.subtype, a.state, a.equivalence)
        if not category:
            # 读取、命中缓存、同一动作空转均不构成纠正。命令复跑另需状态变化。
            if (tool not in ("write_file", "replace_in_file", "run_command")
                    or call.get("executed") is not True or call["ok"] is not True):
                continue
            cause = last_cause.get(tool)
            if cause not in active:
                continue
        else:
            cause = fp[:6]
            if a.subtype == "backoff" and tool in last_cause and last_cause[tool][:5] == fp[:5]:
                cause = last_cause[tool]
            last_cause[tool] = cause
            if cause not in active:
                group = dict(category=category, criterion=a.criterion, target=a.target,
                             first=position, recovered=False, repeats=0, attempts=[],
                             uncertain=False, recoverable=category in ("proposal", "argument", "file", "command"))
                groups.append(group)
                active[cause] = group
        group = active[cause]
        ambiguous = (positions[position] > 1 or (call["code"] == "not_unique_match"
                     and a.subtype not in ("zero", "many", "backoff")))
        group["uncertain"] |= ambiguous
        if cause not in previous:
            kind = "first"
        else:
            prior, prior_call = previous[cause]
            parallel = (call["trace"] == prior_call["trace"] and "iteration" in call
                        and call["iteration"] == prior_call["iteration"])
            if (not a.feedback or parallel or ambiguous or positions[group["attempts"][-1]["position"]] > 1
                    or call.get("iteration", 0) < prior_call.get("iteration", 0)
                    and call["trace"] == prior_call["trace"]):
                kind = "repeat_unknown"
            elif a.subtype == "backoff":
                kind = "backoff"
            elif category and fp in fingerprints[cause]:
                kind = "ineffective_repeat"
                group["repeats"] += 1
            elif not category and a.state == prior[-2] and a.subtype != "changed":
                kind = "repeat_unknown"
            else:
                kind = "adjusted"
        group["uncertain"] |= kind == "repeat_unknown"
        group["attempts"].append(dict(kind=kind, position=position, ref=call["refs"][0],
                                      fingerprint=fp))
        if category:
            if cause in previous and previous[cause][0][-2] != a.state:
                fingerprints[cause].clear()
            fingerprints[cause].add(fp)
            previous[cause] = fp, call
        elif kind == "adjusted" and group["recoverable"]:
            m = packet.manifest
            until = next((pos for pos, _, _, other, error in ordered[offset+1:]
                          if error or other["tool"] in ("write_file", "replace_in_file", "run_command")),
                         m.cutoff+1)
            proof = _recheck(packet, a, until)
            if proof and m.sealed and packet.goal.complete:
                index, at = proof
                group.update(recovered=True, recovery_ref=f"check:{m.turns[-1][1]}:{index}",
                             recovery_position=at)
                del active[cause], previous[cause], fingerprints[cause]
    return groups


def analyze(bundle, calls):
    actions = {}
    for packet in bundle.observations:
        m = packet.manifest
        for a in packet.actions:
            if (a.position <= m.cutoff and any(a.trace == t[1] and t[0] == m.turns[-1][0]
                                                and t[2] == packet.goal.revision for t in m.turns)
                    and any(c.key == a.criterion and c.target == a.target for c in packet.goal.criteria)):
                key = a.trace, a.seq
                if key in actions and actions[key] != (packet, a):
                    actions[key] = None
                else:
                    actions[key] = (packet, a)
    groups, bound, signals = [], defaultdict(list), []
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
    for records in bound.values():
        groups.extend(_track(records))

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
    return dict(version=2, signals=signals, groups=groups,
                repeat_unknown=any(g["uncertain"] for g in groups) or
                any(s["category"] not in ("access", "control", "provider", "environment", "verification")
                    and not actions.get((s["refs"][0].split(":")[0], int(s["refs"][0].split(":")[1])))
                    for s in signals))
