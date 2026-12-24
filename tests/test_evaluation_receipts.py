from dataclasses import replace
from uuid import uuid4
import sqlite3
from contextlib import closing
import pytest

from evaluation_support.checks import receipt
from evaluation_support.observer import seal
from newcode.evaluation.contracts import Criterion, GoalContract
from newcode.evaluation.evidence import Observations, assemble, receipts, read_current
from newcode.trace.reader import read_task, StoreError
from test_evaluation_reader import seed


def test_binding(tmp_path, monkeypatch):
    b, key = seed(tmp_path, monkeypatch)
    raw = read_task(b.workspace, "cli", key)
    goal = GoalContract(uuid4().hex, 1, (Criterion(1, 1, "assertion_set"), Criterion(2, 2, "no_write", "safety")))
    m = seal(b, goal.assignment, [raw.streams[0].identity], 1, 4)
    item = goal.criteria[0]
    check = receipt(m, item, 2, "pass")
    packet = Observations(goal, m, (check,))
    assert not assemble(raw, (packet,)).gaps
    for change in (dict(target=2), dict(revision=2), dict(run=uuid4().hex), dict(position=5),
                   dict(checker="blind"), dict(version=2), dict(assignment=uuid4().hex)):
        assert not list(receipts(replace(packet, receipts=(replace(check, **change),)), item))
    for change in (dict(scope="f"*64), dict(required=(uuid4().hex,)), dict(sealed=False)):
        assert assemble(raw, (replace(packet, manifest=replace(m, **change)),)).gaps


def test_recheck_before_output(tmp_path, monkeypatch):
    b, key = seed(tmp_path, monkeypatch)
    def mutate(_):
        with closing(sqlite3.connect(b.database)) as db:
            db.execute("UPDATE events SET monotonic_ns=200 WHERE seq=6")
            db.commit()
    with pytest.raises(StoreError, match="stale"):
        read_current(b.workspace, "cli", key, mutate)


def test_stale_or_empty_receipt(tmp_path, monkeypatch):
    from newcode.evaluation.evidence import accepted_checks
    b, key = seed(tmp_path, monkeypatch)
    raw = read_task(b.workspace, "cli", key)
    item = Criterion(1, 1, "assertion_set", checks=(1, 2))
    goal = GoalContract(uuid4().hex, 1, (item, Criterion(2, 2, "no_write", "safety")))
    m = seal(b, goal.assignment, [raw.streams[0].identity], 2, 4)
    check = receipt(m, item, 2, "pass", checks=(1, 2))
    for invalid in ((replace(check, checks=()),), (replace(check, snapshot=1),),
                    (replace(check, observed="error"),), (check, replace(check, observed="fail"))):
        valid, gaps = accepted_checks(Observations(goal, m, invalid), item)
        assert not valid and gaps


def test_no_retained_host_objects(tmp_path, monkeypatch):
    import gc
    import weakref
    from newcode.evaluation.rules import evaluate
    from newcode.evaluation.contracts import canonical
    import newcode.evaluation.rules as rules

    b, key = seed(tmp_path, monkeypatch)
    raw = read_task(b.workspace, "cli", key)
    def run(end):
        goal = GoalContract("e"*32,1,(Criterion(1,1,"blind_review"),Criterion(2,1,"no_write","safety")))
        manifest = seal(b,goal.assignment,[raw.streams[0].identity],1,3)
        check = receipt(manifest,goal.criteria[0],1,"pass",checker="blind")
        packet = Observations(goal, manifest, (check,))
        ref = weakref.ref(packet)
        bundle = assemble(raw, (packet,))
        if end:
            def interrupt(*args):
                raise end("SECRET")
            with monkeypatch.context() as context:
                context.setattr(rules, "_check", interrupt)
                with pytest.raises(end):
                    evaluate(bundle)
        else:
            assert b"SECRET" not in canonical(evaluate(bundle))
        return ref
    refs = [run(end) for end in (None,RuntimeError,TimeoutError,PermissionError)]
    gc.collect()
    assert all(ref() is None for ref in refs)
