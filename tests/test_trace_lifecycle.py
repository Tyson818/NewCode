from io import StringIO
import json
import sys
from threading import enumerate as threads

import pytest

from newcode.application import ApplicationService
from newcode.cli import run_conversation
from newcode.providers.base import TextDelta
from newcode.session import ChatSession
from newcode.tools.types import ToolContext
from test_trace_loop import Provider
from test_trace_scope import authorize
from test_trace_store import rows


def cli(root, **options):
    app = ApplicationService()
    session = ChatSession()
    provider = Provider([[TextDelta("reply")]])
    inputs = iter(["SECRET", "/exit"])
    output, error = StringIO(), StringIO()
    result = run_conversation(provider, session, tool_context=ToolContext(root),
                              application_service=app, input_func=lambda _: next(inputs),
                              output=output, error_output=error, **options)
    assert result == 0 and len(provider.requests) == provider.closed == 1
    assert "reply" in output.getvalue()
    app.close()
    app.close()
    return app, (provider.requests, session.messages, output.getvalue()), error.getvalue()


def test_cli_off_on(tmp_path, monkeypatch):
    a, = authorize(tmp_path, monkeypatch)
    path = a.root / "policy.json"
    config = json.loads(path.read_text())
    config["trace_enabled"] = False
    path.write_text(json.dumps(config))
    app, before, _ = cli(a.workspace)
    assert not app.owns_resource("trace") and not a.database.parent.exists()
    config["trace_enabled"] = True
    path.write_text(json.dumps(config))
    app, after, _ = cli(a.workspace)
    assert before == after and app.is_closed("trace")
    assert rows(a, "select integrity,outcome from traces") == [("complete", "final_answer")]
    assert rows(a, "select kind from events order by seq desc limit 2") == [("trace.seal",), ("checkpoint",)]
    assert not any(t.name == "newcode-trace" for t in threads())


@pytest.mark.parametrize("mode", ["web", "unbound", "invalid", "project", "unsafe", "startup", "no_sqlite"])
def test_disable_and_degrade(tmp_path, monkeypatch, mode):
    a, = authorize(tmp_path, monkeypatch)
    path = a.root / "policy.json"
    args = {}
    if mode == "web":
        args["permission_manager_provider"] = lambda: None
    if mode == "unbound":
        (a.workspace / ".git").mkdir()
    if mode == "project":
        (a.workspace / "policy.json").write_bytes(path.read_bytes())
        path.unlink()
    if mode == "invalid":
        path.write_text("{SECRET")
    if mode == "unsafe":
        monkeypatch.setattr("newcode.trace.policy.verify_private", lambda p: 1 / 0)
    if mode == "startup":
        monkeypatch.setattr("newcode.trace.writer.open_sink", lambda binding: 1 / 0)
    if mode == "no_sqlite":
        monkeypatch.setitem(sys.modules, "sqlite3", None)
    app, _, error = cli(a.workspace, **args)
    assert "SECRET" not in error
    if mode == "no_sqlite":
        assert app.components["trace_health"]()["code"] == "unavailable"
    else:
        assert not app.owns_resource("trace")
    assert not a.database.parent.exists()
    assert not any(t.name == "newcode-trace" for t in threads())
