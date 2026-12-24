from dataclasses import replace

import pytest

from newcode.evaluation.contracts import canonical
from newcode.reflection.contracts import Decision, RankingRequest
from newcode.reflection.report import analyze, consistent
from reflection_support import lines
from reflection_support.factory import preview, sample, setup


def test_development(tmp_path, monkeypatch):
    b, access = setup(tmp_path, monkeypatch)
    actual = {}
    for row in lines("scenarios"):
        n, group, case = row.split(" ", 2)
        if group != "dev":
            continue
        view = preview(access, sample(b, case))
        out = view if isinstance(view, Decision) else analyze(view)
        assert b"PRIVATE_SENTINEL" not in canonical(out)
        c = getattr(out, "candidate", None)
        if c:
            assert consistent(view, out)
            assert not any((c.retrievable, c.injectable, c.verified))
            assert c.status == "pending_review"
            assert not consistent(view, replace(out, candidate=replace(c, recommend="unsafe")))
            assert not consistent(view, replace(out, evidence=out.evidence[:-1]))
        # 答案表的横线表示没有直接错误，正向候选的契约值为 not_applicable。
        actual[n] = [out.outcome, c.rule_id if c else "-",
                     c.direct_error if c and c.direct_error != "not_applicable" else "-",
                     c.recommend if c else "-"]
    expected = {n:cols for n,*cols in (s.split() for s in lines("oracle")) if n in actual}
    assert len(actual) == 48
    assert [(n, actual[n], expected[n]) for n in actual if actual[n] != expected[n]] == []


def test_offline_only():
    r = RankingRequest((1, 3), (1, 2), (2,))
    assert r.accepts(dict(choice=3, refs=(1,2)))
    for bad in (dict(choice=1, refs=(1,)), dict(choice=3, refs=(2,7)), dict(choice=True, refs=(2,)),
                dict(choice=1, refs=(2,), tool="write"), dict(choice=1, refs=(2,)*65)):
        assert not r.accepts(bad)
    with pytest.raises(ValueError):
        RankingRequest((1,), ("text",), ())


def test_simulated_reservation():
    # 纯离线模拟，不能持有任何客户端或工具。按最坏情况核算。
    class Offline:
        used = False
        spent = 0

        def rank(self, request, reply, *, tokens=1024, cap=256, price=1, remaining=1280, elapsed=0):
            if (self.used or price is None or tokens > 1024 or cap > 256
                    or (tokens + cap) * price > remaining):
                return None
            self.used = True
            self.spent = (tokens + cap) * price
            return reply["choice"] if elapsed < 1 and request.accepts(reply) else None

    model = Offline()
    r = RankingRequest((1,), (1,), ())
    reply = dict(choice=1, refs=(1,))
    for options in (dict(tokens=1025), dict(cap=257), dict(price=None), dict(remaining=0)):
        assert model.rank(r, reply, **options) is None
    assert not model.used
    assert model.rank(r, reply, elapsed=1) is None and model.spent == 1280
    assert model.rank(r, reply) is None
    assert Offline().rank(r, reply) == 1


def test_counter_and_missing_strategy(tmp_path, monkeypatch):
    b, access = setup(tmp_path, monkeypatch)
    view = preview(access, sample(b, "repair many"))
    valid = analyze(view)
    assert valid.candidate.counter
    assert not consistent(view, replace(valid, candidate=replace(valid.candidate, counter=())))
    assert not consistent(view, replace(valid, candidate=replace(valid.candidate, verified=True)))
    assert not consistent(view, replace(valid, candidate=replace(valid.candidate, retrievable=True)))
    assert not consistent(view, replace(valid, candidate=replace(valid.candidate, injectable=True)))
    assert not consistent(view, replace(valid, rule_digest="0"*64))
    assert not consistent(view, replace(valid, claims=valid.claims[1:]))
    view.report["calls"][-1]["executed"] = False
    assert analyze(view).outcome == "abstained"
