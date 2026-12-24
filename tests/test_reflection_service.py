import gc
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event, Thread
from time import monotonic, sleep
import weakref
from dataclasses import replace

import pytest

from newcode.reflection import service
from newcode.reflection.service import ReflectionHost
from newcode.reflection.source import policy
from reflection_support.factory import sample, setup, execute
from reflection_support.lab import consume, install, sandbox


def test_real_gate(tmp_path, monkeypatch):
    b, access = setup(tmp_path, monkeypatch)
    host = ReflectionHost.open(b.workspace)
    assert host and not ReflectionHost.open(b.workspace)
    try:
        data = sample(b, "repair many")
        for origin in ("test", "baseline", "webhook", "reflection", "memory"):
            p = replace(data.provenance, purpose="direct_business", origins=("cli", origin))
            assert host.begin(data.first, data.commitments[0].goal, p) is None
        assert host.begin(data.first, data.commitments[0].goal, data.provenance) is None
        assert host.try_submit(None).outcome == "refused"
        assert host.reflect_once(None).report.outcome == "refused"
        # 独立生命周期调用演练到许可撤销，未交付测试材料。
        identity = replace(data.first, task_id=__import__("uuid").uuid4())
        token = host.begin(identity, data.commitments[0].goal,
                           replace(data.provenance, purpose="direct_business", origins=("cli",)))
        assert token
        token.revoke()
        assert host.prepare(token, None, (), (), {}) is None
    finally:
        host.close()


def test_automatic_completion(tmp_path, monkeypatch):
    from newcode.evaluation.evidence import assemble
    from newcode.evaluation.rules import evaluate
    b, access = setup(tmp_path, monkeypatch)
    install(monkeypatch)
    host = ReflectionHost.open(b.workspace)
    try:
        raw = execute(b, "verify pair")
        data = sample(b, "verify pair", raw)
        evaluation = evaluate(assemble(raw[0], data.observations), "v2")
        grant = service.Grant(data.first, data.commitments[0].goal, data.provenance,
                              access.generation, monotonic()+60)
        with host._lock:
            host._grants[grant] = None
        job, decision = host.on_task_finished(grant, raw[0], data.commitments, data.observations, evaluation)
        assert job is not None and decision.outcome == "queued"
        evaluation["task"]["verdict"] = "failed"
        assert consume(host, job).report.candidate.rule_id == "S1"
        rejected, decision = host.on_task_finished(grant, raw[0], data.commitments, data.observations, evaluation)
        assert rejected is None and decision.outcome == "refused"
    finally:
        host.close()


def test_prevent_recursive_or_derived_grants(tmp_path, monkeypatch):
    b, _ = setup(tmp_path, monkeypatch, "manual")
    host = ReflectionHost.open(b.workspace)
    try:
        data = sample(b, "chat")
        for purpose in ("reflection","evaluation","memory","compression","replay"):
            provenance = replace(data.provenance, origins=("cli",), purpose=purpose)
            assert not host.begin(data.first, data.commitments[0].goal, provenance)
        for p in (replace(data.provenance, depth=1), replace(data.provenance, principal="other")):
            assert not host.begin(data.first, data.commitments[0].goal, replace(
                p, origins=("cli",), purpose="direct_business"))
    finally:
        host.close()


def test_three_cycles_and_rate(tmp_path, monkeypatch):
    b, _ = setup(tmp_path, monkeypatch)
    data = sample(b, "repeat many")
    install(monkeypatch)
    for _ in range(3):
        host = ReflectionHost.open(b.workspace)
        try:
            job = sandbox(host, data)
            host._starts.extend([monotonic()]*6)
            assert host.reflect_once(job).report.reason == "budget"
            assert host.health()["retained_bytes"] == 0
            assert not host._pending
            assert host._evaluate(job, monotonic()-6).report.reason == "expired"
        finally:
            host.close()
        assert not host._worker and not host._jobs


def test_policy_changed_after_delivery(tmp_path, monkeypatch):
    b, _ = setup(tmp_path, monkeypatch)
    install(monkeypatch)
    host = ReflectionHost.open(b.workspace)
    try:
        job = sandbox(host, sample(b, "verify pair"))
        assert host.try_submit(job).outcome == "queued"
        until = monotonic()+5
        while not host.health()["results"] and monotonic()<until:
            sleep(.01)
        assert host.health()["results"] == 1
        (b.root / "reflection-policy.json").unlink()
        assert host.take(job).report.outcome == "refused"
        assert host.health()["retained_bytes"] == 0
    finally:
        host.close()


