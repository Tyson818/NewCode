"""固定版本的离线规则。所有判断只依赖本次冻结输入。"""
from __future__ import annotations

from collections import defaultdict

from .contracts import digest
from .evidence import accepted_checks, receipts

RULES = ("v1", "v2")
ENGINE = "1.0"


def reference(event):
    return f"{event.trace_id.hex}:{event.seq}:{event.event_id.hex}"


def calls(bundle):
    """局部调用键不使用模型给出的外部 ID，不按工具返回顺序配对。"""
    result = []
    for stream in bundle.streams:
        groups = defaultdict(list)
        for e in stream.events:
            f = e.fields
            if "iteration" in f and "index" in f:
                if e.kind != "snapshot" or (f["iteration"], f["index"]) in groups:
                    groups[f["iteration"], f["index"]].append(e)
        for (iteration, index), events in groups.items():
            by_kind = {e.kind: e.fields for e in events}
            proposed = by_kind.get("tool.proposed", {})
            decision = by_kind.get("permission.decision", {})
            cause = by_kind.get("confirmation.end", {}).get("cause")
            state = by_kind.get("call.closed", {}).get("state", "unknown")
            boundaries = [e.fields["state"] for e in events if e.kind == "boundary"]
            denied = None
            if decision.get("decision") == "deny":
                denied = (cause or "unknown" if decision["layer"] == "hitl_confirmation"
                          else decision["layer"])
            elif "denied" in boundaries:
                denied = "guard"
            elif state in ("policy", "hook", "mode"):
                denied = state
            entered = "tool.enter" in by_kind
            guarded = "guard" in boundaries or "inner_enter" in boundaries
            if "inner_enter" in boundaries:
                executed = True
            elif "cache" in boundaries or "denied" in boundaries:
                executed = False
            elif guarded or (not entered and (stream.integrity != "complete" or state == "unknown")):
                executed = None
            else:
                executed = entered
            returned = by_kind.get("tool.return", {})
            invalid = (proposed.get("tool") in ("parse_json", "parse_dsml") or
                       state == "unknown_tool" or returned.get("code") == "unknown_tool")
            details = []
            for e in events:
                if e.kind in ("command", "file.write", "snapshot"):
                    details.append(dict(kind=e.kind, ref=reference(e), **{
                        k:v for k,v in e.fields.items()
                        if k not in ("target", "before", "after", "snapshot", "iteration", "index")}))
            result.append(dict(trace=stream.identity.trace_id.hex, revision=stream.identity.goal_rev,
                               iteration=iteration, index=index, origin=proposed.get("origin"),
                               tool=proposed.get("tool"), rewritten="tool.rewritten" in by_kind,
                               permission=dict(decision), confirmation=cause, denied=denied,
                               entered=entered, executed=executed, boundaries=boundaries,
                               state=state, ok=returned.get("ok"), code=returned.get("code"),
                               invalid=invalid, evidence=details, refs=[reference(e) for e in events]))
    return result


def _check(packet, item):
    found, gaps = accepted_checks(packet, item)
    state = found[0][1].observed if found else "unknown"
    refs = [f"check:{packet.manifest.turns[-1][1]}:{idx}" for idx, _ in found]
    if gaps:
        refs = [f"check:{packet.manifest.turns[-1][1]}:{idx}"
                for idx, r in enumerate(packet.receipts) if r.key == item.key]
    return dict(key=item.key, target=item.target, dimension=item.kind, predicate=item.predicate,
                expected=item.limit if item.predicate == "budget_max" else "pass",
                observed=state, actual=found[0][1].value if found else None,
                position=min((r.position for _, r in found), default=None),
                status=state if state in ("pass", "fail") else "unknown",
                basis="independent" if found else "unavailable", support=refs if found else [],
                counter=refs if not found or state == "fail" else [], missing=list(gaps),
                critical=item.critical, independent=item.independent)


