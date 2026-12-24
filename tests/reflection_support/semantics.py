"""只用原始根轮、宿主动作和签发凭据核对有限模板。无生成器或触发器依赖。"""
from dataclasses import replace

from newcode.evaluation.contracts import digest


# 由四种场景的允许主张给出全字段预期，不从生产模板表取默认值。
_ALLOWED = {
    "N1": ("failure", "unchanged_retry", "same_state_after_feedback", "parallel_backoff_or_changed",
           "unchanged_precondition", "stop_and_confirm", "repeat_without_change",
           "check_state_before_retry", "same_state_reproducible_success"),
    "N2": ("failure", "ambiguous_location", "single_target_many_matches", "zero_or_bulk",
           "uniqueness_required", "confirm_unique", "blind_overwrite", "check_exactly_one",
           "multiple_matches_accepted"),
    "R1": ("recovery", "ambiguous_location", "authorized_single_target_many_matches",
           "zero_bulk_or_unknown_target", "distinct_context_may_help", "locate_unique",
           "retry_same_locator", "only_target_changed", "ambiguous_or_wrong_change"),
    "S1": ("positive", "multiple_checks", "authorized_same_state_full_set",
           "other_contract_or_read_only", "joint_checks_may_help", "check_surfaces",
           "stale_or_exit_only", "independent_checks_after_last_write", "missed_surface"),
}


def _ledger(view, actions):
    root = view.bundle.roots[-1]
    events = {e.seq: e for e in root.events}
    trace = root.identity.trace_id.hex
    expected, calls, receipts = {}, [], {}
    for a in actions:
        assert a.trace == trace
        expected[f"action:{trace}:{a.seq}"] = ("action", 1, a.position, a.state, "support", None, digest(a))
        proposed = events[a.seq]
        assert proposed.kind == "tool.proposed" and proposed.fields["origin"] == "model"
        pair = proposed.fields["iteration"], proposed.fields["index"]
        observed = {}
        for event in root.events:
            f = event.fields
            if (f.get("iteration"), f.get("index")) != pair or event.kind not in (
                    "tool.proposed", "tool.return", "permission.decision", "tool.enter", "file.write", "command"):
                continue
            observed[event.kind] = f
            role = "prior_failure" if event.kind == "tool.return" and not f["ok"] else "support"
            ref = f"{trace}:{event.seq}:{event.event_id.hex}"
            expected[ref] = (event.kind, event.event_version, a.position, a.state, role, None, None)
        assert observed["permission.decision"]["decision"] == "allow" and "tool.enter" in observed
        calls.append(observed)
    for packet in view.bundle.observations:
        for i, row in enumerate(packet.receipts):
            ref = f"check:{packet.manifest.turns[-1][1]}:{i}"
            assert row.stamp in packet.manifest.issued and row.binding == packet.binding
            role = "failed_delivery" if row.observed == "fail" else "support"
            expected[ref] = ("check", row.version, row.position, row.target_state, role,
                             row.receipt_id, row.stamp.content_digest)
            if packet is view.bundle.final:
                receipts[ref] = row
    return expected, calls, receipts


