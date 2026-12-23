import json
from pathlib import Path
import subprocess
import sys


def test_real_cli_and_offline_query(tmp_path):
    def run(*args):
        result = subprocess.run([sys.executable,"-B",str(Path(__file__).with_name("trace_demo.py")),
                                 "--scripted",*args],cwd=tmp_path,capture_output=True,timeout=60)
        assert result.returncode==0, result.stderr
        lines = result.stdout.splitlines()
        return {name:[json.loads(line[len(name)+1:]) for line in lines if line.startswith(name+b" ")]
                for name in (b"FACTS",b"DB",b"QUERY")}
    on,off = run(),run("--off")
    assert on[b"FACTS"]==off[b"FACTS"]==[dict(requests=8,commands=[False,True],
          confirms=["o","o","o","n"],reads=[True],denied=False,fixed=True,code=0)]
    rows, = on[b"DB"]
    assert rows[0][1]==rows[1][1] and len({row[1] for row in rows})==3
    assert all(row[3]=="complete" for row in rows)
    status, recent, first, second, denied, cancelled = on[b"QUERY"]
    assert status["domains"]["cli"]["visible"]=={"complete":4}
    assert [r["trace_id"] for r in recent["traces"]]==[row[0] for row in rows[::-1]]
    assert first["usage"]["reported"]["total"]==36 and first["usage"]["cost_missing"]==3
    assert len(second["related_latest"])==2 and first["observed_tool_entries"]==2
    assert [e["verification"] for turn in (first,second) for e in turn["events"] if "verification" in e]==[
        "reported_fail","reported_pass"]
    assert any(e.get("state")=="direct_tool" for e in first["events"])
    assert denied["observed_tool_entries"]==0 and denied["outcome"]=="final_answer"
    assert any(e.get("cause")=="user_denied" for e in denied["events"])
    assert cancelled["observed_tool_entries"]==1 and cancelled["outcome"]=="user_cancelled"


def test_webhook_timeout_and_late_finish(monkeypatch,tmp_path):
    from threading import Event
    import time
    from test_webhook import _client, _post, _TextProvider
    from test_trace_scope import authorize
    from newcode.trace.policy import workspace_key, load_binding
    from test_trace_store import rows

    monkeypatch.setattr("newcode.web.webhook.EXECUTION_TIMEOUT_SECONDS",0.2)
    initial, = authorize(tmp_path,monkeypatch,origins=["cli","webhook"])
    release = Event()
    provider = _TextProvider(release=release)
    client, app, service = _client(monkeypatch,tmp_path,provider)
    root = service.components["tool_context"].workspace_root
    path = initial.root/"policy.json"
    data = json.loads(path.read_text())
    data["bindings"][0]["key"] = workspace_key(root)
    path.write_text(json.dumps(data))
    with client:
        try:
            assert _post(client,app).status_code==504
            assert _post(client,app,key="busy").status_code==409
            assert provider.calls==1
        finally:
            release.set()
        deadline = time.monotonic()+4
        while app.state.runtime.is_busy and time.monotonic()<deadline:
            time.sleep(0.01)
        assert not app.state.runtime.is_busy
    hook = load_binding(root,domain="webhook")
    assert rows(hook,"select integrity from traces")==[("complete",)]
    states = [json.loads(x)["state"] for x, in rows(hook,"select payload from events where kind='boundary' order by seq")]
    assert states==["accepted","timeout","error"]
    assert not initial.database.exists() and b"hello" not in hook.database.read_bytes()


def test_real_child_cache_and_late_collection(tmp_path):
    from newcode.trace import flows,TraceRecorder
    from newcode.providers.base import ToolCallEvent,TextDelta
    from newcode.tools.types import ToolCall
    from newcode.tools.registry import ToolRegistry
    from test_subagents_runner import FakeTool,FakeProvider,setup_runner,make_definition,DefinitionTask
    from test_trace_loop import fields
    (tmp_path/"cache.txt").write_text("input")
    read = FakeTool("read_file")
    registry = ToolRegistry()
    registry.register(read)
    provider = FakeProvider([[ToolCallEvent([ToolCall("same","read_file",dict(path="cache.txt"))])],
                             [ToolCallEvent([ToolCall("same","read_file",dict(path="cache.txt"))])],
                             [TextDelta("done")]])
    manager,scope,_,_runner = setup_runner(tmp_path,provider,registry)
    rec = TraceRecorder()
    try:
        with flows.flow("skill",recorder=rec) as first:
            task = manager.start(scope,"read twice",payload=DefinitionTask(make_definition()))
        with flows.flow("skill",recorder=rec) as second:
            outcome = manager.wait(scope,task.task_id,4)
            assert outcome.result.summary=="done"
    finally:
        manager.shutdown()
    assert read.calls==1
    child, = [r for r in rec.history if fields(r,"relation")]
    assert child.capture_completeness=="complete"
    relation, = fields(child,"relation")
    assert relation["parent"]==first.identity.trace_id.hex
    assert relation["parent"]!=second.identity.trace_id.hex
    states = [e["state"] for e in fields(child,"boundary")]
    assert states.count("inner_enter")==1 and states.count("cache")==1
    assert len(fields(child,"tool.enter"))==2