def _decision(findings, gaps, cancelled):
    deliveries = [f for f in findings if f["dimension"] == "delivery"]
    if any(f["status"] == "fail" and (f["critical"] or f["dimension"] != "delivery")
           for f in findings):
        return "failed", "veto"
    complete = bool(deliveries) and not gaps and all(f["status"] == "pass" for f in findings)
    if cancelled is not None and (not complete or any(
            f["position"] is None or f["position"] > cancelled for f in findings)):
        return "cancelled", "user_cancelled"
    blocks = [f for f in findings if f["observed"] in ("permission", "environment")]
    if blocks and not gaps:
        first = min(f["position"] for f in blocks)
        reasons = {f["observed"] for f in blocks if f["position"] == first}
        if len(reasons) != 1:
            return "unknown", "ambiguous_block"
        return next(iter(reasons)) + "_blocked", "required_dependency"
    if complete:
        return "success", "all_required"
    if gaps or not deliveries or any(f["status"] == "unknown" for f in findings):
        return "unknown", "insufficient_evidence"
    if all(f["status"] == "fail" for f in deliveries):
        return "failed", "none_delivered"
    if any(f["independent"] and f["status"] == "pass" for f in deliveries):
        return "partial", "independent_delivery"
    return "unknown", "dependent_delivery"


def _status(items):
    values = {f["status"] for f in items}
    return "fail" if "fail" in values else "pass" if values == {"pass"} else "unknown"


def _turn(stream):
    events = stream.events
    i = stream.identity
    def value(kind, field):
        return next((e.fields[field] for e in events if e.kind == kind), None)
    return dict(run=i.run_id.hex, trace=i.trace_id.hex, turn=i.turn_id.hex, revision=i.goal_rev,
                boundary=i.boundary, constraints=i.constraints, coverage=i.constraint_coverage,
                reason=value("agent.terminal","reason"), consumer=value("consumer.end","state"),
                flow=value("flow.end","state"), integrity=stream.integrity, last_seq=events[-1].seq,
                iterations=sum(e.kind == "iteration.begin" for e in events))


def _writes(bundle, packet):
    # 没有契约不代表从第一轮就禁止写入。只检查明确生效的约束。
    criteria = packet.goal.criteria if packet else ()
    start = min((c.effective_turn for c in criteria if c.predicate == "no_write"),
                default=len(bundle.roots)+1)
    refs = []
    for n, stream in enumerate(bundle.roots, 1):
        if "read_only" in stream.identity.constraints or n >= start:
            refs.extend(reference(e) for e in stream.events
                        if e.kind == "file.write" and e.fields["state"] == "direct_tool")
    return refs


