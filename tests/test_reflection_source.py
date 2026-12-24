from dataclasses import replace
from pathlib import Path

import pytest

from newcode.reflection.contracts import Decision
from newcode.reflection.rules import select
from newcode.reflection.source import diagnose, fresh, inspect, policy
from reflection_support.factory import preview, sample, setup


@pytest.mark.parametrize("case,reason", [
    ("repeat many","repeat"), ("single many","failure"), ("repair many","recovery"),
    ("verify pair","valuable_success"), ("chat","no_signal"), ("conflict","incomplete"),
    ("denied","unknown"), ("receipt_gap","incomplete"), ("anonymous","unverified_issuance"),
])
def test_selection(tmp_path, monkeypatch, case, reason):
    b, access = setup(tmp_path, monkeypatch)
    data = sample(b, case)
    before = b.database.read_bytes()
    assert inspect(access, data).outcome == "refused"
    view = preview(access, data)
    decision = view if type(view) is Decision else select(view)
    assert decision.reason == reason, decision
    assert fresh(access, data) and before == b.database.read_bytes()
    assert diagnose(b.workspace, "cli", data.first.trace_id.hex).reason == "no_contract"
    assert diagnose(b.workspace, "web", data.first.trace_id.hex).reason == "off"


def test_change(tmp_path, monkeypatch):
    b, access = setup(tmp_path, monkeypatch)
    data = sample(b, "repair many")
    for changed in (replace(data, first=replace(data.first, generation=11)),
                    replace(data, report_digest="0"*64), replace(data, snapshot_digest="0"*64),
                    replace(data, commitments=(replace(data.commitments[0], actions_digest="0"*64),))):
        assert preview(access, changed).outcome == "refused"
    path = b.root / "reflection-policy.json"
    path.write_text('{"enabled":true,"enabled":true}')
    assert not policy(b.workspace) and not fresh(access, data)
    assert not policy(Path.cwd())