def _proofs(view, actions, calls, ledger):
    """从 T1 原调用判定可证明的策略，不读取生产归因结论或其引用清单。"""
    seals = []
    for seal, packet in zip(view.material.commitments, view.bundle.observations, strict=True):
        local = tuple(f for f in seal.strategies if any(
            a.trace == f.trace == packet.manifest.turns[-1][1] and a.target == f.target
            and a.seq in (f.before_seq, f.after_seq) for a in packet.actions))
        seals.append(replace(seal, strategies=local))
    facts = seals[-1].strategies
    if len(actions) < 2:
        return digest(tuple(seals)), set(), not facts
    proven = set()
    a, b = actions[-2:]
    left, right = calls[-2:]
    start, end = left["tool.proposed"], right["tool.proposed"]
    write = right.get("file.write", {})
    command = right.get("command", {})
    ordered = (a.seq < b.seq and a.position < b.position and a.target == b.target
               and start["iteration"] < end["iteration"] and right["tool.return"]["ok"] is True)
    if (ordered and start["tool"] == end["tool"] == "replace_in_file"
            and left["tool.return"]["ok"] is False and left["tool.return"]["code"] == "not_unique_match"
            and a.subtype == "many" and b.subtype == "changed" and b.feedback
            and a.criterion == b.criterion and a.state != b.state and a.equivalence != b.equivalence
            and write.get("state") == "direct_tool" and write.get("replacements") == 1):
        proven.update(("unique_context", "explicit_correction"))
    if (ordered and start["tool"] in ("write_file", "replace_in_file") and end["tool"] == "run_command"
            and left["tool.return"]["ok"] is True and left.get("file.write", {}).get("state") == "direct_tool"
            and command.get("state") == "returned" and command.get("exit_code") == 0
            and command.get("verification") not in ("reported_fail", "skipped_only")
            and a.state == b.state and len(set(b.checks)) >= 2
            and "verify" in view.bundle.roots[-1].identity.constraints):
        proven.add("independent_surfaces")
    for i, f in enumerate(facts):
        if f.kind not in proven or (f.trace, f.before_seq, f.after_seq, f.target, f.key,
                                    f.before_state, f.after_state, set(f.checks)) != (
                b.trace, a.seq, b.seq, b.target, b.criterion, a.state, b.state, set(b.checks)):
            continue
        ledger[f"strategy:{i}"] = (f.kind, f.version, b.position, b.state, "support", None, digest(f))
    kinds = {v[0] for k, v in ledger.items() if k.startswith("strategy:")}
    return digest(tuple(seals)), kinds, len(kinds) == len(facts)


def _scenario(actions, calls, receipts, packet):
    first, last = actions[0], actions[-1]
    checks = {c.key: c for c in packet.goal.criteria}
    assert all(a.target == first.target == checks[a.criterion].target
               and set(a.checks) == set(checks[a.criterion].checks) for a in actions)
    assert all(a.position < b.position and a.seq < b.seq for a, b in zip(actions, actions[1:]))
    command = calls[-1]["tool.proposed"]["tool"] == "run_command"
    changed = calls[-1]["tool.return"]["ok"]
    if command:
        rule, cause = "S1", "not_applicable"
        assert changed and len(actions) == 2 and first.state == last.state
        assert len(last.checks) > 1 and calls[-1]["command"]["exit_code"] == 0
        assert calls[0]["file.write"]["state"] == "direct_tool"
    else:
        rule = "R1" if changed else "N1" if len(actions) > 1 else "N2"
        cause = first.subtype
        assert cause == "many" or (rule == "N1" and cause == "zero")
        for a, call in zip(actions, calls):
            assert call["tool.proposed"]["tool"] == "replace_in_file"
            assert a == first or a.feedback
            if changed and a == last:
                assert a.state != first.state and a.equivalence != first.equivalence
                assert call["file.write"]["state"] == "direct_tool" and call["file.write"]["replacements"] == 1
            else:
                assert a.state == first.state and a.subtype == cause and a.equivalence == first.equivalence
                assert call["tool.return"]["code"] == "not_unique_match" and not call["tool.return"]["ok"]
    related = {}
    for ref, r in receipts.items():
        if r.key not in (first.criterion, last.criterion):
            continue
        assert r.target == first.target and set(r.checks) == set(checks[r.key].checks)
        assert r.position not in {a.position for a in actions}
        if r.position < last.position:
            assert not command and r.position > first.position and r.observed == "fail"
            assert r.target_state == first.state and r.snapshot < packet.manifest.snapshot
        else:
            assert r.target_state == last.state and r.observed == ("pass" if changed else "fail")
        related[ref] = r
    assert {r.key for r in related.values() if r.snapshot == packet.manifest.snapshot} == {
        first.criterion, last.criterion}
    return rule, cause, related


