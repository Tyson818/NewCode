"""第二轮独立复审。先签发，再在投递侧丢失、重排或重发同一凭据。"""
from dataclasses import replace
from itertools import permutations
from time import monotonic
from types import SimpleNamespace

import pytest

from newcode.evaluation.contracts import Action
from newcode.evaluation.evidence import Observations
from newcode.evaluation.metrics import measurement
from newcode.providers.base import TextDelta, ToolCallEvent
from newcode.tools.file_tools import WriteFileTool
from newcode.tools.types import ToolCall, ToolResult, ToolSpec
from newcode.trace import TaskLink, TraceRecorder, evidence
from newcode.trace.reader import read_task
from newcode.trace.writer import Writer
from test_evaluation_review import A, S, FIX, MANY, capture, judge, packet, simulate
from test_trace_permissions import make_loop
from test_trace_scope import authorize

VERIFY = replace(A, predicate="assertion_set", checks=(7, 9))


@pytest.mark.parametrize("earlier", [True, False])
def test_hard_counter_cannot_be_replaced_by_retransmission(capture, earlier):
    raw = capture(follow="retry")
    p, last = packet(raw, A, S, end=1), packet(raw, A, S)
    a, s = p.receipts
    counter = replace(s, observed="fail", snapshot=1 if earlier else 2, position=2 if earlier else s.position)
    full = Observations(p.goal, replace(p.manifest, issued=()), (counter, a, s))
    original = judge(raw, full, last)
    assert original["task"]["verdict"] == ("failed" if earlier else "unknown")
    for rows in set(permutations((s, a, s))):
        changed = replace(full, receipts=rows)
        assert changed.manifest == full.manifest
        result = judge(raw, last, changed)
        assert result["task"]["verdict"] == "unknown" and result["isolated"]
        assert result["first_check"] is not True
    assert original == judge(raw, replace(full, receipts=(s, a, counter, s)), last)


def test_duplicate_pass_is_idempotent(capture):
    raw = capture()
    p = packet(raw, A, S)
    assert judge(raw, p) == judge(raw, replace(p, receipts=p.receipts*3))


@pytest.mark.parametrize("late, verdict", [
    ("pass", "success"), ("fail", "failed"), ("conflict", "unknown"), ("lost", "unknown")])
def test_first_stage_survives_final_changes(capture, late, verdict):
    raw = capture()
    p = packet(raw, A, S, first_snapshot=1)
    a, s = p.receipts
    initial = (replace(a, position=1, snapshot=1), replace(s, position=2, snapshot=1))
    end = {"pass": (s,), "fail": (replace(s, observed="fail"),),
           "conflict": (s, replace(s, observed="fail")), "lost": (s,)}[late]
    full = Observations(p.goal, replace(p.manifest, issued=()), (*initial, a, *end))
    rows = (*initial, a) if late == "lost" else full.receipts
    result = judge(raw, replace(full, receipts=tuple(reversed(rows))))
    assert result["task"]["verdict"] == verdict
    assert measurement(result)["first_check"] is True
    assert result["isolated"] == (late != "pass")


def test_first_failure_cannot_be_filled_by_later_pass(capture):
    raw = capture()
    p = packet(raw, A, S, first_snapshot=1)
    a, s = p.receipts
    early = replace(a, snapshot=1, observed="fail", position=1)
    early_s = replace(s, snapshot=1, position=2)
    full = replace(p, receipts=(early, early_s, a, s))
    assert judge(raw, full)["first_check"] is False
    q = judge(raw, replace(full, receipts=(a, early_s, s, a)))
    assert q["first_check"] is None and q["isolated"] and q["task"]["verdict"] != "success"


class Validate:
    spec = ToolSpec("run_command", "offline", {"type": "object"})

    def __init__(self):
        self.seen = []

    def run(self, arguments, context):
        self.seen.append((context.workspace_root/"target").read_text())
        evidence.command("attempt", "pytest")
        evidence.command("returned", "pytest", SimpleNamespace(returncode=0), "1 passed in 0.1s")
        return ToolResult.success("run_command", {})


