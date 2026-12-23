from newcode.tools.file_tools import WriteFileTool, ReplaceInFileTool
from newcode.tools.types import ToolCall
from newcode.providers.base import TextDelta, ToolCallEvent
from test_trace_permissions import make_loop, run, fields


def test_write_then_replace(tmp_path):
    path = tmp_path / "before.txt"
    path.write_text("existing")
    batches = [[ToolCallEvent([ToolCall("a","write_file",dict(path=path.name,content="hello"))])],
               [ToolCallEvent([ToolCall("b","replace_in_file",dict(path=path.name,old_text="hello",new_text="world"))])],
               [TextDelta("done")]]
    loop, _ = make_loop(tmp_path, batches, WriteFileTool(), ReplaceInFileTool(), allow=True)
    _, report = run(loop)
    assert path.read_text() == "world"
    a,b,c,d = fields(report,"file.write")
    assert "before" not in a and b["after"] == c["before"] != d["after"]
    assert b["target"] == d["target"] and d["state"] == "direct_tool"
    assert path.name not in repr(report) and "hello" not in repr(report)
    assert report.capture_completeness == "complete"


def test_host_snapshot_requires_exclusive_evidence(tmp_path):
    from uuid import uuid4
    from newcode.trace import TraceRecorder
    from newcode.trace.evidence import snapshot
    loop,_ = make_loop(tmp_path, [[TextDelta("ok")]])
    r = TraceRecorder()
    with r.capture(loop.session) as turn:
        stream = loop.run("check", trace=turn)
        next(stream)
        for flag in (False,True):
            snapshot(turn,1,0,baseline="dirty",change="modify",source="command_isolated",
                     exclusive=flag,complete=True, reference=uuid4())
        list(stream)
    assert [f["attribution"] for f in fields(r.history[0],"snapshot")] == ["unknown","command_isolated"]
