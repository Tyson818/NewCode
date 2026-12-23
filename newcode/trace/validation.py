"""仅核验封口时已收到的事实，不回访业务对象或推断任务成败。"""
from .types import TraceEvent


_FINISHES = {
    "final_answer": ("stop", "absent"), "empty_response": ("stop", "absent"),
    "provider_output_truncated": ("length",), "provider_content_filtered": ("content_filter",),
    "provider_finish_reason_unsupported": ("other", "tool_calls"),
}
_EARLY = {"provider_error", "provider_output_truncated", "provider_content_filtered",
          "provider_finish_reason_unsupported", "user_cancelled", "internal_error", "interrupted"}


def valid_execution(events: list[TraceEvent], auxiliary=False) -> bool:
    requests, finished, core = set(), set(), []
    running, attempts = set(), {}
    relation_seen = False
    for event in events:
        kind, f = event.kind, event.fields
        if kind == "request.begin":
            if f["request"] in requests:
                return False
            requests.add(f["request"])
        elif kind == "request.end":
            if f["request"] not in requests or f["request"] in finished:
                return False
            finished.add(f["request"])
        elif kind in {"file.write","command"}:
            key = f["iteration"], f["index"]
            if key not in running:
                return False
            identity = (kind, *key)
            detail = f.get("operation", f.get("family"))
            if f["state"] == "attempt":
                if identity in attempts:
                    return False
                attempts[identity] = detail
            elif f["state"] == "not_started":
                if identity in attempts:
                    return False
            elif attempts.pop(identity, None) != detail:
                return False
            if kind == "command" and (f["state"] == "returned") != ("exit_code" in f):
                return False
        elif kind == "relation":
            if relation_seen:
                return False
            relation_seen = True
        elif kind not in {"dispatch","boundary","snapshot"}:
            if kind == "tool.enter":
                running.add((f["iteration"], f["index"]))
            elif kind == "tool.return":
                key = f["iteration"], f["index"]
                if ("command", *key) in attempts or ("file.write", *key) in attempts:
                    return False
                running.discard(key)
            core.append(event)
    if requests != finished or attempts:
        return False
    if auxiliary:
        if not core or events[-1].kind != "flow.end":
            return False
        steps = core[:-1]
        if not steps:
            return True
        if steps[0].kind == "context.begin":
            return len(steps) >= 2 and _valid_context(steps, "internal_error", manual=True)
        return ([e.kind for e in steps] == ["tool.enter", "tool.return", "call.closed"]
                and all(e.fields["iteration"] == e.fields["index"] == 0 for e in steps)
                and steps[-1].fields["state"] == "returned")
    return _valid_core(core)


def _valid_core(events):
    """先确定唯一终态，再逐轮核对，避免只看单个调用而遗漏跨事件矛盾。"""
    if events and events[-1].kind == "checkpoint":
        events = events[:-1]
    if len(events) < 2 or events[-2].kind != "agent.terminal" or events[-1].kind != "consumer.end":
        return False
    terminal = events[-2].fields
    reason = terminal["reason"]
    if terminal["finish"] not in _FINISHES.get(reason, ("absent",)):
        return False
    if reason == "interrupted" and events[-1].fields["state"] == "exhausted":
        return False
    if len(events) == 2:
        return reason in ("user_cancelled", "internal_error", "interrupted", "max_iterations")

    start = 0
    iteration = 0
    context_version = 0
    for pos, event in enumerate(events[:-2]):
        if event.kind == "iteration.begin":
            if iteration and not _valid_iteration(events[start:pos], iteration, None):
                return False
            iteration += 1
            if event.fields["iteration"] != iteration:
                return False
            start = pos + 1
        elif not iteration:
            return False
        elif event.kind == "context.end":
            context_version = event.fields["version"]
        elif event.kind == "context.begin" and event.fields["version"] < context_version:
            # 同一轮次内，后续迭代不能退回已替换的历史版本。
            return False
    last = events[start:-2]
    if terminal["finish"] == "tool_calls" and any(e.kind == "tool.proposed" for e in last):
        return False
    return _valid_iteration(last, iteration, reason)


def _valid_context(events, reason, *, manual=False):
    """轮首自动准备与独立手动压缩均按实际替换校验版本。"""
    first, *steps, last = events
    if first.fields["manual"] != manual or last.kind != "context.end":
        return False
    version = first.fields["version"]
    state = last.fields["state"]
    if steps:
        artifact = steps.pop(0)
        if artifact.kind != "artifact.externalized":
            return False
        version += int(artifact.fields["count"] > 0)
        if artifact.fields["version"] != version:
            return False
    elif state != "exception":
        return False
    if state == "exception":
        if reason not in ("internal_error", "provider_error"):
            return False
    elif state in ("replaced", "failed"):
        if len(steps) != 1 or steps[0].kind != "history.compacted":
            return False
        compacted = steps.pop().fields
        version += int(compacted["replaced"])
        if compacted["version"] != version or compacted["replaced"] != (state == "replaced"):
            return False
    return not steps and last.fields["version"] == version