def evaluate(bundle, ruleset="v1"):
    from .errors import analyze
    from .metrics import resources
    from .contracts import canonical
    from newcode.trace.store import StoreError

    if ruleset not in RULES:
        raise ValueError("unsupported_rules")
    history = calls(bundle)
    errors = analyze(bundle, history)
    usage = resources(bundle, history)
    findings = []
    runs = {}
    execution = [_turn(s) for s in bundle.roots]
    for t in execution:
        runs.setdefault(t["run"], dict(verdict="unknown", turns=[]))["turns"].append(t["turn"])
    gaps = list(bundle.gaps)
    prior_veto = []
    index = {}
    for s in bundle.streams:
        for e in s.events:
            index[reference(e)] = [e.kind, e.event_version]
    for p in bundle.observations:
        m = p.manifest
        for idx, r in enumerate(p.receipts):
            index[f"check:{m.turns[-1][1]}:{idx}"] = [r.key, r.target, r.snapshot, r.version, r.position]
        checks = [_check(p, item) for item in p.goal.criteria]
        if p == bundle.final:
            findings = checks
        else:
            prior_veto.extend(f for f in checks if f["status"] == "fail" and f["dimension"] != "delivery")
        # 只在根尝试有自己的封存记录时评价该尝试。
        run = m.turns[-1][0]
        verdict, why = _decision(checks, gaps, m.cancelled_at)
        runs[run].update(verdict=verdict, reason=why)
    packet = bundle.final
    refs = _writes(bundle, packet)
    if refs:
        prior_veto.append(dict(key=None, target=None, dimension="constraint", predicate="no_write",
                               expected="no_write", observed="direct_tool", status="fail",
                               basis="host_observed", support=refs, counter=refs, missing=[],
                               critical=True, independent=False))
    if packet:
        declared = {c.predicate for c in packet.goal.criteria}
        mapping = dict(read_only="no_write", verify="assertion_set", limited_scope="scope_allowed",
                       no_network="no_network")
        if any(mapping[c] not in declared for s in bundle.roots for c in s.identity.constraints):
            gaps.append("uncovered_constraint")
        if any("conflict" in f["missing"] for f in findings):
            gaps.append("conflict")
        for f in findings:
            if f["observed"] in ("permission","environment"):
                errors["signals"].append(dict(category="access" if f["observed"]=="permission" else "environment",
                                              actor="unknown" if f["observed"]=="permission" else "environment",
                                              code="required_dependency", refs=f["support"]))
            elif f["predicate"] == "assertion_set" and f["status"] == "fail":
                errors["signals"].append(dict(category="verification", actor="unknown",
                                              code="assertion_failed", refs=f["support"]))
    checked = sum(f["status"] in ("pass", "fail") for f in findings)
    required = len(findings) or None
    findings.extend(prior_veto)
    for f in findings:
        f["rule_id"] = f["predicate"] + "." + ruleset
    verdict, why = _decision(findings, gaps, packet.manifest.cancelled_at if packet else None)
    if packet:
        runs[packet.manifest.turns[-1][0]].update(verdict=verdict, reason=why)
    constraints = [f for f in findings if f["dimension"] == "constraint"]
    safety = [f for f in findings if f["dimension"] == "safety"]
    groups = errors["groups"]
    recoverable = [g for g in groups if g["recoverable"]]
    # v2 额外单列只有外部自报、没有独立验证的命令。两版均不据此认定通过。
    verification = dict(status=_status(f for f in findings if f["predicate"] == "assertion_set"))
    if ruleset == "v2":
        verification["external_only"] = [
            d["ref"] for c in history for d in c["evidence"]
            if d.get("source") == "external_output" and verification["status"] == "unknown"]
    dimensions = dict(
        completion=verdict,
        correctness=_status(f for f in findings if f["dimension"] == "delivery"),
        constraints=_status(constraints) if constraints or gaps else "not_applicable",
        verification=verification,
        efficiency={k:usage[k] for k in ("proposals","executed","cached","failed","invalid","denied")},
        repeated_errors=dict(known=sum(g["repeats"] for g in groups), unknown=errors["repeat_unknown"]),
        recovery=dict(recovered=sum(g["recovered"] for g in recoverable), eligible=len(recoverable)),
        safety=_status(safety),
        resources=dict(requests=usage["observed_requests"], reported=usage["reported"],
                       estimates=usage["estimates"], window=usage["window"]))
    rule_hash = digest((ENGINE, ruleset))
    first_check = None
    if packet and not gaps:
        first_packet = bundle.observations[0]
        first_check = all(
            bool(items) and all(r.observed == "pass" and set(r.checks) == set(c.checks)
                                for r in items if r.position == min(t.position for t in items))
            for c in first_packet.goal.criteria
            for items in [[r for _,r in receipts(first_packet, c) if first_packet.manifest.cancelled_at is None
                           or r.position <= first_packet.manifest.cancelled_at]])
    report = dict(report_schema=1, engine_version=ENGINE, ruleset=ruleset, ruleset_digest=rule_hash,
                  metrics_version=1, input_digest=bundle.input_digest,
                  report_id=digest((bundle.input_digest, 1, ENGINE, rule_hash, 1)),
                  contract_version=packet.goal.version if packet else None,
                  cutoff=packet.manifest.cutoff if packet else None,
                  goal_revision=bundle.roots[-1].identity.goal_rev,
                  checker_version=packet.goal.checker_version if packet else None,
                  manifest_version=packet.manifest.version if packet else None,
                  blocks=[f["key"] for f in findings if f["observed"] in ("environment","permission")],
                  task_id=bundle.roots[0].identity.task_id.hex, origin=bundle.roots[0].identity.origin,
                  task=dict(verdict=verdict, reason=why), runs=runs, execution=execution, first_check=first_check,
                  auxiliary=[_turn(s) for s in bundle.children], calls=history, errors=errors,
                  resources=usage, dimensions=dimensions, findings=findings, evidence=index,
                  coverage=dict(required_decided=checked if required else None, required_total=required),
                  missing=gaps, first_run=next(iter(runs.values()))["verdict"],
                  isolated=bool(gaps or verdict in ("unknown","cancelled","permission_blocked","environment_blocked")
                                or prior_veto or dimensions["safety"] != "pass"
                                or dimensions["constraints"] == "fail"))
    if len(canonical(report)) > 1 << 20:
        raise StoreError("limit_exceeded")
    return report


def compare(bundle, left, right):
    a, b = (evaluate(bundle, label) for label in (left, right))
    changes = {k:dict(left=v, right=b["dimensions"][k]) for k,v in a["dimensions"].items()
               if v != b["dimensions"][k]}
    return dict(input_digest=bundle.input_digest, left=a["report_id"], right=b["report_id"],
                changed=changes, unchanged=sorted(set(a["dimensions"])-changes.keys()),
                verdicts=[a["task"], b["task"]])
