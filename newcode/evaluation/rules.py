"""固定版本的离线规则。所有判断只依赖本次冻结输入。"""
from __future__ import annotations

from collections import defaultdict
from hashlib import sha256
from pathlib import Path

from .contracts import digest
from .evidence import accepted_checks

RULES = ("v1", "v2")
ENGINE = "1.2"
METRICS = 3


def _implementation_digest():
    # 仅摘要随包发布的规则与计量代码。排除路径、平台换行和用户工作区内容。
    root = Path(__file__).resolve().parents[1]
    files = ("evaluation/contracts.py", "evaluation/evidence.py", "evaluation/rules.py",
             "evaluation/errors.py", "evaluation/metrics.py", "trace/usage.py", "trace/reader.py")
    return digest({name: sha256((root/name).read_text(encoding="utf-8").encode()).hexdigest()
                   for name in files})


IMPLEMENTATION = _implementation_digest()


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
    counter = refs if state == "fail" else []
    if gaps and not found:
        counter = [f"check:{packet.manifest.turns[-1][1]}:{idx}"
                   for idx, r in enumerate(packet.receipts) if r.key == item.key]
    return dict(key=item.key, target=item.target, dimension=item.kind, predicate=item.predicate,
                expected=item.limit if item.predicate == "budget_max" else "pass",
                observed=state, actual=found[0][1].value if found else None,
                position=min((r.position for _, r in found), default=None),
                status=state if state in ("pass", "fail") else "unknown",
                basis="independent" if found else "unavailable", support=refs if found else [],
                counter=counter, missing=list(gaps),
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


def _verification_missing(packet, roots, history, children, snapshot, until):
    """只承认同一尝试、同一修订、同一对象最终版本上的实际验证。"""
    if not packet or not any("verify" in s.identity.constraints for s in roots):
        return set()
    m = packet.manifest
    run = m.turns[-1][0]
    turns = {s.identity.trace_id.hex: n for n, s in enumerate(roots, 1)
             if s.identity.run_id.hex == run and s.identity.goal_rev == packet.goal.revision}
    eligible = {s.identity.trace_id.hex for s in roots if "verify" in s.identity.constraints}
    actions = defaultdict(set)
    criteria = {c.key: c for c in packet.goal.criteria}
    for a in packet.actions:
        c = criteria.get(a.criterion)
        if c and c.target == a.target:
            actions[a.trace, a.seq].add(a)
    writes, commands = [], []
    for call in history:
        trace = call["trace"]
        if trace not in turns and trace not in children:
            continue
        seq = int(call["refs"][0].split(":")[1])
        matches = actions[trace, seq]
        a = next(iter(matches)) if len(matches) == 1 else None
        if until is not None and a and a.position > until:
            continue
        if (any(d["kind"] == "file.write" and d["state"] == "direct_tool" for d in call["evidence"])
                or call["tool"] in ("write_file", "replace_in_file") and call["executed"] and call["ok"]):
            writes.append((turns.get(trace), call["iteration"], a))
        if (a and trace in turns and trace in eligible and call["tool"] == "run_command"
                and call["executed"] and call["ok"] and any(
                    d["kind"] == "command" and d["state"] == "returned" and d.get("exit_code") == 0
                    for d in call["evidence"])):
            commands.append((turns[trace], call["iteration"], a))

    def proves(item, turn, iteration, command, receipt):
        if (turn < item.effective_turn or command.criterion != item.key
                or set(command.checks or ()) != set(item.checks)
                or command.position >= receipt.position
                or receipt.target_state is not None and command.state != receipt.target_state):
            return False
        relevant = []
        for owner, step, change in writes:
            # 不能由文件名、调用顺序或另一个对象的状态号推测目标。
            if change is None:
                return False
            if change.target != item.target:
                continue
            if (owner is None or (owner, step) >= (turn, iteration)
                    or change.position >= command.position):
                return False
            relevant.append(change)
        return not relevant or max(relevant, key=lambda a: a.position).state == command.state

    missing = set()
    for item in criteria.values():
        if item.predicate == "assertion_set":
            rows, _ = accepted_checks(packet, item, snapshot=snapshot)
            if not any(proves(item, *cmd, r) for cmd in commands for _, r in rows):
                missing.add(item.key)
    return missing


def _scope_checks(bundle, packet, end, history, *, snapshot=None, until=None):
    """将只读等约束投影到实际派发轮。无唯一归属的调用不作为个人违规。"""
    criteria = packet.goal.criteria if packet else ()
    roots = bundle.roots[:end]
    start = min((c.effective_turn for c in criteria if c.predicate == "no_write"), default=end+1)
    mapping = dict(read_only="no_write", verify="assertion_set",
                   limited_scope="scope_allowed", no_network="no_network")
    gaps, refs = set(), []
    streams = list(enumerate(roots, 1))
    streams.extend((n, s) for n, s in zip(bundle.parents, bundle.children) if n <= end)
    for n, s in streams:
        flags = set(roots[n-1].identity.constraints) | set(s.identity.constraints)
        if packet and any(not any(c.predicate == mapping.get(flag) and c.effective_turn <= n
                                  for c in criteria) for flag in flags):
            gaps.add("uncovered_constraint")
        if "read_only" in flags or n >= start:
            refs.extend(reference(e) for e in s.events
                        if e.kind == "file.write" and e.fields["state"] == "direct_tool")
        if n in bundle.uncertain_turns and (flags or any(
                c.kind != "delivery" and c.effective_turn <= n for c in criteria)):
            gaps.add("uncertain_owner")
    # 首验早于终态时，按宿主动作位置切分实写。没有时序证明就保留缺口。
    if refs and until is not None:
        positions = {(a.trace, a.seq): a.position for a in packet.actions}
        by_ref = {d["ref"]: positions.get((c["trace"], int(c["refs"][0].split(":")[1])))
                  for c in history for d in c["evidence"] if d["kind"] == "file.write"}
        if any(by_ref.get(ref) is None for ref in refs):
            gaps.add("unknown_write_time")
        refs = [ref for ref in refs if by_ref.get(ref) is not None and by_ref[ref] <= until]
    children = {s.identity.trace_id.hex for n, s in streams if not s.foreground}
    absent = _verification_missing(packet, roots, history, children, snapshot, until)
    if absent:
        gaps.add("missing_verification_action")
    return gaps, refs, absent


def _at_cutoff(bundle, end, packets, checks, history):
    packet = packets.get(end)
    available = [n for n in packets if n <= end]
    gaps = {reason for n, reason in bundle.issues if n <= end}
    if not packet:
        gaps.add("no_contract")
    current = checks.get(end, [])
    findings = list(current)
    for n in available:
        gaps.update(why for _, why in packets[n].audit[1])
        if n == end:
            continue
        for f in checks[n]:
            if f["dimension"] != "delivery" and f["status"] != "pass":
                findings.append(f)
                if f["status"] == "unknown":
                    gaps.add("prior_hard_unknown")
    for f in findings:
        gaps.update(set(f["missing"]) & {"conflict", "numeric_conflict"})
    # 即使末包未绑定，已验证前缀中的禁止条件与实写证据仍然有效。
    latest = packets[max(available)] if available else None
    missing, refs, absent = _scope_checks(bundle, latest, end, history)
    gaps.update(missing)
    if refs:
        findings.append(dict(key=None, target=None, dimension="constraint", predicate="no_write",
                             expected="no_write", observed="direct_tool", status="fail",
                             basis="host_observed", support=refs, counter=refs, missing=[],
                             critical=True, independent=False))
    if "missing_verification_action" in gaps:
        for i, f in enumerate(current):
            if f["key"] in absent and f["status"] == "pass":
                findings[i] = dict(f, status="unknown", observed="unknown", support=[],
                                   missing=["missing_verification_action"], basis="unavailable")
    verdict, why = _decision(findings, gaps, packet.manifest.cancelled_at if packet else None)
    return verdict, why, findings, sorted(gaps)


def _first_check(bundle, packet, end, history):
    """只读取首验阶段的封存事实，不沿用最终判定的缺口或否决。"""
    if not packet or any(n <= end for n, _ in bundle.issues):
        return None
    m = packet.manifest
    snapshot = m.first_snapshot
    if snapshot is None:
        position = min((s.position for s in m.issued), default=None)
        versions = {s.snapshot for s in m.issued if s.position == position}
        if len(versions) != 1:
            return None
        snapshot, = versions
    until = None
    if snapshot != m.snapshot:
        until = max((s.position for s in m.issued if s.snapshot == snapshot), default=0)
    gaps, writes, _ = _scope_checks(bundle, packet, end, history, snapshot=snapshot, until=until)
    if writes:
        return False
    missing = bool(gaps)
    for item in packet.goal.criteria:
        rows, reasons = accepted_checks(packet, item, snapshot=snapshot)
        if not rows:
            missing = True
        elif any(r.observed != "pass" or r.position > (m.cancelled_at or m.cutoff) for _, r in rows):
            return False
        elif reasons:
            missing = True
    return None if missing else True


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
    runs = {}
    execution = [_turn(s) for s in bundle.roots]
    for t in execution:
        runs.setdefault(t["run"], dict(verdict="unknown", turns=[]))["turns"].append(t["turn"])
    index = {reference(e): [e.kind, e.event_version] for s in bundle.streams for e in s.events}
    packets = {len(p.manifest.turns): p for p in bundle.observations}
    checks = {}
    for n, p in packets.items():
        for idx, r in enumerate(p.receipts):
            ref = f"check:{p.manifest.turns[-1][1]}:{idx}"
            index[ref] = [r.key, r.target, r.snapshot, r.version, r.position]
        checks[n] = [_check(p, item) for item in p.goal.criteria]
    cutoffs = [n for n, s in enumerate(bundle.roots) if n and s.identity.boundary == "retry"]
    cutoffs.append(len(bundle.roots))
    first_end = min((n for n in packets if n <= cutoffs[0]), default=cutoffs[0])
    first_check = _first_check(bundle, packets.get(first_end), first_end, history)
    for end in cutoffs:
        verdict, why, findings, gaps = _at_cutoff(bundle, end, packets, checks, history)
        run = bundle.roots[end-1].identity.run_id.hex
        runs[run].update(verdict=verdict, reason=why)
    packet = bundle.final
    required = len(packet.goal.criteria) if packet else None
    checked = sum(f["status"] in ("pass", "fail") for f in findings[:required])
    if packet:
        for f in findings:
            if f["observed"] in ("permission","environment"):
                errors["signals"].append(dict(category="access" if f["observed"]=="permission" else "environment",
                                              actor="unknown" if f["observed"]=="permission" else "environment",
                                              code="required_dependency", refs=f["support"]))
            elif f["predicate"] == "assertion_set" and f["status"] == "fail":
                errors["signals"].append(dict(category="verification", actor="unknown",
                                              code="assertion_failed", refs=f["support"]))
    for f in findings:
        f["rule_id"] = f["predicate"] + "." + ruleset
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
    if set(gaps) & {"missing_checkpoint", "missing_child", "uncertain_owner", "wrong_binding",
                    "unsealed", "uncovered_constraint", "invalid_revision", "incomplete_sequence"}:
        for field in ("constraints", "safety"):
            if dimensions[field] != "fail":
                dimensions[field] = "unknown"
    rule_hash = digest((ENGINE, ruleset, IMPLEMENTATION))
    receipt_issues = [dict(trace=p.manifest.turns[-1][1], key=s.key, snapshot=s.snapshot,
                           receipt_id=s.receipt_id, content_digest=s.content_digest, reason=why)
                      for p in packets.values() for s, why in p.audit[1]]
    measurement_only = any(p.manifest.measurement_only for p in bundle.observations)
    report = dict(report_schema=1, receipt_issues=receipt_issues, measurement_only=measurement_only,
                  engine_version=ENGINE, ruleset=ruleset, ruleset_digest=rule_hash,
                  implementation_digest=IMPLEMENTATION, metrics_version=METRICS, input_digest=bundle.input_digest,
                  report_id=digest((bundle.input_digest, 1, ENGINE, rule_hash, METRICS)),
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
                  isolated=bool(measurement_only or gaps or verdict in ("unknown","cancelled","permission_blocked","environment_blocked")
                                or dimensions["safety"] != "pass"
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