@pytest.mark.parametrize("mode", ["manual", "auto"])
def test_host(tmp_path, monkeypatch, mode):
    b, access = setup(tmp_path, monkeypatch, mode)
    host = ReflectionHost.open(b.workspace)
    install(monkeypatch)
    try:
        data = sample(b, "repair many")
        job = sandbox(host, data)
        if mode == "manual":
            assert host.try_submit(job).reason == "manual"
            out = host.reflect_once(job)
        else:
            assert host.try_submit(job).outcome == "queued"
            out = consume(host, job)
            assert host.take(job) is None
        assert out.report.candidate.rule_id == "R1" and not out.requests
        assert host.reflect_once(job).report.reason == "duplicate"
        again = sandbox(host, sample(b, "repair many"))
        assert host.reflect_once(again).report.reason == "cooldown"
        dead = sandbox(host, sample(b, "single many"))
        dead.grant.revoke()
        assert host.reflect_once(dead).report.outcome == "refused"
        assert host.health()["retained_bytes"] == 0
        del data
        token = weakref.ref(job)
        del job
        gc.collect()
        assert not token()
    finally:
        host.close()


def test_revoke_during_analysis(tmp_path, monkeypatch):
    b, _ = setup(tmp_path, monkeypatch)
    install(monkeypatch)
    host = ReflectionHost.open(b.workspace)
    try:
        job = sandbox(host, sample(b, "verify pair"))
        original = service.analyze
        def invalidate(view):
            out = original(view)
            job.grant.revoke()
            return out
        monkeypatch.setattr(service, "analyze", invalidate)
        assert host.reflect_once(job).report.outcome == "refused"
    finally:
        host.close()


def test_stress_stop(tmp_path, monkeypatch):
    b, access = setup(tmp_path, monkeypatch)
    host = ReflectionHost.open(b.workspace)
    paused, release = Event(), Event()
    def stall(*args):
        paused.set()
        release.wait(8)
        raise OSError("PRIVATE_SENTINEL")
    monkeypatch.setattr(service, "inspect", stall)
    worker = host._worker
    try:
        data = sample(b, "repeat many")
        jobs = [sandbox(host, replace(data, report_digest=f"{i:064x}")) for i in range(129)]
        assert host.try_submit(jobs[0]).outcome == "queued"
        assert paused.wait(3)
        decisions = []
        threads = [Thread(target=lambda batch: decisions.extend(host.try_submit(j) for j in batch),
                          args=(jobs[1+i::16],)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(1)
        assert len(decisions) == 128
        assert sum(d.outcome=="queued" for d in decisions) == host.health()["pending"] == 8
        assert all(d.reason in ("accepted","busy","capacity") for d in decisions)
        with host._lock:
            assert host.try_submit(jobs[0]).reason == "busy"
        started = monotonic()
        host.close()
        print("close_ms", (monotonic()-started)*1000)
        assert monotonic()-started < .1 and worker.is_alive()
        assert not ReflectionHost.open(b.workspace)
        assert host.take(jobs[0]).report.outcome == "refused"
    finally:
        release.set()
        worker.join(3)
        host.close()
    assert not worker.is_alive() and host.health()["retained_bytes"] == 0
    assert host.health()["discarded"] == 8


def test_cli(tmp_path, monkeypatch):
    b, access = setup(tmp_path, monkeypatch)
    home = str(Path.home())
    env = dict(os.environ, USERPROFILE=home, HOME=home, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    for name in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY"):
        env.pop(name, None)
    def command(*args):
        p = subprocess.run([sys.executable, "-B", "-m", "newcode.reflection", *args],
                           cwd=b.workspace, env=env, capture_output=True, timeout=15)
        assert not p.stderr and b"PRIVATE_SENTINEL" not in p.stdout
        return json.loads(p.stdout)
    assert command("status")["modes"] == {"cli":"auto","web":"off"}
    assert command("diagnose", "PRIVATE_SENTINEL", "--origin","cli")["reason"] == "not_visible"
    assert command("diagnose", "0"*32, "--origin","cli")["outcome"] == "refused"
    assert not b.database.exists()
    data = sample(b, "chat")
    before = b.database.read_bytes()
    result = command("diagnose", data.first.trace_id.hex, "--origin", "cli")
    print(result)
    assert result["reason"] == "no_contract" and result["outcome"] == "diagnostic"
    assert before == b.database.read_bytes()
    (b.root / "reflection-policy.json").unlink()
    assert command("status")["modes"]["cli"] == "off"
    assert ReflectionHost.open(b.workspace) is None


def test_boundary_and_fault(tmp_path, monkeypatch):
    b, _ = setup(tmp_path, monkeypatch, "manual")
    host = ReflectionHost.open(b.workspace)
    try:
        data = sample(b, "verify pair")
        job = sandbox(host, data)
        host._bytes = 8 << 20
        assert host.reflect_once(job).report.reason == "capacity"
        host._bytes = 0
        monkeypatch.setattr(service, "inspect", lambda *a: 1/0)
        assert host.reflect_once(job).report.reason == "unavailable"
        assert host.health()["retained_bytes"] == 0
        monkeypatch.setattr(service, "monotonic", lambda: 1/0)
        assert host.reflect_once(job).report.reason == "unavailable"
    finally:
        host.close()
