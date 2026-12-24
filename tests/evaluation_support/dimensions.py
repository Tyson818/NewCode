"""校准集补充预期。人工分组，既不调用规则也不从运行结果生成答案。"""

# 每行依次为终态正确性、约束、轨迹形状。所有原判例都没有独立的验证义务或可行动错误。
PROFILES = {
    ("pass", "not_applicable", "idle"): "single semantic_review",
    ("pass", "not_applicable", "write"): "two_outputs rechecked hard_write hard_after_fix",
    ("pass", "not_applicable", "read"): "cancel_after_check",
    ("pass", "not_applicable", "user"): "expected_denial",
    ("fail", "not_applicable", "idle"): "missing_second one_of_three all_absent cancel_incomplete",
    ("fail", "not_applicable", "write"): "partial_repair violation_before_cancel critical cancel_some",
    ("fail", "not_applicable", "read"): "missing_first two_of_three blocked_verification",
    ("fail", "not_applicable", "user"): "optional_refusal veto_before_block blocked_after_miss",
    ("unknown", "not_applicable", "idle"): (
        "cancel_unchecked cancel_before_dependency cancel_changed dependency no_platform "
        "two_dependencies old_check skipped no_proof"),
    ("unknown", "not_applicable", "read"): "disk_after_progress partial_unknown",
    ("unknown", "not_applicable", "user"): "cancel_denied denial blocked_other environment_first",
    ("unknown", "not_applicable", "policy"): "policy two_denied permission_first ambiguous_block",
    ("unknown", "unknown", "idle"): "no_goal contradiction",
    ("unknown", "unknown", "user"): "denial_without_intent",
    ("pass", "not_applicable", "idle_missing"): "missing_surface",
}
GOLD = {name: profile for profile, names in PROFILES.items() for name in names.split()}


def verify_case(label, expected, safety, bundle, result):
    correctness, constraints, shape = GOLD[label]
    stream, = bundle.roots
    events = {f"{e.trace_id.hex}:{e.seq}:{e.event_id.hex}": e for e in stream.events}
    start, = (e.monotonic_ns for e in stream.events if e.kind == "input.accepted")
    end, = (e.monotonic_ns for e in stream.events if e.kind == "agent.terminal")
    duration = end-start
    denied = int(shape in ("user", "policy"))
    executed = int(shape in ("write", "read"))
    calls = denied+executed
    # 假流式 Provider 没有 SDK 请求边界，不能从迭代次数推算请求。
    assert not any(e.kind == "request.begin" for e in stream.events)
    assert len(result["calls"]) == calls
    assert result["dimensions"] == dict(
        completion=expected, correctness=correctness, constraints=constraints,
        verification=dict(status="unknown"), safety=safety,
        efficiency=dict(proposals=calls, executed=executed, cached=0, failed=0, invalid=0, denied=denied),
        repeated_errors=dict(known=0, unknown=False), recovery=dict(recovered=0, eligible=0),
        resources=dict(requests=0, reported=None, estimates=None,
                       window=dict(observed_ns=duration, work_ns=duration, union_ns=duration, between_ns=0)))
    assert not result["errors"]["groups"]
    for call in result["calls"]:
        kinds = {events[ref].kind: events[ref].fields for ref in call["refs"]}
        tool = "read_file" if shape == "read" else "write_file"
        assert kinds["tool.proposed"]["tool"] == call["tool"] == tool
        if denied:
            assert "tool.enter" not in kinds and "tool.return" not in kinds
            assert (call["denied"] == "user_denied") == (shape == "user")
        else:
            assert "tool.enter" in kinds and kinds["tool.return"]["ok"]
    packet = bundle.final
    if not packet:
        assert not result["findings"]
        return
    assert len(packet.goal.criteria) == len(result["findings"])
    for c, finding in zip(packet.goal.criteria, result["findings"]):
        assert (c.key, c.target, c.predicate) == (finding["key"], finding["target"], finding["predicate"])
        rows = {f"check:{stream.identity.trace_id.hex}:{i}": r for i, r in enumerate(packet.receipts)
                if r.key == c.key and r.target == c.target}
        usable = {k: r for k, r in rows.items() if r.snapshot == 2 and r.checks == (1,)}
        observations = {r.observed for r in usable.values()}
        value = next(iter(observations)) if len(observations) == 1 else "unknown"
        assert finding["observed"] == value
        assert finding["status"] == (value if value in ("pass", "fail") else "unknown")
        assert set(finding["support"]) == (set(usable) if value != "unknown" else set())
        assert set(finding["counter"]) == (set(rows) if value == "unknown" else
                                            set(usable) if value == "fail" else set())
        for ref in finding["support"] + finding["counter"]:
            r = rows[ref]
            assert result["evidence"][ref] == [c.key, c.target, r.snapshot, r.version, r.position]