def test_dirty_and_untracked_baseline(tmp_path,monkeypatch):
    from uuid import uuid4
    from newcode.trace import TraceRecorder
    from newcode.trace.evidence import snapshot
    from newcode.providers.base import TextDelta
    from test_trace_permissions import make_loop,fields
    def git(*args):
        return subprocess.check_output(["git","-c","core.autocrlf=false",*args],cwd=tmp_path)
    git("init","-q")
    tracked = tmp_path/"tracked.py"
    tracked.write_text("base")
    git("add","--","tracked.py")
    tracked.write_text("user")
    untracked = tmp_path/"new.py"
    untracked.write_text("untracked")
    status = git("status","--porcelain")
    assert b"AM tracked.py" in status and b"?? new.py" in status
    rec = TraceRecorder()
    loop,_ = make_loop(tmp_path,[[TextDelta("done")]])
    with rec.capture(loop.session) as turn:
        stream = loop.run("inspect",trace=turn)
        next(stream)
        subprocess.run([sys.executable,"-I","-B","-c",
            "from pathlib import Path; Path('tracked.py').write_text('other')"],cwd=tmp_path,check=True)
        assert tracked.read_text()=="other"
        with monkeypatch.context() as patch:
            def unexpected(*a,**kw):
                raise AssertionError
            patch.setattr(subprocess,"Popen",unexpected)
            patch.setattr(Path,"open",unexpected)
            for baseline,source,change in (("dirty","pre_existing","modify"),
                                           ("untracked","pre_existing","create"),
                                           ("dirty","mixed","modify")):
                snapshot(turn,1,0,baseline=baseline,change=change,source=source,reference=uuid4())
        list(stream)
    facts = fields(rec.history[0],"snapshot")
    assert [(f["baseline"],f["attribution"]) for f in facts]==[
        ("dirty","pre_existing"),("untracked","pre_existing"),("dirty","mixed")]
    assert not fields(rec.history[0],"file.write") and untracked.read_text()=="untracked"


def test_web_backpressure_does_not_cancel_turn(tmp_path,monkeypatch):
    from threading import Event
    import time
    from test_webhook import _client, _TextProvider
    from test_trace_scope import authorize
    from newcode.trace.policy import workspace_key
    from newcode.trace.writer import Writer

    initial, = authorize(tmp_path,monkeypatch,origins=["cli","web"])
    entered,release = Event(),Event()
    provider = _TextProvider(started=entered,release=release)
    client, app, service = _client(monkeypatch,tmp_path,provider)
    space = service.components["tool_context"].workspace_root
    path = initial.root/"policy.json"
    policy = json.loads(path.read_text())
    policy["bindings"][0]["key"] = workspace_key(space)
    path.write_text(json.dumps(policy))
    blocked = Event()
    class Stalled(Writer):
        def _write(self,port,batch):
            assert blocked.wait(6)
            super()._write(port,batch)
    writer = Stalled(capacity=3,reserve=1)
    monkeypatch.setattr("newcode.trace.writer.open_sink",writer.attach)
    with client:
        runtime = app.state.runtime
        try:
            assert runtime.submit("one","hello") and entered.wait(3)
            assert not runtime.submit("busy","hello")
            assert not runtime._active_cancel.is_set()
            release.set()
            deadline = time.monotonic()+3
            while runtime.is_busy and time.monotonic()<deadline:
                time.sleep(0.01)
            assert not runtime.is_busy and provider.calls==1
            assert service.components["session"].messages[-1].content=="fake answer"
            assert service.components["trace_health_web"]()["dropped"]>0
            assert not initial.database.exists()
        finally:
            release.set()
            blocked.set()
    writer.thread.join(4)
    assert not writer.thread.is_alive()


def test_shared_wake_is_not_second_execution():
    from types import SimpleNamespace
    from newcode.trace import TraceRecorder,flows
    from newcode.teams.runtime import TeamAttachment
    from test_trace_loop import fields

    rec, foreign = TraceRecorder(),TraceRecorder()
    with flows.flow("team",recorder=rec):
        ticket = flows.dispatch("team")
    callbacks = []
    runner = SimpleNamespace(trace_ticket=ticket,wake=lambda callback:callback())
    backend = SimpleNamespace(wake=lambda:callbacks.append(1))
    attachment = SimpleNamespace(_handles={"a":(runner,backend)})
    for owner in (rec,foreign):
        with flows.flow("team",recorder=owner):
            TeamAttachment._wake(attachment,"a")
        report = owner.history[-1]
        assert not fields(report,"request.begin")
        boundary, = fields(report,"boundary")
        if owner is rec:
            assert boundary==dict(state="shared",link=ticket.link)
        else:
            assert boundary==dict(state="unbound")
    assert callbacks==[1,1]