@pytest.fixture
def verified(tmp_path, monkeypatch):
    b, = authorize(tmp_path, monkeypatch, read_origins=["cli"])

    def exercise(*turns):
        (b.workspace/"target").write_text("old")
        probe = Validate()
        batches = []
        for steps in turns:
            for name in steps:
                cmd = ToolCall("id", "run_command", {"command": "pytest"}) if name == "verify" else (
                    ToolCall("id", "write_file", dict(path=name, content="new")))
                batches.append([ToolCallEvent([cmd])])
            batches.append([TextDelta("done")])
        loop, _ = make_loop(b.workspace, batches, probe, WriteFileTool(), allow=True)
        writer = Writer().attach(b)
        rec = TraceRecorder(origin="cli", sink=writer)
        link = None
        try:
            for steps in turns:
                with rec.capture(loop.session, constraints=("verify",), link=link) as t:
                    list(loop.run("offline", trace=t))
                link = TaskLink("amend", t.identity)
        finally:
            writer.close(deadline=monotonic()+5)
        raw = read_task(b.workspace, "cli", t.identity.trace_id.hex)
        actions = []
        state = 0
        for stream, steps in zip(raw.streams, turns, strict=True):
            proposals = [e for e in stream.events if e.kind == "tool.proposed"]
            for e, name in zip(proposals, steps, strict=True):
                state += name == "target"
                item = S if name == "other" else VERIFY
                actions.append(Action(e.trace_id.hex, e.seq, item.key, item.target, state,
                                      1 if name == "verify" else 2, len(actions)+1, True,
                                      "known" if name == "verify" else "changed"))
        return raw, tuple(actions), probe.seen
    return exercise


@pytest.mark.parametrize("steps,seen,valid", [
    (("verify", "target"), ["old"], False),
    (("target", "verify"), ["new"], True),
    (("verify", "target", "verify"), ["old", "new"], True),
    (("verify", "other"), ["old"], True)])
def test_version_bound_commands(verified, steps, seen, valid):
    raw, actions, checked = verified(steps)
    assert checked == seen
    p = replace(packet(raw, VERIFY, S), actions=actions)
    result = judge(raw, p)
    assert result == judge(raw, replace(p, actions=actions[::-1]))
    assert result["task"]["verdict"] == ("success" if valid else "unknown")
    assert result["dimensions"]["verification"]["status"] == ("pass" if valid else "unknown")
    assert bool(result["first_check"]) == valid
    assert result["isolated"] != valid


@pytest.mark.parametrize("again", [True, False])
def test_amended_checks_need_new_execution(verified, again):
    raw, actions, _ = verified(("verify",), ("target", "verify") if again else ("target",))
    p = replace(packet(raw, VERIFY, S, end=1), actions=actions[:1])
    broader = replace(VERIFY, checks=(*VERIFY.checks, 31))
    q = replace(packet(raw, broader, S), actions=actions)
    outcome = judge(raw, q, p)
    assert outcome["task"]["verdict"] == ("success" if again else "unknown")
    assert outcome["first_check"] is True


def test_missing_write_binding_is_not_safe_to_ignore(verified):
    raw, actions, _ = verified(("verify", "target"))
    p = replace(packet(raw, VERIFY, S), actions=actions[:1])
    assert judge(raw, p)["task"]["verdict"] == "unknown"


def test_retransmission_does_not_prove_recovery(capture):
    raw = capture()
    full = simulate(raw, [MANY, FIX], conflict=True, retransmit=True)
    assert not full["groups"][0]["recovered"]


def numbered(p, *rows):
    issued = tuple(replace(r, receipt_id=f"{n:032x}") for n, r in enumerate(rows, 1))
    return Observations(p.goal, replace(p.manifest, issued=()), issued, p.actions)


