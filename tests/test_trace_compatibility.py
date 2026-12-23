from newcode.trace import TraceRecorder
from test_trace_performance import CASES, replay
from newcode.trace.usage import totals


def test_same_requests_tool_calls_and_exposed_events(tmp_path):
    for case in CASES:
        rec = TraceRecorder()
        assert replay(tmp_path,case,None)[1] == replay(tmp_path,case,rec)[1]
        report, = rec.history
        assert report.capture_completeness=="complete"
        assert totals(report.events)["reported"]["total"]=={"direct":12,"serial":36,"parallel":24}[case]


def test_manual_compaction_and_interrupt(tmp_path):
    import pytest
    from newcode.cli import _command_runtime
    from newcode.session import ChatSession
    from newcode.context.manager import ContextManager
    from newcode.providers.base import TextDelta
    from test_cli_context import _summary

    class Provider:
        def stream_chat(self, messages, tools, allow_tool_calls):
            assert tools==[] and not allow_tool_calls
            calls.append(messages)
            if action == "interrupt":
                raise KeyboardInterrupt
            yield TextDelta(_summary() if action=="success" else "malformed")

    for action in ("success","failure","interrupt"):
        results = []
        for r in (None, TraceRecorder()):
            calls = []
            session = ChatSession()
            for i in range(6):
                session.add_user_message("x"*5000+str(i))
            manager = ContextManager(session,tmp_path)
            command = _command_runtime(None,manager,session,None,None,None,None,"",Provider(),recorder=r)
            if action == "interrupt":
                with pytest.raises(KeyboardInterrupt):
                    command.manual_compact()
            else:
                assert command.manual_compact()==("compacted" if action=="success" else "failed")
            assert len(calls)==1
            results.append((calls,session.messages,manager.consecutive_failures))
        assert results[0]==results[1]
        report, = r.history
        assert report.capture_completeness=="complete"
        assert report.events[1].fields["purpose"]=="compact_manual"
        assert report.events[-2].fields["state"]==("interrupted" if action=="interrupt" else "returned")
        assert not any(e.kind=="agent.terminal" for e in report.events)


def test_async_hook_identity_and_denial(tmp_path):
    from test_hooks_actions import _gateway, _rule, _do_context, _wait_for
    from newcode.hooks.actions import HookActionRunner
    from newcode.hooks import HookActionType
    from newcode.permissions.types import PermissionMode
    from newcode.trace import flows
    from test_trace_loop import fields

    for mode,expected in ((PermissionMode.STRICT,0),(PermissionMode.TRUSTED,1)):
        gateway, tool, confirmer = _gateway(tmp_path, mode)
        runner = HookActionRunner(shell_gateway=gateway)
        rule = _rule(kind=HookActionType.SHELL,arguments={"command":"git status","timeout_seconds":1},
                     async_requested=True)
        rec = TraceRecorder()
        try:
            with flows.flow("skill", recorder=rec) as parent:
                assert runner.submit(rule,_do_context(),0)
            assert _wait_for(lambda: len(rec.history)==2)
        finally:
            runner.shutdown()
        child, = [r for r in rec.history if fields(r,"relation")]
        assert fields(child,"relation")[0]["parent"]==parent.identity.trace_id.hex
        assert len(fields(child,"tool.enter"))==tool.calls==expected
        assert confirmer.calls==0 and child.capture_completeness=="complete"
        assert "secret output" not in repr(rec.history)


