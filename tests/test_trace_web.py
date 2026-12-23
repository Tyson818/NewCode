from contextlib import closing
import sqlite3

from newcode.application import ApplicationService
from newcode.trace import flows
from newcode.trace.policy import load_binding
from newcode.session import ChatSession
from test_trace_scope import authorize
from test_trace_loop import capture_reply
from test_trace_store import rows


def test_web_sources_and_minimal_delivery(tmp_path, monkeypatch):
    cli, = authorize(tmp_path, monkeypatch, origins=["cli","web","webhook"])
    app = ApplicationService()
    web = app.local_trace(cli.workspace, domain="web")
    webhook = app.local_trace(cli.workspace, domain="webhook")
    capture_reply(cli.workspace, web, ChatSession())
    with flows.flow("webhook", recorder=webhook) as t:
        flows.emit(t, "boundary", state="accepted")
        flows.emit(t, "boundary", state="timeout")
    app.close()
    assert not cli.database.exists()
    for domain in ["web","webhook"]:
        binding = load_binding(cli.workspace,domain=domain)
        assert rows(binding,"SELECT origin FROM scopes") == [(domain,)]
        assert rows(binding,"SELECT integrity FROM traces") == [("complete",)]
        assert ("input.accepted",) in rows(binding,"select kind from events") if domain == "web" else (
            ("input.accepted",) not in rows(binding,"select kind from events"))


def test_actual_webhook_and_mixed_session(tmp_path, monkeypatch):
    import json
    import time
    from newcode.trace.policy import workspace_key
    from test_webhook import _TextProvider, _client, _post
    initial, = authorize(tmp_path, monkeypatch, origins=["cli","web","webhook"])
    provider = _TextProvider()
    client, app, application = _client(monkeypatch, tmp_path, provider)
    workspace = application.components["tool_context"].workspace_root
    policy = initial.root / "policy.json"
    config = json.loads(policy.read_text())
    config["bindings"][0]["key"] = workspace_key(workspace)
    policy.write_text(json.dumps(config))
    with client:
        def submit(key):
            assert app.state.runtime.submit(key, "private")
            deadline = time.monotonic() + 5
            while app.state.runtime.is_busy and time.monotonic() < deadline:
                time.sleep(0.01)
            assert not app.state.runtime.is_busy
        submit("first")
        assert _post(client, app).status_code == 200
        assert _post(client, app).status_code == 200
        submit("mixed")
    assert provider.calls == 3
    web = load_binding(workspace, domain="web")
    hook = load_binding(workspace, domain="webhook")
    assert rows(web,"select outcome from traces") == [("final_answer",)]
    assert rows(hook,"select kind from events order by seq") == [
        (k,) for k in ("trace.open","flow.begin","boundary","boundary","flow.end","trace.seal")]
    assert b"private" not in web.database.read_bytes()
