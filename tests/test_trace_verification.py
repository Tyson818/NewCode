import pytest
from newcode.trace.evidence import summary


@pytest.mark.parametrize("cmd,code,text,expected", [
    ("pytest -q",0,"1 passed, 1 skipped in 0.1s","reported_pass"),
    ("pytest",1,"1 failed in 0.3s","reported_fail"),
    ("pytest",0,"3 skipped in 0.03s","skipped_only"),
    ("pytest; echo",0,"1 passed in 1s","unknown"),
    ("pytest",0,"0 passed in 1s","unknown"),
    ("pytest",1,"1 passed in 1s","unknown"),
    ("pytest",0,"x"*4200+"1 passed in 0.1s","unknown"),
    ("python -m unittest discover",0,"Ran 2 tests in 0.01s\n\nOK","reported_pass"),
    ("python -m unittest",1,"Ran 2 tests in 0.01s\nFAILED (errors=1)","reported_fail"),
])
def test_summary(cmd,code,text,expected):
    assert summary(cmd,code,text,"")["verification"] == expected
    assert summary(cmd,code,text,"",True)["verification"] == "unknown"
