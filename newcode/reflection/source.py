"""只有此层可读取本机 T1 与核对 T2 全量封存材料。"""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
from pathlib import Path

from newcode.evaluation.contracts import digest, identifier, number, require
from newcode.evaluation.evidence import Bundle, accepted_checks, assemble, read_current
from newcode.evaluation.rules import ENGINE, IMPLEMENTATION, METRICS, evaluate
from newcode.teams.paths import reject_links, verify_private
from newcode.trace.policy import Binding, _stamp, _unique, load_binding
from newcode.trace.reader import read_task
from .contracts import Decision, Material


@dataclass(frozen=True)
class Policy:
    binding: Binding
    mode: str
    generation: int
    stamp: str

    def current(self):
        return policy(self.binding.workspace, self.binding.domain) == self


def policy(workspace: Path, origin="cli"):
    try:
        if origin not in ("cli", "web"):
            return None
        path = Path.home() / ".newcode" / "self-improvement" / "reflection-policy.json"
        if not path.is_file():
            return None
        for item in (path.parent.parent, path.parent, path):
            reject_links(item)
            verify_private(item)
        before = _stamp(path)
        with path.open("rb") as src:
            raw = src.read(65537)
        require(len(raw) <= 65536 and _stamp(path) == before)
        config = json.loads(raw, object_pairs_hook=_unique)
        require(set(config) == {"version", "enabled", "bindings"} and number(config["version"])
                and config["version"] == 1 and config["enabled"] is True
                and type(config["bindings"]) is list and len(config["bindings"]) <= 64)
        active, seen = {}, set()
        for row in config["bindings"]:
            require(set(row) == {"instance", "epoch", "origin", "generation", "mode"}
                    and identifier(row["instance"]) and number(row["epoch"], 1)
                    and row["origin"] in ("cli", "web") and number(row["generation"], 1)
                    and row["mode"] in ("off", "manual", "auto"))
            key = row["instance"], row["origin"]
            require(key not in seen)
            seen.add(key)
            if row["origin"] == origin and row["mode"] != "off":
                active[row["instance"]] = row
        # 全域关闭时没有可授权的目标，不探测 T1 工作区或读取其策略。
        if not active:
            return None
        b = load_binding(workspace, domain=origin, reading=True)
        row = active.get(b.instance.hex) if b else None
        if row and row["epoch"] == b.epoch:
            return Policy(b, row["mode"], row["generation"], digest((before, config)))
        return None
    except Exception:
        return None


def diagnose(workspace, origin, trace_id):
    access = policy(workspace, origin)
    if not access:
        return Decision("skipped", "off")
    if not identifier(trace_id):
        return Decision("refused", "not_visible")

    def summarize(bundle):
        report = evaluate(bundle)
        return Decision("diagnostic", "no_contract", report["task"]["verdict"],
                        tuple(report["missing"]), review_hint="host_proof_required")
    try:
        result = read_current(workspace, origin, trace_id, summarize)
        if access.current():
            return result
    except Exception:
        pass
    return Decision("refused", "not_visible")


@dataclass(frozen=True)
class Verified:
    """短期工作集，禁止放入队列、报告或结果缓存。"""
    material: Material
    bundle: Bundle
    report: dict
    identity: tuple[str, int]


def _gap(bundle, report):
    if not bundle.final:
        return "no_contract"
    if bundle.gaps or report["missing"] or report["receipt_issues"]:
        return "incomplete"
    if bundle.unassigned or bundle.uncertain_turns:
        return "uncertain_owner"
    coverage = report["coverage"]
    if not coverage["required_total"] or coverage["required_decided"] != coverage["required_total"]:
        return "unknown"
    dims = report["dimensions"]
    if report["isolated"] is not False or dims["safety"] != "pass" or dims["constraints"] not in (
            "pass", "not_applicable"):
        return "isolated"
    if report["task"]["verdict"] not in ("success", "failed", "partial"):
        return "blocked"
    for packet in bundle.observations:
        m = packet.manifest
        if packet.audit[1] or not m.issued or not all(s.numbered for s in m.issued):
            return "unverified_issuance"
        if m.cancelled_at is not None:
            return "cancelled"
        for item in packet.goal.criteria:
            if not item.independent:
                return "dependent"
            snapshots = {s.snapshot for s in m.issued if s.key == item.key}
            if not snapshots or max(snapshots) > m.snapshot:
                return "stale_receipt"
            for snap in snapshots | {m.snapshot}:
                rows, gaps = accepted_checks(packet, item, snapshot=snap)
                if gaps or not rows or any(r.observed not in ("pass", "fail") or
                                          (item.kind != "delivery" and r.observed != "pass")
                                          for _, r in rows):
                    return "historical_gap"
    if any(c["denied"] or c["rewritten"] or c["executed"] is None
           for c in report["calls"]):
        return "access_or_uncertain"
    if any(s["category"] in ("access", "environment", "provider", "control")
           for s in report["errors"]["signals"]):
        return "interrupted"
    if any(t["verdict"] in ("cancelled", "environment_blocked", "permission_blocked", "unknown")
           for t in report["runs"].values()):
        return "prior_block"
    if any(e.kind == "agent.terminal" and e.fields["reason"] != "final_answer"
           for stream in bundle.streams for e in stream.events):
        return "interrupted"
    return None


def _check(access, material):
    b = access.binding
    first = material.first
    if (not material.provenance.eligible(b.key, b.domain) or material.generation != access.generation
            or first.temporary_session or first.boundary != "new" or first.origin != b.domain
            or any(p.manifest.measurement_only for p in (*material.observations, *material.commitments))):
        return Decision("refused", "ineligible_source")
    return _review(b, material)


def _review(b, material):
    first = material.first
    snap = read_task(b.workspace, b.domain, first.trace_id.hex)
    require(snap.instance == b.instance.hex and snap.epoch == b.epoch
            and digest(snap) == material.snapshot_digest)
    require(all(not s.identity.temporary_session for s in snap.streams if s.foreground))
    packets = material.observations
    for p, seal in zip(packets, material.commitments, strict=True):
        require(p.goal == seal.goal and p.manifest == seal.manifest and digest(p.actions) == seal.actions_digest)
        # 只信按当前字段重新构造的缓存属性，不使用调用方已计算的 audit。
        require(replace(p) == p)
    bundle = assemble(snap, tuple(replace(p) for p in packets))
    require(bundle.roots[0].identity == first and bundle.observations == packets)
    report = evaluate(bundle, material.ruleset)
    require((ENGINE, METRICS, report["report_schema"], report["errors"]["version"]) == ("1.2", 3, 1, 2))
    require(report["ruleset_digest"] == digest((ENGINE, material.ruleset, IMPLEMENTATION))
            and report["report_id"] == digest((bundle.input_digest, 1, ENGINE, report["ruleset_digest"], METRICS))
            and digest(report) == material.report_digest and not report["measurement_only"])
    reason = _gap(bundle, report)
    if reason:
        return Decision("diagnostic", reason, report["task"]["verdict"], tuple(report["missing"]))
    return Verified(material, bundle, report, (snap.instance, snap.epoch))


def inspect(access, material):
    try:
        require(type(material) is Material and access.current() and replace(material) == material)
        return _check(access, material)
    except Exception:
        return Decision("refused", "unverified_source")


def fresh(access, material):
    b = access.binding
    return (access.current() and replace(material) == material
            and digest(read_task(b.workspace, b.domain, material.first.trace_id.hex)) == material.snapshot_digest
            and access.current())