def _valid_iteration(events, iteration, reason):
    if events and events[0].kind == "context.begin":
        end = next((i for i, e in enumerate(events) if e.kind == "context.end"), None)
        if end is None or not _valid_context(events[:end + 1], reason):
            return False
        if events[end].fields["state"] == "exception" and end + 1 != len(events):
            return False
        events = events[end + 1:]
        if events and (events[0].kind != "tool.proposed" or events[0].fields["origin"] == "host"):
            return False
    if not events:
        return reason is not None and reason not in (
            "disallowed_tool_call", "unknown_tool_limit", "tool_error_limit", "max_iterations")

    calls = {}
    closed = []
    errors = set()
    proposing = True
    direct = False
    for event in events:
        kind, fields = event.kind, event.fields
        if "index" not in fields or fields["iteration"] != iteration:
            return False
        index = fields["index"]
        if kind == "tool.proposed":
            if not proposing or index != len(calls) or direct:
                return False
            direct = fields["origin"] == "host"
            if direct and index:
                return False
            calls[index] = "proposed"
            continue
        proposing = False
        state = _advance(calls.get(index), kind, fields)
        if state is None:
            return False
        calls[index] = state
        if kind == "tool.rewritten":
            if direct or len(calls) != 1 or events[0].fields["tool"] != "deepseek_web_search":
                return False
            direct = True
        elif kind == "tool.return" and not fields["ok"]:
            errors.add(fields["code"])
        elif state == "closed":
            closed.append(fields["state"])

    if len(closed) != len(calls):
        return False
    # 模型提前停止时，整批未派发提议必须由同一终态收口，不能再进入下一轮。
    outcomes = set(closed)
    if outcomes & _EARLY or reason in _EARLY - {"user_cancelled", "internal_error", "interrupted"}:
        return outcomes == {reason}
    if "mixed_search" in outcomes:
        return (outcomes == {"mixed_search"} and reason == "final_answer" and len(closed) > 1
                and any(e.fields.get("tool") == "deepseek_web_search" for e in events))
    if outcomes & {"mode", "batch_skipped"} or reason == "disallowed_tool_call":
        stop = "final_answer" if direct else "disallowed_tool_call"
        return (closed.count("mode") == 1 and outcomes <= {"mode", "batch_skipped"}
                and reason in (stop, "interrupted", "internal_error"))
    if reason in ("user_cancelled", "interrupted", "internal_error"):
        return True
    if "cancelled_before_run" in outcomes:
        return False
    if direct:
        return reason == "final_answer"
    if reason == "unknown_tool_limit":
        return "unknown_tool" in outcomes or "unknown_tool" in errors
    if reason == "tool_error_limit":
        return bool(errors - {"unknown_tool"} or outcomes & {"permission", "hook", "policy"})
    return reason in (None, "max_iterations")


def _advance(state, kind, fields):
    """单个提议的因果链。并行调用可以交错，不能共享状态。"""
    if kind == "call.closed":
        return "closed" if state in _CLOSE_FROM.get(fields["state"], ()) else None
    if kind == "confirmation.begin" and state in ("proposed", "rewritten"):
        if fields["layer"] not in ("built_in_rules", "permission_mode"):
            return None
        return "default" if fields["source"] == "default" else "confirming"
    if kind == "confirmation.end" and state in ("default", "confirming"):
        outcome, cause = fields["state"], fields["cause"]
        if state == "default" and cause != "default_denied":
            return None
        if outcome == "allowed" and cause in ("user_allowed", "unknown"):
            return "confirmed_allow"
        if outcome == "denied" and cause != "user_allowed":
            return "confirmed_deny"
        return None
    if kind == "permission.decision":
        layer, decision = fields["layer"], fields["decision"]
        if layer == "hitl_confirmation":
            if state != "confirmed_" + decision:
                return None
        elif state not in ("proposed", "rewritten"):
            return None
        if layer in ("hard_denylist", "workspace_sandbox") and decision != "deny":
            return None
        return {"allow": "allowed", "deny": "denied"}.get(decision)
    if kind == "hook.decision" and state == "allowed":
        return "blocked" if fields["denied"] else "checked"
    if kind == "tool.return" and fields["ok"] != (fields["code"] == "none"):
        return None
    return _TRANSITIONS.get((state, kind))


_TRANSITIONS = {
    ("proposed", "tool.rewritten"): "rewritten",
    ("allowed", "hook.error"): "checked",
    ("allowed", "tool.queued"): "queued",
    ("checked", "tool.queued"): "queued",
    ("queued", "worker.enter"): "worker",
    ("worker", "tool.enter"): "entered",
    ("entered", "tool.return"): "returned",
}
_CLOSE_FROM = {
    "returned": ("returned",), "permission": ("denied",), "hook": ("blocked",),
    "mode": ("proposed", "rewritten"), "batch_skipped": ("proposed", "rewritten"),
    "mixed_search": ("proposed",), "unknown_tool": ("proposed", "worker"),
    "policy": ("proposed", "rewritten", "worker"),
    "cancelled_before_run": ("proposed", "rewritten", "allowed", "worker"),
    "provider_error": ("proposed",), "provider_output_truncated": ("proposed",),
    "provider_content_filtered": ("proposed",), "provider_finish_reason_unsupported": ("proposed",),
    "user_cancelled": ("proposed",), "interrupted": ("proposed", "rewritten"),
    "internal_error": ("proposed", "rewritten"),
}
