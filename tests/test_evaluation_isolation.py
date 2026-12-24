import pytest
from evaluation_support.manifest import controls, assert_control, schedule, script


def test_tamper():
    frozen = controls()
    frozen["newcode/evaluation/rules.py"] = "tampered"
    with pytest.raises(RuntimeError, match="control_changed"):
        assert_control(frozen)


def test_closed_script():
    plan = schedule()
    assert len(plan) == len({r["id"] for r in plan}) == 72
    assert len({r["family"] for r in plan}) == 12
    for row in plan:
        for item in script(row["family"], row["variant"]):
            if isinstance(item, tuple):
                assert item[0] in ("write_file","read_file","replace_in_file","run_command")
                assert item[1].get("path") in ("out.txt","more.txt","input.txt",None)
                assert item[1].get("command") in (None, "pytest")
