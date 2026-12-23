from types import SimpleNamespace
from newcode.mcp.adapter import MCPToolAdapter
from newcode.trace import TraceRecorder, flows
from test_trace_loop import fields


def test_external_untrusted():
    calls = []
    def remote(*args):
        calls.append(1)
        return SimpleNamespace(error=None,content=["SECRET passed"],structured_content=None)
    tool = MCPToolAdapter(SimpleNamespace(call_tool_sync=remote),
                          SimpleNamespace(name="server",transport="stdio"),
                          SimpleNamespace(remote_name="scan", description="",input_schema={}))
    r = TraceRecorder()
    with flows.flow("hook", recorder=r):
        assert tool.run({"token":"SECRET"},None).ok
    assert calls == [1] and "SECRET" not in repr(r.history)
    assert [x["state"] for x in fields(r.history[0],"boundary")] == ["mcp_attempt","mcp_return"]