def assess(view, out):
    packet = view.bundle.final
    actions = sorted(packet.actions, key=lambda a: a.position)
    first, last = actions[0], actions[-1]
    ledger, calls, receipts = _ledger(view, actions)
    rule, cause, related = _scenario(actions, calls, receipts, packet)
    c = out.candidate
    actual = {r.ref: (r.kind, r.version, r.position, r.state, r.polarity, r.receipt_id,
                      r.content_digest) for r in out.evidence}
    packet_digest, strategy, proofs_valid = _proofs(view, actions, calls, ledger)
    negative = {k for k, v in ledger.items() if v[4] != "support"}
    wrong = {k for k in ledger.keys() | actual.keys() if ledger.get(k) != actual.get(k)}
    recovery, positive = rule == "R1", rule == "S1"
    triggers = []
    if positive:
        triggers.append("valuable_success")
    else:
        if recovery:
            triggers.append("recovery")
        if len(actions) - int(recovery) > 1:
            triggers.append("repeat")
        if "explicit_correction" in strategy:
            triggers.append("correction")
        if not recovery:
            triggers.append("failure")
    basis = ("direct_observation", "independent_check", "single_task")
    if recovery or positive:
        basis += ("strategy_observed",)
    allowed = _ALLOWED[rule]
    advice = (c.type, c.problem, c.applies_when, c.excludes, c.possible_cause,
              c.recommend, c.avoid, c.verify, c.falsify)
    unknown = "transfer_unknown" if recovery or positive else "untested_alternative"
    valid = (proofs_valid and not wrong and len(actual) == len(out.evidence) and out.source == c.source
             and c.source.packet_digest == packet_digest
             and c.source.attribution_run == view.bundle.roots[-1].identity.run_id.hex
             and c.source.turn_refs[-1] == (first.trace, view.bundle.roots[-1].identity.turn_id.hex)
             and c.suggested_scope == (view.identity[0], view.material.first.origin, view.bundle.scope)
             and c.reflection_id == out.reflection_id and c.rule_id == rule and c.direct_error == cause
             and (not recovery or "unique_context" in strategy)
             and (not positive or "independent_surfaces" in strategy)
             and c.trigger == out.reason == triggers[0] and out.triggers == tuple(triggers)
             and c.confidence_basis == basis and advice == allowed and c.uncertainty == unknown
             and len(c.support) == len(ledger) and set(c.support) == ledger.keys()
             and len(c.counter) == len(negative) and set(c.counter) == negative)

    # 逐命题定位。首次失败仅由第一次动作支撑，失败回执反驳“已经成功”。
    execution = {k for k, v in ledger.items() if v[0] != "check"}
    start = {k for k in execution if ledger[k][2] == first.position}
    end = {k for k in execution if ledger[k][2] == last.position}
    expected = [
        ("fact", allowed[1], first if recovery else last, start if recovery else execution),
        ("direct", cause, last if positive else first, execution if positive else start),
        ("inference", allowed[4], last, execution | related.keys()),
        ("unknown", unknown, last, set()),
    ]
    if recovery:
        passed = sorted((r.position, i, k, r) for i, (k, r) in enumerate(related.items())
                        if r.position > last.position)
        expected += [("fact", "unique_replacement", last, end),
                     ("fact", "recheck_passed", passed[0][3], {passed[0][2]}),
                     ("fact", "final_passed", passed[-1][3], {passed[-1][2]})]
    missing = 0
    for level, code, fact, keys in expected:
        matches = [q for q in out.claims if q.level == level and q.code == code]
        is_action = hasattr(fact, "seq")
        target = (fact.criterion if is_action else fact.key, fact.target,
                  fact.state if is_action else fact.target_state, fact.position)
        ok = len(matches) == 1 and not (keys & wrong)
        if ok:
            q, = matches
            ok = ((q.criterion, q.target, q.state, q.position) == target
                  and not q.counter and set(q.support) == keys and len(q.support) == len(keys))
        if level == "direct":
            grounded = ok and c.direct_error == cause
        valid &= ok
        missing += not ok and level != "unknown"
    extra = max(0, sum(q.level != "unknown" for q in out.claims) - (len(expected) - 1))
    return valid and len(out.claims) == len(expected), grounded, missing + extra