def test_team_guards_on_worker_thread(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace
    from contextlib import nullcontext
    from newcode.teams.member import _MemberTool
    from newcode.permissions.types import PermissionDecisionValue
    from newcode.tools.types import ToolFailure
    from newcode.trace import flows
    from test_trace_loop import fields
    import pytest
    calls = []
    rec = TraceRecorder()
    runner = SimpleNamespace(_policy_lock=nullcontext(), scope=SimpleNamespace(team_id="t"),
             store=SimpleNamespace(lock=lambda _:nullcontext()),_check_budget=lambda:None,
             _member_locked=lambda:(None,None,None),_allowed_locked=lambda *a:{"read_file"},
             check_parent_permissions=lambda *a:None,tool_context=None,
             permission=SimpleNamespace(check=lambda *a:SimpleNamespace(decision=PermissionDecisionValue.DENY)))
    inner = SimpleNamespace(spec=SimpleNamespace(name="read_file"),run=lambda *a:calls.append(1))
    with flows.flow("team",recorder=rec):
        tool = _MemberTool(runner,inner)
        with ThreadPoolExecutor(1) as pool, pytest.raises(ToolFailure):
            pool.submit(tool.run,{},None).result()
    assert not calls
    assert [e["state"] for e in fields(rec.history[0],"boundary")]==["guard","denied"]


def test_command_failures_and_worktree_without_launch(tmp_path, monkeypatch):
    import subprocess
    from newcode.tools.command_tool import RunCommandTool
    from newcode.tools.types import ToolCall, ToolContext
    from newcode.providers.base import ToolCallEvent, TextDelta
    from test_trace_permissions import make_loop, run, fields
    from newcode.tools import command_tool

    for state, error in (("not_started",None),("timeout",subprocess.TimeoutExpired("pytest",1)),
                         ("launch_failed",OSError("SECRET"))):
        launches = []
        def invoke(*args,**kwargs):
            launches.append(args)
            raise error
        call = ToolCall("test","run_command",{"command":"pytest"})
        loop, _ = make_loop(tmp_path,[[ToolCallEvent([call])],[TextDelta("done")]],RunCommandTool(),allow=True)
        if error is None:
            loop.tool_context = ToolContext(tmp_path, worktree_task_id="work")
        with monkeypatch.context() as patch:
            patch.setattr(command_tool.subprocess,"run",invoke)
            _,report = run(loop)
        assert len(launches)==int(error is not None)
        assert [e["state"] for e in fields(report,"command")]==(["attempt"] if error else [])+[state]
        assert all("exit_code" not in e for e in fields(report,"command"))


def test_costs_gaps_and_clock_domains():
    from types import SimpleNamespace
    from newcode.trace.usage import totals, cost, intervals, Accumulator
    from newcode.trace.policy import _prices
    prices = _prices([dict(model="deepseek-chat",from_ns=1,until_ns=9,version=1,currency="USD",
                          rates=dict(input="1",output="2"))])
    sample = Accumulator()
    sample.update(dict(prompt_tokens=100,completion_tokens=20))
    sample.update(dict(total_tokens=120))
    values = sample.result()
    assert not cost(values,"deepseek-chat",prices,9)
    assert not cost(values,"deepseek-chat",prices*2,3)
    assert not cost(values,"other",prices,3)
    values.update(cost(values,"deepseek-chat",prices,3))
    def event(kind, request, tick, **kwargs):
        return SimpleNamespace(kind="request."+kind,monotonic_ns=tick,utc_ns=100-tick,
                               fields=dict(request=request,**kwargs))
    rows = [event("begin",1,0),event("end",1,80,**values),
            event("begin",2,20),event("end",2,100,quality="missing")]
    summary = totals(rows*2)
    assert summary["reported"]["total"]==120 and summary["total_missing"]==1
    assert summary["cost_missing"]==1 and summary["estimates"]=={"USD":"0.00014"}
    assert intervals(rows)["request.end"]==dict(work_ns=160,union_ns=100)
    assert not intervals(rows[:1])
    assert not intervals([rows[2],event("end",2,0,quality="missing")])
    values["currency"]="EUR"
    extra = [event("begin",3,50),event("end",3,90,**values)]
    assert totals(rows+extra)["estimates"]=={"EUR":"0.00014","USD":"0.00014"}


def test_file_io_and_interleaving(tmp_path,monkeypatch):
    from pathlib import Path
    from newcode.tools.file_tools import WriteFileTool,ReplaceInFileTool
    from newcode.providers.base import ToolCallEvent,TextDelta
    from newcode.tools.types import ToolCall
    from test_trace_permissions import make_loop,fields

    path = tmp_path/"file.py"
    read,write = Path.read_text,Path.write_text
    for mode in ("blind","mixed","partial","miss","many","oversize","restricted"):
        if mode=="restricted":
            path = tmp_path/"private.txt"
        states = []
        for recorder in (None,TraceRecorder()):
            write(path,"old old" if mode=="many" else "user" if mode=="miss" else "old")
            counts = []
            def check_read(p,*a,**kw):
                if p==path:
                    counts.append("read")
                return read(p,*a,**kw)
            def check_write(p,body,*a,**kw):
                if p==path:
                    counts.append("write")
                    if mode=="mixed":
                        write(p,"other process")
                    if mode=="partial":
                        write(p,body[:1])
                        raise OSError("SECRET")
                return write(p,body,*a,**kw)
            if mode in ("blind","oversize","restricted"):
                tool = WriteFileTool()
                args = dict(path=path.name,content="x"*32769 if mode=="oversize" else "new")
            else:
                tool = ReplaceInFileTool()
                args = dict(path=path.name,old_text="old",new_text="new")
            loop,_ = make_loop(tmp_path,[[ToolCallEvent([ToolCall("x",tool.spec.name,args)])],
                               [TextDelta("done")]],tool,allow=True)
            with monkeypatch.context() as patch:
                patch.setattr(Path,"read_text",check_read)
                patch.setattr(Path,"write_text",check_write)
                if recorder:
                    with recorder.capture(loop.session) as turn:
                        events = list(loop.run("edit",trace=turn))
                else:
                    events = list(loop.run("edit"))
            states.append((events,counts,read(path)))
        assert states[0]==states[1]
        observed = fields(recorder.history[0],"file.write")
        if mode in ("miss","many"):
            assert not observed and counts==["read"]
        elif mode=="partial":
            assert observed[-1]["state"]=="possible_partial" and read(path)=="n"
        elif mode=="mixed":
            assert observed[-1]["state"]=="direct_tool" and counts==["read","write"]
        else:
            assert counts==["write"]
            if mode=="restricted":
                assert "target" not in observed[-1] and "after" not in observed[-1]
            elif mode=="oversize":
                assert observed[-1]["after_missing"]=="oversize"
            else:
                assert observed[-1]["before_missing"]=="blind_write"


def test_sdk_failure_and_close_without_drain():
    from types import SimpleNamespace
    import pytest
    from newcode.config import AppConfig
    from newcode.providers.base import ProviderError
    from newcode.providers.deepseek import DeepSeekProvider
    from newcode.trace import flows
    from test_trace_loop import fields
    for failure in ("create","midstream","stop","normal"):
        results = []
        for rec in (None, TraceRecorder()):
            actions = []
            class Stream:
                def __iter__(self):
                    actions.append("first")
                    yield dict(choices=[dict(delta={"content":"first"})],usage=dict(prompt_tokens=0))
                    actions.append("second")
                    if failure=="midstream":
                        raise RuntimeError("SECRET")
                    yield dict(choices=[],usage=dict(prompt_tokens=0,completion_tokens=2,total_tokens=2))
                def close(self):
                    actions.append("close")

            def create(**kwargs):
                actions.append(kwargs)
                if failure=="create":
                    raise RuntimeError("SECRET")
                return Stream()

            client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
            provider = DeepSeekProvider(AppConfig(model="deepseek-chat"),"offline",client)
            with flows.flow("compact_manual",recorder=rec):
                stream = provider.stream_chat([])
                assert actions==[]
                if failure in ("create","midstream"):
                    with pytest.raises(ProviderError):
                        list(stream)
                elif failure=="stop":
                    next(stream)
                    stream.close()
                else:
                    list(stream)
            results.append(actions)
        assert results[0]==results[1]
        assert actions.count("close")==int(failure!="create")
        assert actions.count("second")==int(failure in ("normal","midstream"))
        assert len([a for a in actions if isinstance(a,dict)])==1
        end, = fields(rec.history[0],"request.end")
        assert end["state"]=={"create":"failed","midstream":"failed","stop":"interrupted","normal":"ok"}[failure]
        assert ("first_ns" in end)==(failure!="create")
        assert end.get("input")== (None if failure=="create" else 0)
        assert end.get("total")== (2 if failure=="normal" else None)
        assert "SECRET" not in repr(rec.history)
