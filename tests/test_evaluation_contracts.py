from hashlib import sha256
from pathlib import Path
import pytest

from newcode.evaluation.contracts import Criterion, GoalContract, CheckReceipt, digest


def test_frozen_oracle():
    source = Path(__file__).parent / "evaluation_support" / "cases.py"
    assert sha256(source.read_bytes().replace(b"\r\n", b"\n")).hexdigest() == (
        "4437c10e55231b93727d9f03c7a15e12b981d0334b15e0aacae9610892798e2f")


def test_closed_contract():
    item = Criterion(1, 1, "artifact_state")
    for bad in ((), (item,), (item, item), [item]):
        with pytest.raises(ValueError):
            GoalContract("0"*32, 1, bad)
    for k, p in [(True, "no_write"), (0, "no_write"), (1, "SECRET")]:
        with pytest.raises(ValueError):
            Criterion(k, 1, p)
    with pytest.raises(ValueError):
        CheckReceipt("0"*32, "1"*32, 1, 1, 1, 0, 1, "pass", checker="external_output")
    assert digest({"a": 1, "b": item}) == digest({"b": item, "a": 1})
