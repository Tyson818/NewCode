from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from newcode.trace.reader import inspect
from newcode.trace.store import Store
from test_trace_scope import authorize
from test_trace_store import stream


def command(binding, *args):
    home = str(binding.root.parent.parent)
    env = dict(os.environ, HOME=home, USERPROFILE=home, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    env.pop("DEEPSEEK_API_KEY", None)
    out = subprocess.run([sys.executable,"-B","-m","newcode.trace",*args],
                         cwd=binding.workspace,env=env,capture_output=True,check=True,timeout=15)
    assert not out.stderr and b"SECRET" not in out.stdout
    return json.loads(out.stdout)


def test_read_only(tmp_path, monkeypatch):
    a,b = authorize(tmp_path, monkeypatch, 2, read_origins=["cli"])
    assert command(a,"status")["domains"]["cli"]["state"]=="no_database"
    assert not a.database.parent.exists()
    with closing(Store(a)) as store:
        batch = [item for _ in range(22) for item in stream(a)]
        store.write(batch)
        store.write(stream(a)[:-1])
    before = {p.name:(p.stat().st_mtime_ns,p.read_bytes()) for p in a.database.parent.iterdir()}
    assert command(a,"status")["domains"]["cli"]["visible"] == {"complete":22,"open":1}
    rows = command(a,"list")["traces"]
    assert len(rows)==20 and rows[0]["integrity"]=="open"
    assert [x["opened_ns"] for x in rows] == sorted([x["opened_ns"] for x in rows],reverse=True)
    trace = rows[1]["trace_id"]
    assert command(a,"show",trace)["outcome"]=="final_answer"
    assert command(b,"show",trace)==command(b,"show","f"*32)
    assert command(a,"show","SECRET\x1b") == {"state":"not_visible"}
    assert before == {p.name:(p.stat().st_mtime_ns,p.read_bytes()) for p in a.database.parent.iterdir()}
    policy = a.root / "policy.json"
    cfg = json.loads(policy.read_text())
    cfg["trace_enabled"] = False
    policy.write_text(json.dumps(cfg))
    assert inspect(a.workspace,"show",trace)["integrity"]=="complete"
    cfg["bindings"][0].pop("read_origins")
    policy.write_text(json.dumps(cfg))
    assert inspect(a.workspace,"list")["traces"]==[]


def test_broken_locked_expired(tmp_path, monkeypatch):
    a, = authorize(tmp_path, monkeypatch, read_origins=["cli"])
    def status():
        return inspect(a.workspace,"status")["domains"]["cli"]["state"]
    with closing(Store(a)) as store:
        store.write(stream(a))
        store.db.execute("BEGIN EXCLUSIVE")
        assert status()=="busy"
        store.db.rollback()
        store.db.execute("UPDATE events SET payload=? WHERE kind='input.accepted'", ('{"SECRET":"bad"}',))
        assert "SECRET" not in str(inspect(a.workspace,"list"))
        store.db.execute("UPDATE traces SET expires_ns=0")
        assert inspect(a.workspace,"list")["traces"]==[]
        store.db.execute("PRAGMA user_version=2")
        assert status()=="unsupported_version"
    a.database.write_bytes(b"SECRET")
    assert status()=="corrupt" and a.database.read_bytes()==b"SECRET"


def test_parent_child_memory_and_secret_filter(tmp_path,monkeypatch):
    import base64
    from threading import Event
    from types import SimpleNamespace
    from urllib.parse import quote
    from newcode.config import AppConfig
    from newcode.memory.service import MemoryService
    from newcode.providers.deepseek import DeepSeekProvider
    from newcode.session import ChatSession
    from newcode.trace import TraceRecorder, flows
    from newcode.trace.writer import open_sink
    from test_trace_permissions import make_loop

    b, = authorize(tmp_path,monkeypatch,read_origins=["cli"])
    secret = "Synthetic/Payload+08"
    snapshots, calls = [], []
    pause, resume, done = Event(),Event(),Event()
    def create(**kwargs):
        calls.append(kwargs)
        return iter([dict(choices=[dict(delta=dict(content="ok", reasoning_content=secret),
                                       finish_reason="stop")],model=secret,usage={"prompt_tokens":10})])
    sdk = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    provider = DeepSeekProvider(AppConfig(model="deepseek-chat"),secret,sdk)
    def generate(request):
        pause.set()
        assert resume.wait(5)
        list(provider.stream_chat([],tools=[],allow_tool_calls=False))
        done.set()
        return '{"action":"ignore"}'
    service = MemoryService(None,generate)
    port = open_sink(b)
    rec = TraceRecorder(origin="cli",sink=port,receiver=lambda e:snapshots.append(e) is None)
    loop,_ = make_loop(b.workspace,[],memory_service=service)
    loop.provider = provider
    try:
        with rec.capture(loop.session) as parent:
            assert list(loop.run(secret,trace=parent))[-1].content=="ok"
        assert pause.wait(3)
        rec.clear()
        resume.set()
        assert done.wait(3)
    finally:
        resume.set()
        service.shutdown(3)
        port.close()
        port.writer.thread.join(5)
    assert len(calls)==2
    main = inspect(b.workspace,"show",parent.identity.trace_id.hex)
    child_id, = main["children_latest"]
    child = inspect(b.workspace,"show",child_id)
    assert main["unresolved_dispatches"]==0
    assert child["events"][2]["parent"]==main["trace_id"]
    assert child["events"][2]["purpose"]=="auto_memory"
    for entry in (child,main):
        assert entry["usage"]["requests"]==1 and entry["usage"]["total_missing"]==1
        assert entry["capture_before_seal_ns"]>0
        assert entry["integrity"]=="complete"
    assert child["times"]["flow.end"]["work_ns"]>0
    assert main["task_times"]["observed_ns"]==main["duration_ns"]
    assert [x["trace_id"] for x in inspect(b.workspace,"list")["traces"]]==[main["trace_id"]]
    observations = repr([rec.health(),snapshots,main,child]).encode()
    files = b"".join(p.read_bytes() for p in b.database.parent.iterdir() if p.is_file())
    for needle in (secret.encode(),base64.b64encode(secret.encode()),quote(secret,safe="").encode()):
        assert needle not in observations+files


def test_incomplete_evidence_is_not_complete(tmp_path,monkeypatch):
    from newcode.session import ChatSession
    from newcode.trace import TraceRecorder
    from newcode.trace.writer import open_sink
    from test_trace_performance import replay
    b, = authorize(tmp_path,monkeypatch,read_origins=["cli"])
    port = open_sink(b)
    rec = TraceRecorder(origin="cli",sink=port)
    replay(b.workspace,"serial",rec)
    port.close()
    port.writer.thread.join(4)
    trace_id = rec.history[-1].identity.trace_id.hex
    with closing(sqlite3.connect(b.database,isolation_level=None)) as db:
        assert inspect(b.workspace,"show",trace_id)["integrity"]=="complete"
        db.execute("UPDATE events SET kind='command',payload=? WHERE kind='worker.enter' AND seq=(SELECT min(seq) FROM events WHERE kind='worker.enter')",
                   (json.dumps(dict(state="attempt",family="other",index=0,iteration=1)),))
        assert inspect(b.workspace,"show",trace_id)["integrity"]=="damaged"
        db.execute("UPDATE events SET payload=? WHERE kind='command'", ('{"unknown":"SECRET"}',))
        assert inspect(b.workspace,"show",trace_id)["domains"]["cli"]["state"]=="corrupt"


def test_hostile_fields_queue_journal_and_terminal(tmp_path,monkeypatch):
    import base64
    from types import SimpleNamespace
    from urllib.parse import quote
    from newcode.config import AppConfig
    from newcode.providers.deepseek import DeepSeekProvider
    from newcode.trace import TraceRecorder
    from newcode.trace.writer import Writer
    from test_trace_permissions import make_loop

    tokens = [f"sentinel{i:02d}/part+X" for i in range(12)]
    calls, frozen, journals = [], [], []
    def create(**options):
        calls.append(options)
        if len(calls)==1:
            delta = dict(tool_calls=[dict(index=0,id=tokens[5],function=dict(name=tokens[6],
                arguments=json.dumps({"path":tokens[7],"content":tokens[8],"nested":{"password":tokens[9]}})))],
                reasoning_content=tokens[4])
            return iter([dict(choices=[dict(delta=delta,finish_reason="tool_calls")],model=tokens[3])])
        raise RuntimeError(tokens[10])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    provider = DeepSeekProvider(AppConfig(model="deepseek-chat"),tokens[0],client)
    b, = authorize(tmp_path,monkeypatch,read_origins=["cli"])
    loop,_ = make_loop(b.workspace,[])
    loop.provider = provider
    original = Store.write
    def sample(self,batch):
        frozen.extend(map(repr,batch))
        def before(sql):
            if sql=="COMMIT":
                journals.extend(p.read_bytes() for p in b.database.parent.iterdir() if p.is_file())
        self.db.set_trace_callback(before)
        return original(self,batch)
    monkeypatch.setattr(Store,"write",sample)
    port = Writer().attach(b)
    rec = TraceRecorder(origin="cli",sink=port)
    with rec.capture(loop.session) as turn:
        events = list(loop.run(f"Authorization: {tokens[1]} Webhook Secret {tokens[2]} key {tokens[11]}",trace=turn))
    port.close()
    port.writer.thread.join(5)
    result = command(b,"show",turn.identity.trace_id.hex)
    assert len(calls)==2 and journals and frozen and events
    assert result["outcome"]=="provider_error" and result["usage"]["requests"]==2
    proposal, = [e for e in result["events"] if e["kind"]=="tool.proposed"]
    assert proposal["tool"]=="other" and set(proposal)=={
        "seq","utc_ns","kind","argument_count","origin","index","iteration","tool"}
    scan = repr([result,rec.health(),frozen]).encode()+b"".join(journals)+b.database.read_bytes()
    for token in tokens:
        assert all(needle not in scan for needle in (
            token.encode(), quote(token,safe="").encode(), base64.b64encode(token.encode())))