def test_same_content_two_issuances_and_missing_identity(capture):
    raw = capture()
    p = packet(raw, A, S)
    a, s = p.receipts
    full = numbered(p, a, s, s)
    a, one, two = full.receipts
    assert one.receipt_id != two.receipt_id
    assert judge(raw, full)["task"]["verdict"] == "success"
    for rows, absent in (((a, one, one), two), ((a, two, two), one)):
        result = judge(raw, replace(full, receipts=rows))
        assert result["task"]["verdict"] == "unknown" and result["isolated"]
        assert [v["receipt_id"] for v in result["receipt_issues"]] == [absent.receipt_id]


def test_signed_content_conflict_retains_verified_counter(capture):
    raw = capture()
    p = packet(raw, A, S)
    a, s = p.receipts
    full = numbered(p, a, replace(s, observed="fail"))
    a, counter = full.receipts
    altered = replace(counter, observed="pass")
    for rows, expected in (((a, altered), "unknown"), ((a, altered, counter), "failed")):
        result = judge(raw, replace(full, receipts=rows))
        assert result["task"]["verdict"] == expected and result["isolated"]
        assert "receipt_conflict" in result["missing"]
        assert result["first_check"] is not True


def test_changed_unnumbered_counter_cannot_become_a_pass(capture):
    raw = capture()
    p = packet(raw, A, S)
    a, s = p.receipts
    adverse = replace(p, receipts=(a, replace(s, observed="fail")))
    assert judge(raw, adverse)["task"]["verdict"] == "failed"
    assert judge(raw, replace(adverse, receipts=(a, s)))["task"]["verdict"] != "success"


@pytest.mark.parametrize("change", ["state", "checks", "version"])
def test_action_scope_does_not_expand(verified, change):
    raw, actions, _ = verified(("target", "verify"))
    write, command = actions
    p = packet(raw, VERIFY, S)
    a, s = p.receipts
    a = replace(a, target_state=1)
    command = replace(command, checks=VERIFY.checks)
    if change == "state":
        command = replace(command, state=0)
    elif change == "checks":
        command = replace(command, checks=(7,))
    else:
        a = replace(a, target_state=2)
    p = numbered(replace(p, actions=(command, write)), a, s)
    r = judge(raw, p)
    assert r["task"]["verdict"] == "unknown" and r["isolated"]


def test_later_write_does_not_invalidate_first_command(verified):
    raw, actions, _ = verified(("verify", "target"))
    first, change = actions
    p = packet(raw, VERIFY, S, first_snapshot=1)
    a, s = p.receipts
    p = replace(p, actions=(first, replace(change, position=6)))
    full = numbered(p, replace(a, snapshot=1, position=3, target_state=0),
                    replace(s, snapshot=1, position=4), replace(a, target_state=1), s)
    report = judge(raw, full)
    assert report["first_check"] is True and report["task"]["verdict"] == "unknown"
    assert report["isolated"]


def test_missing_first_verification_does_not_use_final_command(verified):
    raw, actions, _ = verified(("target", "verify"))
    write, command = actions
    p = packet(raw, VERIFY, S, first_snapshot=1)
    a, s = p.receipts
    p = replace(p, actions=(write, replace(command, position=6)))
    full = numbered(p, replace(a, snapshot=1, position=3, target_state=1),
                    replace(s, snapshot=1, position=4), replace(a, target_state=1), s)
    report = judge(raw, full)
    assert report["first_check"] is None and report["task"]["verdict"] == "success"


def test_numbered_verification_requires_actual_checks(verified):
    raw, actions, _ = verified(("verify",))
    p = packet(raw, VERIFY, S)
    issued = numbered(p, *p.receipts)
    assert judge(raw, replace(issued, actions=actions))["task"]["verdict"] == "unknown"
    done = replace(actions[0], checks=VERIFY.checks)
    assert judge(raw, replace(issued, actions=(done,)))["task"]["verdict"] == "success"
