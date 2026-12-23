from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from time import monotonic, sleep

import pytest

from newcode.trace.store import DAY, Store, StoreError
from newcode.trace.writer import Writer
from test_trace_scope import authorize
from test_trace_store import rows, stream
from test_trace_writer import submit


CHILD = """
import os, sys
from pathlib import Path
from newcode.trace.policy import load_binding
from newcode.trace.store import Store
from newcode.trace import TraceRecorder
from test_trace_review import writing_loop
from test_trace_store import stream
root = Path.cwd()
binding = load_binding(root)
mode = sys.argv[1]
db = Store(binding)
if mode == 'read':
    assert db.db.execute('pragma integrity_check').fetchone() == ('ok',)
    db.close()
    sys.exit(0)
if mode == 'rollback':
    import newcode.trace.store as store
    store._project = lambda *args: os._exit(42)
    db.write(stream(binding))
elif mode == 'effect':
    from newcode.trace.writer import Writer
    from time import sleep
    port = Writer().attach(binding)
    loop, tool, prompts = writing_loop(root)
    seen = []
    def tap(event):
        if event.kind == 'tool.return':
            assert tool.calls == len(prompts) == 1
            (root / 'counter').open('a').write('x')
        return True
    rec = TraceRecorder(origin='cli', sink=port, receiver=tap)
    turn = rec.begin(loop.session)
    list(loop.run('SECRET', trace=turn))
    # 本用例刻意中断已提交的业务前缀。等待独立读端确认，不用关闭耗时猜测提交。
    from time import monotonic
    from test_trace_store import rows
    deadline = monotonic() + 5
    while port.health()['pending'] and monotonic() < deadline:
        sleep(0.005)
    port.close()
    state = port.health()
    visible = rows(binding, "select count(*) from events")[0][0]
    assert not state['loss_unknown'] and state['committed'] == visible > 0, (state, visible)
    assert rows(binding, "select count(*) from events where kind='tool.return'") == [(1,)], state
    os._exit(42)
else:
    data = stream(binding)
    if mode == 'parallel':
        print('ready', flush=True)
        input()
    db.write(data)
    os._exit(42)
"""


def child(binding, mode):
    home = str(binding.root.parent.parent)
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, HOME=home, USERPROFILE=home, PYTHONPATH=os.pathsep.join(
        map(str, [root, root / "tests"])))
    return subprocess.Popen([sys.executable, "-B", "-c", CHILD, mode], env=env,
                            cwd=binding.workspace, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True)


@pytest.mark.parametrize("mode", ["rollback", "committed", "effect"])
def test_real_restart(tmp_path, monkeypatch, mode):
    a, = authorize(tmp_path, monkeypatch)
    with child(a, mode) as p:
        assert p.wait(timeout=30) == 42
    with child(a, "read") as p:
        assert p.wait(timeout=30) == 0
    if mode == "effect":
        assert (a.workspace / "counter").read_text() == "x"
        assert (a.workspace / "out.txt").read_text() == "ok"
        assert rows(a, "select integrity,expected from traces") == [("open", None)]
        assert rows(a, "select count(*) from events where kind='tool.return'") == [(1,)]
    else:
        assert rows(a) == ([] if mode == "rollback" else [("complete", 6)])


def test_two_processes_and_reader(tmp_path, monkeypatch):
    a, = authorize(tmp_path, monkeypatch)
    batch = stream(a)
    with closing(Store(a)) as store:
        store.write(batch[:2])
        with child(a, "parallel") as first, child(a, "parallel") as second:
            assert first.stdout.readline().strip() == second.stdout.readline().strip() == "ready"
            assert rows(a) == [("open", 2)]
            for p in (first, second):
                p.stdin.write("go\n")
                p.stdin.flush()
            deadline = monotonic() + 10
            with closing(sqlite3.connect(a.database)) as reader:
                while first.poll() is None or second.poll() is None:
                    assert monotonic() < deadline
                    assert all(r in [("open", 2), ("complete", 6)] for r in
                               reader.execute("select integrity,received from traces"))
                    sleep(0.002)
            assert first.returncode == second.returncode == 42
        store.write(batch[2:])
    assert rows(a) == [("complete", 6)] * 3


def test_expiry_and_late_replay(tmp_path, monkeypatch):
    a, = authorize(tmp_path, monkeypatch, days=1)
    batch = stream(a)
    now = batch[0].opened_ns
    with closing(Store(a, clock=lambda: now)) as s:
        s.write(batch)
    now += DAY
    with closing(Store(a, clock=lambda: now)) as s:
        assert s.write(batch) == len(batch)
        for name in ("scopes", "traces", "events", "links"):
            assert not rows(a, f"select * from {name}")
        assert not rows(a, "pragma foreign_key_check")


def test_capacity_and_corrupt(tmp_path, monkeypatch):
    a, = authorize(tmp_path, monkeypatch, budget=512 << 10)
    with closing(Store(a)) as s:
        s.write(stream(a))
        assert s.db.execute("pragma max_page_count").fetchone()[0] * 4096 <= a.budget
        (a.database.parent / "space").write_bytes(bytes(a.budget))
        with pytest.raises(StoreError, match="full"):
            s.write(stream(a))
    assert rows(a) == [("complete", 6)]
    (a.database.parent / "space").unlink()
    a.database.write_bytes(b"corrupt file")
    p = Writer().attach(a)
    submit(p, stream(a))
    p.close()
    assert p.health()["dropped"] == 6 and p.health()["committed"] == 0
    assert a.database.read_bytes() == b"corrupt file"


def test_short_lock_and_fatal_worker(tmp_path, monkeypatch):
    a, = authorize(tmp_path, monkeypatch)
    with closing(Store(a)):
        pass
    batch = stream(a)
    with closing(sqlite3.connect(a.database)) as db:
        db.execute("BEGIN EXCLUSIVE")
        p = Writer().attach(a)
        submit(p, batch)
        sleep(0.14)
        db.rollback()
        p.close()
    assert rows(a) == [("complete", 6)]
    def crash(self, batch):
        raise SystemExit
    monkeypatch.setattr(Store, "write", crash)
    p = Writer().attach(a)
    submit(p, batch)
    p.close()
    assert p.health()["loss_unknown"] and p.health()["code"] == "worker_failed"
    assert not p.writer.thread.is_alive()


def test_revoke_before_write_and_no_expired_recreation(tmp_path, monkeypatch):
    import json

    a, = authorize(tmp_path, monkeypatch, days=1)
    path = a.root / "policy.json"
    batch = stream(a)
    now = batch[0].opened_ns
    with closing(Store(a, clock=lambda: now)) as s:
        s.write(batch)
        now += DAY
        s.write([])
        config = json.loads(path.read_text())
        config["trace_enabled"] = False
        path.write_text(json.dumps(config))
        with pytest.raises(StoreError, match="unsafe_scope"):
            s.write(batch)
        config["trace_enabled"] = True
        path.write_text(json.dumps(config))
        now -= DAY
        assert s.write(batch) == len(batch)
    assert not rows(a)
