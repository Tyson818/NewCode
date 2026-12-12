from types import SimpleNamespace
import json
import hashlib
import os
from pathlib import Path

import pytest

from fastapi.testclient import TestClient

from newcode.application import ApplicationService
from newcode.permissions.types import PermissionMode
from newcode.session import ChatSession
from newcode.web.app import create_web_app


def _application():
    return ApplicationService(
        provider=object(), session=ChatSession(session_id="session-1"), registry=object(),
        tool_context=SimpleNamespace(workspace_root="/tmp", sensitive_values=()),
        config=SimpleNamespace(permission_mode=PermissionMode.DEFAULT),
        permission_rules=object(), session_archive=object(), memory_service=object(),
        mcp_status_summary="MCP unavailable", subagent_provider_factory=None,
    )


def test_auth_origin_protocol_and_ordinary_turn_use_shared_conversation(monkeypatch):
    from newcode.agent.events import AgentFinalAnswer, AgentTextDelta
    import newcode.cli

    received = []
    def fake_run(_provider, _session, **kwargs):
        input_func = kwargs["input_func"]
        sink = kwargs["agent_event_sink"]
        while True:
            try:
                text = input_func("ignored")
            except EOFError:
                return 0
            received.append(text)
            sink(AgentTextDelta("hello "))
            sink(AgentFinalAnswer("hello world"))
    monkeypatch.setattr(newcode.cli, "run_conversation", fake_run)
    app = create_web_app(_application(), port=8765, access_token="t" * 48)
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as denied:
            denied.send_json({"type": "auth", "token": "x" * 48})
            assert denied.receive_json()["payload"]["code"] == "web_auth_required"

        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
            websocket.send_json({"type": "auth", "token": "t" * 48})
            assert websocket.receive_json()["type"] == "connection.ready"
            assert websocket.receive_json()["type"] == "session.snapshot"
            websocket.send_json({"type": "turn.submit", "request_id": "bad", "text": "do work", "workspace_root": "C:/"})
            rejected = websocket.receive_json()
            assert rejected["type"] == "server.error" and rejected["payload"]["code"] == "web_message_invalid"
            assert received == []
            websocket.send_json({"type": "turn.submit", "request_id": "r1", "text": "do work"})
            events = [websocket.receive_json() for _ in range(4)]
            assert [event["type"] for event in events] == ["turn.accepted", "message.user", "assistant.delta", "assistant.final"]
            assert received == ["do work"]


def test_long_streamed_answer_is_chunked_without_losing_text(monkeypatch):
    from newcode.agent.events import AgentFinalAnswer, AgentTextDelta
    import newcode.cli

    answer = "长回复。" * 6_000
    def fake_run(_provider, _session, **kwargs):
        try:
            kwargs["input_func"]("ignored")
        except EOFError:
            return 0
        sink = kwargs["agent_event_sink"]
        sink(AgentTextDelta(answer))
        sink(AgentFinalAnswer(answer))
        try:
            kwargs["input_func"]("ignored")
        except EOFError:
            return 0

    monkeypatch.setattr(newcode.cli, "run_conversation", fake_run)
    app = create_web_app(_application(), port=8765, access_token="t" * 48)
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
            websocket.send_json({"type": "auth", "token": "t" * 48})
            websocket.receive_json()
            websocket.receive_json()
            websocket.send_json({"type": "turn.submit", "request_id": "long-1", "text": "回答"})
            events = []
            while not any(event["type"] == "assistant.final" for event in events):
                events.append(websocket.receive_json())

    deltas = [event["payload"]["text"] for event in events if event["type"] == "assistant.delta"]
    assert "".join(deltas) == answer
    assert all(len(event["payload"]["text"]) <= 1_200 for event in events if event["type"] == "assistant.delta")
    assert all(len(json.dumps(event, ensure_ascii=False).encode("utf-8")) <= 16 * 1024 for event in events)
    assert events[-1]["type"] == "assistant.final"
    assert events[-1]["payload"]["content"] == ""


def test_origin_rejection_and_missing_frontend_are_explicit(monkeypatch, tmp_path):
    import newcode.cli
    import newcode.web.app as web_app_module
    from starlette.websockets import WebSocketDisconnect
    def fake_run(_provider, _session, **kwargs):
        while True:
            try:
                kwargs["input_func"]("ignored")
            except EOFError:
                return 0
    monkeypatch.setattr(newcode.cli, "run_conversation", fake_run)
    monkeypatch.setattr(web_app_module, "_FRONTEND_DIST", tmp_path / "not-built")
    app = create_web_app(_application(), port=8765, access_token="t" * 48)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        response = client.get("/", headers={"Host": "127.0.0.1:8765", "Origin": "http://evil.example"})
        assert response.status_code == 403
        no_frontend = client.get("/", headers={"Host": "127.0.0.1:8765"})
        assert no_frontend.status_code == 503
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws?token=" + "t" * 48,
                                          headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}):
                pass


def test_built_frontend_is_served_without_shadowing_api_or_websocket(tmp_path, monkeypatch):
    import newcode.web.app as web_app_module
    import newcode.cli

    def fake_run(_provider, _session, **kwargs):
        while True:
            try:
                kwargs["input_func"]("ignored")
            except EOFError:
                return 0

    monkeypatch.setattr(newcode.cli, "run_conversation", fake_run)
    project = tmp_path / "project"
    dist = project / "web-ui" / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("<main>NewCode built UI</main>", encoding="utf-8")
    (project / "outside.txt").write_text("not for static hosting", encoding="utf-8")
    monkeypatch.setattr(web_app_module, "_PROJECT_ROOT", project)
    monkeypatch.setattr(web_app_module, "_FRONTEND_DIST", dist)

    app = create_web_app(_application(), port=8765, access_token="t" * 48)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        page = client.get("/", headers={"Host": "127.0.0.1:8765"})
        assert page.status_code == 200
        assert "NewCode built UI" in page.text
        health = client.get("/health", headers={"Host": "127.0.0.1:8765"})
        assert health.json() == {"status": "ok"}
        assert client.get("/ws", headers={"Host": "127.0.0.1:8765"}).status_code == 426
        assert client.get("/outside.txt", headers={"Host": "127.0.0.1:8765"}).status_code == 404
        assert client.get("/../outside.txt", headers={"Host": "127.0.0.1:8765"}).status_code == 404


def test_static_mount_rejects_symlink_escape(tmp_path, monkeypatch):
    import newcode.web.app as web_app_module
    import newcode.cli

    def fake_run(_provider, _session, **kwargs):
        while True:
            try:
                kwargs["input_func"]("ignored")
            except EOFError:
                return 0

    monkeypatch.setattr(newcode.cli, "run_conversation", fake_run)
    project = tmp_path / "project"
    dist = project / "web-ui" / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("ui", encoding="utf-8")
    outside = project / "outside.txt"
    outside.write_text("private", encoding="utf-8")
    try:
        os.symlink(outside, dist / "escape.txt")
    except (OSError, NotImplementedError):
        pytest.skip("当前 Windows 环境未授予创建真实符号链接的权限")
    monkeypatch.setattr(web_app_module, "_PROJECT_ROOT", project)
    monkeypatch.setattr(web_app_module, "_FRONTEND_DIST", dist)
    app = create_web_app(_application(), port=8765, access_token="t" * 48)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        response = client.get("/escape.txt", headers={"Host": "127.0.0.1:8765"})
        assert response.status_code == 404


def test_existing_but_empty_dist_keeps_explicit_missing_build_response(tmp_path, monkeypatch):
    import newcode.cli
    import newcode.web.app as web_app_module

    def fake_run(_provider, _session, **kwargs):
        while True:
            try:
                kwargs["input_func"]("ignored")
            except EOFError:
                return 0

    monkeypatch.setattr(newcode.cli, "run_conversation", fake_run)
    project = tmp_path / "project"
    dist = project / "web-ui" / "dist"
    dist.mkdir(parents=True)
    monkeypatch.setattr(web_app_module, "_PROJECT_ROOT", project)
    monkeypatch.setattr(web_app_module, "_FRONTEND_DIST", dist)
    app = create_web_app(_application(), port=8765, access_token="t" * 48)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        response = client.get("/", headers={"Host": "127.0.0.1:8765"})
        assert response.status_code == 503
        assert response.json() == {"code": "web_frontend_unavailable"}


def test_real_vite_build_is_served_by_production_app_if_present(monkeypatch):
    import re
    import newcode.cli
    import newcode.web.app as web_app_module

    dist = web_app_module._FRONTEND_DIST
    if not (dist / "index.html").is_file():
        pytest.skip("需先在 web-ui 执行 npm run build 才能检查实际 dist")

    def fake_run(_provider, _session, **kwargs):
        while True:
            try:
                kwargs["input_func"]("ignored")
            except EOFError:
                return 0

    monkeypatch.setattr(newcode.cli, "run_conversation", fake_run)
    app = create_web_app(_application(), port=8765, access_token="t" * 48)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        response = client.get("/", headers={"Host": "127.0.0.1:8765"})
        assert response.status_code == 200
        assert "NewCode 网页助手" in response.text
        assets = re.findall(r'(?:src|href)="(/assets/[^" ]+)"', response.text)
        assert assets
        for asset in assets:
            served = client.get(asset, headers={"Host": "127.0.0.1:8765"})
            assert served.status_code == 200
            assert len(served.content) > 0


def test_dev_origin_is_exact_and_does_not_allow_localhost_alias(monkeypatch):
    import newcode.cli

    def fake_run(_provider, _session, **kwargs):
        while True:
            try:
                kwargs["input_func"]("ignored")
            except EOFError:
                return 0

    monkeypatch.setattr(newcode.cli, "run_conversation", fake_run)
    app = create_web_app(
        _application(), port=8765, access_token="t" * 48,
        dev_origin="http://127.0.0.1:5173",
    )
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        exact = client.get("/health", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:5173"})
        alias = client.get("/health", headers={"Host": "127.0.0.1:8765", "Origin": "http://localhost:5173"})
        other_port = client.get("/health", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:5174"})
        assert exact.status_code == 200
        assert alias.status_code == 403
        assert other_port.status_code == 403


class _Memory:
    def submit(self, _messages):
        return True

    def shutdown(self, **_kwargs):
        return None


class _ToolProvider:
    def __init__(self, *, path="web-note.txt"):
        self.calls = 0
        self.path = path
        self.requests = []

    def stream_chat(self, messages, tools=None, allow_tool_calls=True):
        from newcode.providers.base import TextDelta, ToolCallEvent
        from newcode.tools.types import ToolCall
        self.calls += 1
        self.requests.append(list(messages))
        if self.calls == 1:
            # 模拟模型在发出 side-effect tool call 前先说出未经验证的成功话术。
            yield TextDelta("已写入 spec.md。")
            raw = json.dumps({"path": self.path, "content": "created"})
            yield ToolCallEvent([ToolCall("tool-call-1", "write_file", json.loads(raw), raw)])
        else:
            tool_result = next(message for message in reversed(messages) if getattr(message, "role", None) == "tool")
            result = json.loads(tool_result.content)
            if result["ok"]:
                yield TextDelta("工具结果确认写入成功。")
            else:
                yield TextDelta(f"工具结果显示写入失败：{result['error']['code']}。")


def _write_turn(tmp_path, provider, *, choice=None, monkeypatch=None):
    if monkeypatch is not None and choice is None:
        import newcode.web.transport as transport
        original = transport.SynchronousConfirmationBroker

        def fast_broker(*args, **kwargs):
            kwargs["timeout_seconds"] = 0.03
            return original(*args, **kwargs)

        monkeypatch.setattr(transport, "SynchronousConfirmationBroker", fast_broker)
    application = _real_application(tmp_path, provider)
    workspace = Path(application.components["tool_context"].workspace_root)
    app = create_web_app(application, port=8765, access_token="t" * 48)
    seen = []
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
            websocket.send_json({"type": "auth", "token": "t" * 48})
            websocket.receive_json()
            websocket.receive_json()
            websocket.send_json({"type": "turn.submit", "request_id": "write-check", "text": "写入文件"})
            while True:
                event = websocket.receive_json()
                seen.append(event)
                if event["type"] == "permission.required" and choice is not None:
                    websocket.send_json({
                        "type": "permission.respond", "request_id": "write-check",
                        "confirmation_id": event["payload"]["confirmation_id"],
                        "tool_call_id": event["payload"]["tool_call_id"], "choice": choice,
                    })
                if event["type"] == "assistant.final":
                    break
    return workspace, seen


def _real_application(tmp_path, provider, *, max_iterations=24):
    from newcode.permissions.loader import load_permission_rules
    from newcode.persistence import SessionArchive
    from newcode.tools.registry import create_default_registry
    from newcode.tools.types import ToolContext

    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    workspace.mkdir()
    home.mkdir()
    context = ToolContext(workspace_root=workspace, sensitive_values=())
    return ApplicationService(
        provider=provider,
        session=ChatSession(session_id="20261020-120000-ab12"),
        registry=create_default_registry(),
        tool_context=context,
        config=SimpleNamespace(permission_mode=PermissionMode.DEFAULT, max_iterations=max_iterations),
        permission_rules=load_permission_rules(workspace, user_global_path=home / ".newcode" / "permissions.yaml"),
        session_archive=SessionArchive(workspace, sessions_root=home / ".newcode" / "sessions"),
        memory_service=_Memory(),
        mcp_status_summary="MCP 未配置。",
        subagent_provider_factory=None,
        agent_user_home=home,
    )


def test_web_stop_event_reports_configured_iteration_budget_without_summary_call(tmp_path):
    from newcode.providers.base import ToolCallEvent
    from newcode.tools.types import ToolCall

    class ReadOnceProvider:
        def __init__(self):
            self.calls = 0

        def stream_chat(self, messages, tools=None, allow_tool_calls=True):
            self.calls += 1
            yield ToolCallEvent([ToolCall("read-1", "read_file", {"path": "known.txt"})])

    provider = ReadOnceProvider()
    application = _real_application(tmp_path, provider, max_iterations=1)
    workspace = Path(application.components["tool_context"].workspace_root)
    (workspace / "known.txt").write_text("known", encoding="utf-8")
    app = create_web_app(application, port=8765, access_token="t" * 48)
    seen = []
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
            websocket.send_json({"type": "auth", "token": "t" * 48})
            websocket.receive_json()
            websocket.receive_json()
            websocket.send_json({"type": "turn.submit", "request_id": "budget-1", "text": "read"})
            while True:
                event = websocket.receive_json()
                seen.append(event)
                if event["type"] == "session.state" and event["payload"].get("busy") is False:
                    break

    stopped = next(event for event in seen if event["type"] == "turn.stopped")
    assert stopped["payload"]["code"] == "max_iterations"
    assert stopped["payload"]["iteration"] == stopped["payload"]["max_iterations"] == 1
    assert provider.calls == 1
    assert not any(event["type"] == "assistant.final" for event in seen)
    assert any(event["type"] == "tool.finished" and event["payload"]["iteration"] == 1 for event in seen)


def test_real_agentloop_permission_deny_has_no_file_side_effect(tmp_path):
    provider = _ToolProvider()
    application = _real_application(tmp_path, provider)
    workspace = Path(application.components["tool_context"].workspace_root)
    app = create_web_app(application, port=8765, access_token="t" * 48)
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
            websocket.send_json({"type": "auth", "token": "t" * 48})
            websocket.receive_json()
            websocket.receive_json()
            websocket.send_json({"type": "turn.submit", "request_id": "deny-1", "text": "create a file"})
            seen = []
            while "permission.required" not in [event["type"] for event in seen]:
                seen.append(websocket.receive_json())
            required = next(event for event in seen if event["type"] == "permission.required")
            assert required["payload"]["tool_call_id"] == "tool-call-1"
            websocket.send_json({"type": "permission.respond", "request_id": "deny-1",
                                 "confirmation_id": required["payload"]["confirmation_id"],
                                 "tool_call_id": "tool-call-1", "choice": "n"})
            while not any(event["type"] == "assistant.final" for event in seen):
                seen.append(websocket.receive_json())
            while not any(event["type"] == "session.state" and event.get("request_id") == "deny-1"
                          and event["payload"].get("busy") is False for event in seen):
                seen.append(websocket.receive_json())
    assert not (workspace / "web-note.txt").exists()
    assert provider.calls == 2
    assert any(event["type"] == "permission.resolved" and not event["payload"]["allowed"] for event in seen)
    tool_result = json.loads(next(message.content for message in reversed(provider.requests[1]) if getattr(message, "role", None) == "tool"))
    assert tool_result["ok"] is False and tool_result["error"]["code"] == "permission_denied"
    assert any(event["type"] == "tool.error" and event["payload"]["code"] == "permission_denied" for event in seen)
    assert next(event["payload"]["end_reason"] for event in seen if event["type"] == "session.state"
                and event.get("request_id") == "deny-1") == "completed_with_tool_errors"
    assert next(i for i, event in enumerate(seen) if event["type"] == "assistant.delta") < next(i for i, event in enumerate(seen) if event["type"] == "tool.started")
    assert any("写入失败" in event["payload"].get("content", "") for event in seen if event["type"] == "assistant.final")


def test_real_agentloop_permission_once_allows_only_the_bound_call(tmp_path):
    provider = _ToolProvider()
    application = _real_application(tmp_path, provider)
    workspace = Path(application.components["tool_context"].workspace_root)
    app = create_web_app(application, port=8765, access_token="t" * 48)
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
            websocket.send_json({"type": "auth", "token": "t" * 48})
            websocket.receive_json()
            websocket.receive_json()
            websocket.send_json({"type": "turn.submit", "request_id": "allow-1", "text": "create a file"})
            seen = []
            while "permission.required" not in [event["type"] for event in seen]:
                seen.append(websocket.receive_json())
            required = next(event for event in seen if event["type"] == "permission.required")
            websocket.send_json({"type": "permission.respond", "request_id": "allow-1",
                                 "confirmation_id": required["payload"]["confirmation_id"],
                                 "tool_call_id": "tool-call-1", "choice": "o"})
            while not any(event["type"] == "assistant.final" for event in seen):
                seen.append(websocket.receive_json())
            while not any(event["type"] == "session.state" and event.get("request_id") == "allow-1"
                          and event["payload"].get("busy") is False for event in seen):
                seen.append(websocket.receive_json())
    assert (workspace / "web-note.txt").read_text(encoding="utf-8") == "created"
    assert any(event["type"] == "permission.resolved" and event["payload"]["allowed"] for event in seen)
    accepted = [event for event in seen if event["type"] == "permission.accepted"]
    assert len(accepted) == 1
    assert accepted[0]["request_id"] == "allow-1"
    assert accepted[0]["payload"]["tool_call_id"] == "tool-call-1"
    assert provider.calls == 2
    tool_result = json.loads(next(message.content for message in reversed(provider.requests[1]) if getattr(message, "role", None) == "tool"))
    assert tool_result["ok"] is True
    assert any(event["type"] == "tool.finished" and event["payload"]["ok"] is True for event in seen)
    assert any("确认写入成功" in event["payload"]["content"] for event in seen if event["type"] == "assistant.final")


def test_permission_wrong_binding_conflict_and_duplicate_responses_fail_closed(tmp_path):
    provider = _ToolProvider()
    application = _real_application(tmp_path, provider)
    workspace = Path(application.components["tool_context"].workspace_root)
    app = create_web_app(application, port=8765, access_token="t" * 48)
    seen = []
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
            websocket.send_json({"type": "auth", "token": "t" * 48})
            websocket.receive_json()
            websocket.receive_json()
            websocket.send_json({"type": "turn.submit", "request_id": "bound-1", "text": "create a file"})
            while not any(event["type"] == "permission.required" for event in seen):
                seen.append(websocket.receive_json())
            required = next(event for event in seen if event["type"] == "permission.required")
            confirmation_id = required["payload"]["confirmation_id"]
            assert 0 <= required["payload"]["expires_in_seconds"] < 120

            # 错 tool-call 绑定不能接受；正确决定只接受一次，随后相反决定必须失败。
            websocket.send_json({"type": "permission.respond", "request_id": "bound-1",
                                 "confirmation_id": confirmation_id,
                                 "tool_call_id": "wrong-call", "choice": "o"})
            websocket.send_json({"type": "permission.respond", "request_id": "bound-1",
                                 "confirmation_id": confirmation_id,
                                 "tool_call_id": "tool-call-1", "choice": "o"})
            websocket.send_json({"type": "permission.respond", "request_id": "bound-1",
                                 "confirmation_id": confirmation_id,
                                 "tool_call_id": "tool-call-1", "choice": "n"})
            while not any(event["type"] == "assistant.final" for event in seen):
                seen.append(websocket.receive_json())
            while not any(event["type"] == "session.state" and event.get("request_id") == "bound-1"
                          and event["payload"].get("busy") is False for event in seen):
                seen.append(websocket.receive_json())

    accepted = [event for event in seen if event["type"] == "permission.accepted"]
    assert len(accepted) == 1
    assert accepted[0]["payload"]["confirmation_id"] == confirmation_id
    assert len([event for event in seen if event["type"] == "server.error" and event["payload"]["code"] == "confirmation_stale"]) == 2
    assert (workspace / "web-note.txt").read_text(encoding="utf-8") == "created"
    assert provider.calls == 2
    assert sum(event["type"] == "tool.started" and event["payload"]["tool_call_id"] == "tool-call-1" for event in seen) == 1


def test_confirmation_timeout_is_fed_back_and_visible_without_write(tmp_path, monkeypatch):
    provider = _ToolProvider()
    workspace, seen = _write_turn(tmp_path, provider, monkeypatch=monkeypatch)

    assert not (workspace / "web-note.txt").exists()
    tool_result = json.loads(next(message.content for message in reversed(provider.requests[1]) if getattr(message, "role", None) == "tool"))
    assert tool_result["ok"] is False and tool_result["error"]["code"] == "permission_denied"
    assert any(event["type"] == "permission.resolved" and not event["payload"]["allowed"] for event in seen)
    assert any(event["type"] == "tool.error" and event["payload"]["code"] == "permission_denied" for event in seen)
    assert "permission_denied" in next(event["payload"]["content"] for event in seen if event["type"] == "assistant.final")


def test_cancel_while_waiting_confirmation_never_runs_write(tmp_path):
    provider = _CancellationProvider()
    application = _real_application(tmp_path, provider)
    workspace = Path(application.components["tool_context"].workspace_root)
    app = create_web_app(application, port=8765, access_token="t" * 48)
    seen = []
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
            websocket.send_json({"type": "auth", "token": "t" * 48})
            websocket.receive_json()
            websocket.receive_json()
            websocket.send_json({"type": "turn.submit", "request_id": "cancel-write", "text": "tools"})
            _wait_web_event(websocket, lambda e: e["type"] == "permission.required")
            websocket.send_json({"type": "turn.cancel", "request_id": "cancel-write"})
            stopped = _wait_web_event(websocket, lambda e: e["type"] == "turn.stopped", seen)
            assert stopped["payload"]["code"] == "turn_cancelled"
            _assert_web_cancel_recovery(websocket, "cancel-write")
    assert not (workspace / "web-note.txt").exists()
    assert provider.calls == 2
    assert provider.paired_tools == []


def _wait_web_event(websocket, predicate, seen=None):
    from anyio import fail_after

    async def receive():
        with fail_after(5):
            while True:
                frame = await websocket._send_rx.receive()
                assert frame["type"] == "websocket.send", frame["type"]
                event = json.loads(frame["text"])
                if seen is not None:
                    seen.append(event)
                if predicate(event):
                    return event

    return websocket.portal.call(receive)


def _assert_web_cancel_recovery(websocket, request_id):
    state = _wait_web_event(websocket, lambda e: e["type"] == "session.state" and
                            e.get("request_id") == request_id and not e["payload"]["busy"])
    assert state["payload"]["end_reason"] == "user_cancelled"
    websocket.send_json({"type": "turn.submit", "request_id": "next", "text": "short"})
    final = _wait_web_event(websocket, lambda e: e.get("request_id") == "next" and
                            e["type"] in {"assistant.final", "turn.stopped", "turn.rejected"})
    assert final["type"] == "assistant.final" and final["payload"]["content"] == "short reply"


class _CancellationProvider:
    def __init__(self):
        from threading import Event
        self.release = Event()
        self.closed = Event()
        self.generated = 0
        self.calls = 0
        self.paired_tools = []

    def stream_chat(self, messages, **_kwargs):
        from newcode.providers.base import TextDelta, ToolCallEvent
        from newcode.tools.types import ToolCall
        self.calls += 1
        pending = []
        for message in messages:
            if pending:
                assert message.role == "tool" and message.tool_call_id == pending.pop(0)
                self.paired_tools.append(json.loads(message.content))
            elif message.tool_calls:
                pending.extend(call.id for call in message.tool_calls)
            else:
                assert message.role != "tool"
        assert not pending
        if messages[-1].content == "slow":
            try:
                yield TextDelta("first")
                assert self.release.wait(5)
                for _ in range(30):
                    self.generated += 1
                    yield TextDelta("more")
            finally:
                self.closed.set()
        elif messages[-1].content == "tools":
            yield ToolCallEvent([ToolCall("write", "write_file", {"path": "web-note.txt", "content": "hello"})])
        else:
            yield TextDelta("short reply")


def test_cancel_slow_stream_closes_provider_and_next_turn_recovers(tmp_path):
    provider = _CancellationProvider()
    app = create_web_app(_real_application(tmp_path, provider), port=8765, access_token="t" * 48)
    with TestClient(app) as client, client.websocket_connect(
        "/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}
    ) as websocket:
        websocket.send_json({"type": "auth", "token": "t" * 48})
        _wait_web_event(websocket, lambda e: e["type"] == "session.snapshot")
        websocket.send_json({"type": "turn.submit", "request_id": "slow", "text": "slow"})
        assert _wait_web_event(websocket, lambda e: e["type"] == "assistant.delta")["payload"]["text"] == "first"
        websocket.send_json({"type": "turn.cancel", "request_id": "slow"})
        seen = []
        try:
            _wait_web_event(websocket, lambda e: e["payload"].get("cancel_requested") is True, seen)
            assert app.state.runtime.is_busy
        finally:
            provider.release.set()
        stopped = _wait_web_event(websocket, lambda e: e["type"] == "turn.stopped", seen)
        assert not any(e["type"] in {"assistant.delta", "assistant.final"} for e in seen)
        assert provider.closed.is_set() and provider.generated <= 1
        idle = _wait_web_event(websocket, lambda e: e["type"] == "session.state" and not e["payload"]["busy"])
        first = _wait_web_event(websocket, lambda e: e["type"] == "session.snapshot")
        assert stopped["seq"] < idle["seq"] < first["seq"]
        assert idle["payload"]["end_reason"] == "user_cancelled"
        assert [(m["role"], m["request_id"]) for m in first["payload"]["messages"]] == [("user", "slow")]
        websocket.send_json({"type": "turn.submit", "request_id": "next", "text": "short"})
        final = _wait_web_event(websocket, lambda e: e["type"] == "assistant.final")
        idle = _wait_web_event(websocket, lambda e: e["type"] == "session.state" and not e["payload"]["busy"])
        second = _wait_web_event(websocket, lambda e: e["type"] == "session.snapshot")
        assert final["seq"] < idle["seq"] < second["seq"]
        assert final["payload"]["content"] == "short reply"
        assert first["session_id"] == second["session_id"] == stopped["session_id"]
        rows = second["payload"]["messages"]
        assert [(m["role"], m["request_id"]) for m in rows] == [
            ("user", "slow"), ("user", "next"), ("assistant", "next"),
        ]
        assert rows[0]["message_id"] == first["payload"]["messages"][0]["message_id"]
        assert rows[-1]["message_id"] == final["payload"]["message_id"]


def test_cancel_after_final_preserves_completed_result(tmp_path):
    provider = _CancellationProvider()
    app = create_web_app(_real_application(tmp_path, provider), port=8765, access_token="t" * 48)
    with TestClient(app) as client, client.websocket_connect(
        "/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}
    ) as websocket:
        websocket.send_json({"type": "auth", "token": "t" * 48})
        _wait_web_event(websocket, lambda e: e["type"] == "session.snapshot")
        websocket.send_json({"type": "turn.submit", "request_id": "fast", "text": "short"})
        _wait_web_event(websocket, lambda e: e["type"] == "assistant.final")
        websocket.send_json({"type": "turn.cancel", "request_id": "fast"})
        seen = []
        state = _wait_web_event(websocket, lambda e: e["type"] == "session.state" and not e["payload"]["busy"], seen)
        assert state["payload"]["end_reason"] == "completed"
        assert not any(e["type"] == "turn.stopped" for e in seen)


def test_cancel_during_running_tool_preserves_actual_result_and_busy(tmp_path, monkeypatch):
    from threading import Event
    provider = _CancellationProvider()
    application = _real_application(tmp_path, provider)
    tool_cls = type(application.components["registry"].get("write_file"))
    execute = tool_cls.run
    started, release = Event(), Event()

    def run(self, args, context):
        started.set()
        assert release.wait(5)
        return execute(self, args, context)

    monkeypatch.setattr(tool_cls, "run", run)
    app = create_web_app(application, port=8765, access_token="t" * 48)
    with TestClient(app) as client, client.websocket_connect(
        "/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}
    ) as websocket:
        websocket.send_json({"type": "auth", "token": "t" * 48})
        _wait_web_event(websocket, lambda e: e["type"] == "session.snapshot")
        websocket.send_json({"type": "turn.submit", "request_id": "in-tool", "text": "tools"})
        confirmation = _wait_web_event(websocket, lambda e: e["type"] == "permission.required")
        websocket.send_json({"type": "permission.respond", "request_id": "in-tool", "choice": "o",
                             "tool_call_id": "write", "confirmation_id": confirmation["payload"]["confirmation_id"]})
        try:
            assert started.wait(3)
            websocket.send_json({"type": "turn.cancel", "request_id": "in-tool"})
            _wait_web_event(websocket, lambda e: e["payload"].get("cancel_requested") is True)
            websocket.send_json({"type": "turn.submit", "request_id": "busy", "text": "short"})
            rejected = _wait_web_event(websocket, lambda e: e["type"] == "turn.rejected")
            assert rejected["payload"]["code"] == "session_busy"
        finally:
            release.set()
        result = _wait_web_event(websocket, lambda e: e["type"] == "tool.finished")
        assert result["payload"]["ok"] is True
        _assert_web_cancel_recovery(websocket, "in-tool")
    assert (tmp_path / "workspace" / "web-note.txt").read_text() == "hello"
    assert provider.calls == 2 and len(provider.paired_tools) == 1 and provider.paired_tools[0]["ok"]


def test_executor_write_failure_is_fed_back_and_visible_without_file(tmp_path):
    provider = _ToolProvider(path="blocker/child.txt")
    application = _real_application(tmp_path, provider)
    workspace = Path(application.components["tool_context"].workspace_root)
    (workspace / "blocker").write_text("not a directory", encoding="utf-8")
    app = create_web_app(application, port=8765, access_token="t" * 48)
    seen = []
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
            websocket.send_json({"type": "auth", "token": "t" * 48})
            websocket.receive_json()
            websocket.receive_json()
            websocket.send_json({"type": "turn.submit", "request_id": "exec-fail", "text": "写入文件"})
            while True:
                event = websocket.receive_json()
                seen.append(event)
                if event["type"] == "permission.required":
                    websocket.send_json({"type": "permission.respond", "request_id": "exec-fail",
                                         "confirmation_id": event["payload"]["confirmation_id"],
                                         "tool_call_id": "tool-call-1", "choice": "o"})
                if event["type"] == "assistant.final":
                    break

    tool_result = json.loads(next(message.content for message in reversed(provider.requests[1]) if getattr(message, "role", None) == "tool"))
    assert tool_result["ok"] is False and tool_result["error"]["code"] == "execution_error"
    assert not (workspace / "blocker" / "child.txt").exists()
    assert any(event["type"] == "tool.error" and event["payload"]["code"] == "execution_error" for event in seen)
    assert "execution_error" in next(event["payload"]["content"] for event in seen if event["type"] == "assistant.final")


def test_session_allow_is_cleared_on_web_session_switch(tmp_path):
    provider = _ToolProvider()
    application = _real_application(tmp_path, provider)
    archive = application.components["session_archive"]
    archive.create(application.components["session"], suffix_factory=lambda: "xy12")
    archive.checkpoint(application.components["session"])
    app = create_web_app(application, port=8765, access_token="t" * 48)
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
            websocket.send_json({"type": "auth", "token": "t" * 48})
            websocket.receive_json()
            websocket.receive_json()
            websocket.send_json({"type": "turn.submit", "request_id": "session-allow", "text": "create a file"})
            seen = []
            while "permission.required" not in [event["type"] for event in seen]:
                seen.append(websocket.receive_json())
            required = next(event for event in seen if event["type"] == "permission.required")
            websocket.send_json({"type": "permission.respond", "request_id": "session-allow",
                                 "confirmation_id": required["payload"]["confirmation_id"],
                                 "tool_call_id": "tool-call-1", "choice": "s"})
            while not any(event["type"] == "assistant.final" for event in seen):
                seen.append(websocket.receive_json())
            while not any(event["type"] == "session.state" and event["payload"].get("busy") is False for event in seen):
                seen.append(websocket.receive_json())
            assert len(application.components["permission_manager"].session_rules.rules) == 1
            previous_session_id = application.components["session"].session_id
            websocket.send_json({"type": "turn.submit", "request_id": "clear-1", "text": "/clear"})
            while not (any(event["type"] == "command.output" and "新会话" in event["payload"]["text"]
                            and event.get("request_id") == "clear-1" for event in seen)
                       and any(event["type"] == "session.snapshot" and event.get("request_id") == "clear-1"
                               for event in seen)):
                seen.append(websocket.receive_json())
            assert len(application.components["permission_manager"].session_rules.rules) == 0
            cleared = next(event for event in seen if event["type"] == "session.snapshot" and
                           event.get("request_id") == "clear-1")
            new_session_id = cleared["payload"]["session_id"]
            assert new_session_id != previous_session_id and cleared["payload"]["messages"] == []
            assert (application.components["session_archive"].sessions_root /
                    f"{previous_session_id}.jsonl").is_file()
            assert (application.components["session_archive"].sessions_root /
                    f"{new_session_id}.jsonl").is_file()
            websocket.send_json({"type": "session.list", "request_id": "clear-list"})
            cleared_list = _wait_web_event(websocket, lambda event: event["type"] == "session.listed" and
                                           event.get("request_id") == "clear-list", seen)
            ids = [row["session_id"] for row in cleared_list["payload"]["sessions"]]
            assert ids[0] == new_session_id and ids.index(previous_session_id) > 0


def test_slash_command_uses_existing_dispatcher_without_provider_call(tmp_path):
    provider = _ToolProvider()
    application = _real_application(tmp_path, provider)
    app = create_web_app(application, port=8765, access_token="t" * 48)
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
            websocket.send_json({"type": "auth", "token": "t" * 48})
            websocket.receive_json()
            websocket.receive_json()
            websocket.send_json({"type": "turn.submit", "request_id": "cmd-1", "text": "/status"})
            received = []
            while not any(event["type"] == "command.output" for event in received):
                received.append(websocket.receive_json())
            assert any("模式" in event["payload"]["text"] or "会话" in event["payload"]["text"]
                       for event in received if event["type"] == "command.output")
    assert provider.calls == 0


@pytest.mark.parametrize(
    ("text", "event_type", "expected"),
    [
        ("/status", "command.output", "模式："),
        ("/help", "command.output", "/help"),
        ("/permission", "command.output", "权限模式："),
        ("/not-a-command", "command.error", "command_unknown"),
    ],
)
def test_web_slash_command_event_survives_turn_completion_snapshot(tmp_path, text, event_type, expected):
    provider = _ToolProvider()
    application = _real_application(tmp_path, provider)
    app = create_web_app(application, port=8765, access_token="t" * 48)
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
            websocket.send_json({"type": "auth", "token": "t" * 48})
            websocket.receive_json()
            websocket.receive_json()
            request_id = "command-output-1"
            websocket.send_json({"type": "turn.submit", "request_id": request_id, "text": text})
            seen = []
            while not (
                any(event["type"] == event_type for event in seen)
                and any(event["type"] == "session.state" and event["payload"].get("busy") is False
                        and event.get("request_id") == request_id for event in seen)
                and any(event["type"] == "session.snapshot" for event in seen)
            ):
                seen.append(websocket.receive_json())
            command_events = [event for event in seen if event["type"] == event_type]
            assert command_events
            assert any(expected in str(event["payload"]) for event in command_events)
            # completion 后的快照确实会跟在 command UI 事件之后；页面必须保留该临时结果。
    assert provider.calls == 0


class _PlainAnswerProvider:
    def __init__(self):
        self.calls = 0

    def stream_chat(self, messages, tools=None, allow_tool_calls=True):
        from newcode.providers.base import FinishReasonEvent, TextDelta
        self.calls += 1
        yield TextDelta("读取请求已完成。")
        yield FinishReasonEvent("stop")


def test_unknown_slash_then_plain_turn_keeps_event_and_snapshot_identity_order(tmp_path):
    provider = _PlainAnswerProvider()
    application = _real_application(tmp_path, provider)
    app = create_web_app(application, port=8765, access_token="t" * 48)
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
            websocket.send_json({"type": "auth", "token": "t" * 48})
            websocket.receive_json()  # connection.ready
            websocket.receive_json()  # initial session.snapshot

            websocket.send_json({"type": "turn.submit", "request_id": "unknown-request", "text": "/sye6602-unknown"})
            unknown_events = []
            while not (
                any(event["type"] == "command.error" for event in unknown_events)
                and any(event["type"] == "session.state" and event.get("request_id") == "unknown-request"
                        and event["payload"].get("busy") is False for event in unknown_events)
                and any(event["type"] == "session.snapshot" for event in unknown_events)
            ):
                unknown_events.append(websocket.receive_json())
            command_error = next(event for event in unknown_events if event["type"] == "command.error")
            unknown_snapshot = next(event for event in unknown_events if event["type"] == "session.snapshot")

            websocket.send_json({"type": "turn.submit", "request_id": "read-request", "text": "读取项目说明并概述"})
            read_events = []
            while not (
                any(event["type"] == "assistant.final" for event in read_events)
                and any(event["type"] == "session.state" and event.get("request_id") == "read-request"
                        and event["payload"].get("busy") is False for event in read_events)
                and any(event["type"] == "session.snapshot" for event in read_events)
            ):
                read_events.append(websocket.receive_json())
            read_snapshot = next(event for event in read_events if event["type"] == "session.snapshot")

    assert command_error["request_id"] == "unknown-request"
    assert command_error["payload"]["code"] == "command_unknown"
    unknown_user_event = next(event for event in unknown_events if event["type"] == "message.user")
    assert unknown_user_event["request_id"] == "unknown-request"
    unknown_types = [event["type"] for event in unknown_events]
    assert unknown_types.index("message.user") < unknown_types.index("command.error")
    assert unknown_types.index("command.error") < unknown_types.index("session.snapshot")
    assert unknown_snapshot["payload"]["messages"] == []  # 未知 slash 与错误卡是前端本地回显
    assert provider.calls == 1
    request_events = [event for event in read_events if event["type"] in {"message.user", "assistant.delta", "assistant.final"}]
    assert [event["request_id"] for event in request_events] == [
        "read-request", "read-request", "read-request",
    ]
    request_types = [event["type"] for event in request_events]
    assert request_types == ["message.user", "assistant.delta", "assistant.final"]
    assert read_events.index(request_events[-1]) < read_events.index(read_snapshot)
    rows = read_snapshot["payload"]["messages"]
    assert [(row["role"], row["request_id"]) for row in rows] == [
        ("user", "read-request"), ("assistant", "read-request"),
    ]
    assert rows[-1]["content"] == "读取请求已完成。"


def test_resume_projects_legacy_jsonl_final_reply_into_web_snapshot(tmp_path):
    """旧 JSONL 没有 request/message ID 时，/resume 仍须把归档正文交给页面快照。"""
    from datetime import datetime, timedelta, timezone
    from time import monotonic
    from anyio import fail_after
    from newcode.session import ChatMessage, ChatSession
    from newcode.tools.types import ToolCall

    answer = ("脱敏归档回复。" * 702)[:4_912]
    calls_one = [
        ToolCall("legacy-call-1", "read_file", {"path": "a.txt"}, '{"path":"a.txt"}'),
        ToolCall("legacy-call-2", "read_file", {"path": "b.txt"}, '{"path":"b.txt"}'),
    ]
    calls_two = [
        ToolCall("legacy-call-3", "read_file", {"path": "c.txt"}, '{"path":"c.txt"}'),
        ToolCall("legacy-call-4", "read_file", {"path": "d.txt"}, '{"path":"d.txt"}'),
    ]
    legacy_session = ChatSession(messages=[
        ChatMessage(role="user", content="请读取项目资料并总结。"),
        ChatMessage(role="assistant", content=None, tool_calls=calls_one),
        ChatMessage(role="tool", content='{"ok":true,"data":{"content":"a"}}', tool_call_id="legacy-call-1"),
        ChatMessage(role="tool", content='{"ok":true,"data":{"content":"b"}}', tool_call_id="legacy-call-2"),
        ChatMessage(role="assistant", content=None, tool_calls=calls_two),
        ChatMessage(role="tool", content='{"ok":true,"data":{"content":"c"}}', tool_call_id="legacy-call-3"),
        ChatMessage(role="tool", content='{"ok":true,"data":{"content":"d"}}', tool_call_id="legacy-call-4"),
        ChatMessage(role="assistant", content=answer),
    ])
    provider = _ToolProvider()
    application = _real_application(tmp_path, provider)
    archive = application.components["session_archive"]
    archived_at = datetime.now(timezone.utc) - timedelta(days=2)
    session_id = archive.create(
        legacy_session, now=archived_at, suffix_factory=lambda: "ot57",
    )
    archive.checkpoint(legacy_session, now=archived_at)
    raw = (archive.sessions_root / f"{session_id}.jsonl").read_text(encoding="utf-8")
    assert '"message_id"' not in raw and '"request_id"' not in raw

    restored = archive.restore(session_id, now=archived_at)
    assert restored.session is not None and restored.truncated is False
    assert restored.session.messages[-1].content == answer
    assert len(answer) == 4_912

    app = create_web_app(application, port=8765, access_token="t" * 48)
    seen = []
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
            deadline = monotonic() + 10

            async def receive_with_deadline():
                # 在 TestClient 的事件循环内取消等待，避免留下阻塞的测试线程。
                with fail_after(max(0, deadline - monotonic())):
                    return await websocket._send_rx.receive()

            def receive_event():
                try:
                    frame = websocket.portal.call(receive_with_deadline)
                except TimeoutError:
                    pytest.fail(f"等待恢复 {session_id} 超时，已收事件：{[e['type'] for e in seen]}")
                assert frame["type"] == "websocket.send", f"恢复时连接提前结束：{frame.get('code')}"
                return json.loads(frame["text"])

            websocket.send_json({"type": "auth", "token": "t" * 48})
            assert receive_event()["type"] == "connection.ready"
            assert receive_event()["type"] == "session.snapshot"
            websocket.send_json({"type": "turn.submit", "request_id": "resume-legacy-1", "text": f"/resume {session_id}"})
            while not (
                any(event["type"] == "session.state" and event.get("request_id") == "resume-legacy-1"
                    and event["payload"].get("busy") is False for event in seen)
                and any(event["type"] == "session.snapshot" and event["payload"].get("session_id") == session_id
                        for event in seen)
            ):
                event = receive_event()
                assert event["type"] not in {"command.error", "turn.rejected", "server.error"}, event
                seen.append(event)

    resumed_snapshot = next(
        event["payload"] for event in seen
        if event["type"] == "session.snapshot" and event["payload"].get("session_id") == session_id
    )
    final_rows = [row for row in resumed_snapshot["messages"] if row["role"] == "assistant" and row["content"] == answer]
    assert len(final_rows) == 1
    assert final_rows[0]["truncated"] is False
    assert final_rows[0]["message_id"].startswith("legacy_")
    assert len(resumed_snapshot["tool_records"]) == 4
    assert provider.calls == 0


class _ReadTwiceThenLongAnswerProvider:
    def __init__(self):
        self.calls = 0
        self.requests = []
        self.answer = "最终验证结果。" * 1_000

    def stream_chat(self, messages, tools=None, allow_tool_calls=True):
        from newcode.providers.base import FinishReasonEvent, TextDelta, ToolCallEvent
        from newcode.tools.types import ToolCall

        self.calls += 1
        self.requests.append(list(messages))
        if self.calls <= 2:
            path = "README.md" if self.calls == 1 else "plan.md"
            raw = json.dumps({"path": path})
            yield ToolCallEvent([ToolCall(f"read-{self.calls}", "read_file", json.loads(raw), raw)])
            yield FinishReasonEvent("tool_calls")
            return
        for start in range(0, len(self.answer), 777):
            yield TextDelta(self.answer[start:start + 777])
        yield FinishReasonEvent("stop")


def test_two_successful_tools_long_final_is_integrity_bound_and_snapshot_restorable(tmp_path):
    from newcode.web.serialization import safe_session_snapshot

    provider = _ReadTwiceThenLongAnswerProvider()
    application = _real_application(tmp_path, provider)
    application.components["session_archive"].create(
        application.components["session"], suffix_factory=lambda: "ab12",
    )
    workspace = Path(application.components["tool_context"].workspace_root)
    (workspace / "README.md").write_text("readme ok", encoding="utf-8")
    (workspace / "plan.md").write_text("plan ok", encoding="utf-8")
    app = create_web_app(application, port=8765, access_token="t" * 48)
    seen = []
    request_id = "long-success-1"
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
            websocket.send_json({"type": "auth", "token": "t" * 48})
            websocket.receive_json()
            websocket.receive_json()
            websocket.send_json({"type": "turn.submit", "request_id": request_id, "text": "读取两份文件并总结"})
            while not any(event["type"] == "session.state" and event.get("request_id") == request_id
                          and event["payload"].get("busy") is False for event in seen):
                seen.append(websocket.receive_json())
            seen.append(websocket.receive_json())  # 紧随结束状态的权威 session.snapshot

    deltas = [event for event in seen if event["type"] == "assistant.delta"]
    final = next(event for event in seen if event["type"] == "assistant.final")
    state = next(event for event in seen if event["type"] == "session.state" and event.get("request_id") == request_id)
    snapshot = next(event for event in seen if event["type"] == "session.snapshot")
    assert provider.calls == 3
    assert len([event for event in seen if event["type"] == "tool.finished" and event["payload"]["ok"]]) == 2
    assert all(event["request_id"] == request_id and event["payload"]["stream_id"] == f"{request_id}:3" for event in deltas)
    assert [event["payload"]["chunk_index"] for event in deltas] == list(range(len(deltas)))
    assert "".join(event["payload"]["text"] for event in deltas) == provider.answer
    assert final["payload"]["content"] == ""
    assert final["payload"]["message_id"] == state["payload"]["message_id"]
    assert final["payload"]["chunk_count"] == len(deltas)
    assert final["payload"]["content_bytes"] == len(provider.answer.encode("utf-8"))
    expected_sha256 = hashlib.sha256(provider.answer.encode("utf-8")).hexdigest()
    assert final["payload"]["content_sha256"] == expected_sha256
    assert state["payload"]["output_sha256"] == expected_sha256
    assert final["payload"]["finish_reason"] == state["payload"]["finish_reason"] == "stop"
    restored = [row for row in snapshot["payload"]["messages"] if row.get("message_id") == final["payload"]["message_id"]]
    assert len(restored) == 1
    assert restored[0]["request_id"] == request_id
    assert restored[0]["content"] == provider.answer and restored[0]["truncated"] is False
    assert restored[0]["content_sha256"] == expected_sha256
    restored_user = next(row for row in snapshot["payload"]["messages"] if row["role"] == "user")
    assert restored_user["request_id"] == request_id and restored_user.get("message_id")
    assert state["payload"]["end_reason"] == "completed"
    archived = application.components["session_archive"].restore(application.components["session"].session_id)
    assert archived.session is not None
    archived_final = next(message for message in archived.session.messages if message.message_id == final["payload"]["message_id"])
    archived_user = next(message for message in archived.session.messages if message.request_id == request_id and message.role == "user")
    assert archived_final.content == provider.answer and archived_final.request_id == request_id
    assert archived_user.content == "读取两份文件并总结"
    assert provider.requests[1][-1].role == "tool" and provider.requests[1][-1].tool_call_id == "read-1"
    assert provider.requests[2][-1].role == "tool" and provider.requests[2][-1].tool_call_id == "read-2"
    assert safe_session_snapshot(application.components["session"], mode="do", busy=False)["messages"][-1]["message_id"] == final["payload"]["message_id"]


def test_authenticated_session_list_resume_and_followup_turn_stay_in_selected_archive(tmp_path):
    from datetime import datetime, timedelta, timezone
    from newcode.providers.base import FinishReasonEvent, TextDelta
    from newcode.session import ChatSession

    class FakeProvider:
        calls = 0

        def stream_chat(self, messages, tools=None, allow_tool_calls=True):
            self.calls += 1
            user = next(message.content for message in reversed(messages) if message.role == "user")
            yield TextDelta(f"收到：{user}")
            yield FinishReasonEvent("stop")

    provider = FakeProvider()
    application = _real_application(tmp_path, provider)
    archive = application.components["session_archive"]
    old = ChatSession()
    old_question = "ALPHA 归档中的问题。正文不得完整出现在列表标题中：" + "这是一段正文" * 20
    old.add_user_message(old_question)
    old.add_assistant_message("旧会话的回答")
    target_id = archive.create(old, now=datetime.now(timezone.utc), suffix_factory=lambda: "ab12")
    archive.checkpoint(old)
    older = ChatSession()
    older.add_user_message("BETA 归档中的问题，不得完整进入侧栏标题")
    older_time = datetime.now(timezone.utc) - timedelta(days=1)
    older_id = archive.create(older, now=older_time,
                              suffix_factory=lambda: "cd34")
    archive.checkpoint(older, now=older_time)
    foreign_root = Path(application.components["tool_context"].workspace_root).parent / "foreign-workspace"
    foreign_root.mkdir()
    foreign_archive = type(archive)(foreign_root, sessions_root=archive.sessions_root)
    foreign_session = ChatSession()
    foreign_session.add_user_message("跨工作区会话正文不得出现在列表")
    foreign_archive.create(foreign_session, now=datetime.now(timezone.utc), suffix_factory=lambda: "ef56")
    foreign_archive.checkpoint(foreign_session)
    app = create_web_app(application, port=8765, access_token="t" * 48)
    seen = []

    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
            websocket.send_json({"type": "auth", "token": "t" * 48})
            assert websocket.receive_json()["type"] == "connection.ready"
            assert websocket.receive_json()["type"] == "session.snapshot"
            websocket.send_json({"type": "session.list", "request_id": "list-1"})
            listed = _wait_web_event(websocket, lambda event: event["type"] == "session.listed", seen)
            assert listed["request_id"] == "list-1"
            assert [row["session_id"] for row in listed["payload"]["sessions"]] == [target_id, older_id]
            assert listed["payload"]["sessions"][0]["title"] == old_question[:64]
            assert old_question not in json.dumps(listed["payload"], ensure_ascii=False)

            websocket.send_json({"type": "turn.submit", "request_id": "resume-1", "text": f"/resume {target_id}"})
            resumed = _wait_web_event(websocket, lambda event: event["type"] == "session.snapshot" and
                                      event.get("request_id") == "resume-1", seen)
            assert resumed["session_id"] == target_id
            assert resumed["payload"]["session_id"] == target_id
            assert [row["content"] for row in resumed["payload"]["messages"]] == [old_question, "旧会话的回答"]

            websocket.send_json({"type": "turn.submit", "request_id": "follow-1", "text": "续聊新问题"})
            completed = _wait_web_event(websocket, lambda event: event["type"] == "session.snapshot" and
                                        event.get("request_id") == "follow-1", seen)
            assert completed["session_id"] == target_id
            assert provider.calls == 1
            restored = archive.restore(target_id)
            assert restored.session is not None
            assert restored.session.messages[-2].content == "续聊新问题", ascii(
                [(message.role, message.content) for message in restored.session.messages]
            )
            assert restored.session.messages[-1].content == "收到：续聊新问题", ascii(
                [(message.role, message.content) for message in restored.session.messages]
            )
            websocket.send_json({"type": "session.list", "request_id": "list-after-followup"})
            after_followup = _wait_web_event(websocket, lambda event: event["type"] == "session.listed" and
                                             event.get("request_id") == "list-after-followup", seen)
            assert [row["session_id"] for row in after_followup["payload"]["sessions"][:2]] == [target_id, older_id]

            # 重复切换只改变当前会话，不改变服务端返回的完整顺序。
            import time
            for index, session_id in enumerate((older_id, target_id, older_id, target_id), start=1):
                request_id = f"resume-repeat-{index}"
                websocket.send_json({"type": "turn.submit", "request_id": request_id,
                                     "text": f"/resume {session_id}"})
                switched = _wait_web_event(websocket, lambda event: event["type"] == "session.snapshot" and
                                           event.get("request_id") == request_id, seen)
                assert switched["session_id"] == session_id
                deadline = time.monotonic() + 5
                while app.state.runtime.is_busy and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert app.state.runtime.is_busy is False, f"resume request did not finish: {request_id}"
                list_request = f"list-repeat-{index}"
                websocket.send_json({"type": "session.list", "request_id": list_request})
                stable = _wait_web_event(websocket, lambda event: event["type"] == "session.listed" and
                                         event.get("request_id") == list_request, seen)
                assert [row["session_id"] for row in stable["payload"]["sessions"][:2]] == [target_id, older_id]


def test_sidebar_protocol_rejection_is_correlated_and_preserves_session(tmp_path):
    class NeverCalledProvider:
        def stream_chat(self, *args, **kwargs):
            raise AssertionError("sidebar protocol rejection must not reach the Provider")

    application = _real_application(tmp_path, NeverCalledProvider())
    archive = application.components["session_archive"]
    saved = ChatSession()
    saved.add_user_message("只用于协议拒绝测试")
    session_id = archive.create(saved, suffix_factory=lambda: "ab12")
    archive.checkpoint(saved)
    app = create_web_app(application, port=8765, access_token="t" * 48)
    seen = []
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
            websocket.send_json({"type": "auth", "token": "t" * 48})
            websocket.receive_json(); websocket.receive_json()
            # 注入一个额外 path 字段来复现 schema 拒绝；服务器不得接收或执行文件操作。
            websocket.send_json({"type": "session.trash", "request_id": "trash-invalid-1",
                                "session_id": session_id, "path": "C:/private"})
            rejected = _wait_web_event(websocket, lambda event: event["type"] == "server.error" and
                                       event.get("request_id") == "trash-invalid-1", seen)
            assert rejected["payload"]["code"] == "web_message_invalid"
            assert archive.restore(session_id).session is not None
            websocket.send_json({"type": "session.list", "request_id": "after-invalid"})
            listed = _wait_web_event(websocket, lambda event: event["type"] == "session.listed" and
                                     event.get("request_id") == "after-invalid", seen)
            assert [row["session_id"] for row in listed["payload"]["sessions"]] == [session_id]


def test_invalid_sidebar_operation_is_correlated_and_does_not_mutate_archive(tmp_path):
    from newcode.session import ChatSession

    application = _real_application(tmp_path, object())
    archive = application.components["session_archive"]
    saved = ChatSession()
    saved.add_user_message("仅用于协议拒绝测试")
    session_id = archive.create(saved, suffix_factory=lambda: "ab12")
    archive.checkpoint(saved)
    app = create_web_app(application, port=8765, access_token="t" * 48)
    seen = []
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
            websocket.send_json({"type": "auth", "token": "t" * 48})
            websocket.receive_json(); websocket.receive_json()
            # 模拟 UI/旧构建多传了一个字段；固定 schema 必须继续拒绝，不能执行删除。
            websocket.send_json({"type": "session.trash", "request_id": "trash-invalid-1",
                                "session_id": session_id, "path": "C:/private"})
            rejected = _wait_web_event(websocket, lambda event: event["type"] == "server.error" and
                                       event.get("request_id") == "trash-invalid-1", seen)
            assert rejected["payload"]["code"] == "web_message_invalid"
            assert archive.restore(session_id).session is not None
            websocket.send_json({"type": "session.list", "request_id": "after-invalid"})
            listed = _wait_web_event(websocket, lambda event: event["type"] == "session.listed" and
                                     event.get("request_id") == "after-invalid", seen)
            assert [row["session_id"] for row in listed["payload"]["sessions"]] == [session_id]


def test_failed_resume_keeps_current_session_and_reports_safe_error(tmp_path):
    class NeverCalledProvider:
        calls = 0

        def stream_chat(self, *args, **kwargs):
            self.calls += 1
            raise AssertionError("Provider must not run for local resume command")

    provider = NeverCalledProvider()
    application = _real_application(tmp_path, provider)
    original_id = application.components["session"].session_id
    app = create_web_app(application, port=8765, access_token="t" * 48)
    seen = []
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
            websocket.send_json({"type": "auth", "token": "t" * 48})
            websocket.receive_json()
            websocket.receive_json()
            websocket.send_json({"type": "turn.submit", "request_id": "resume-missing", "text": "/resume 20261208-123456-ab12"})
            error = _wait_web_event(websocket, lambda event: event["type"] == "command.error" and
                                    event.get("request_id") == "resume-missing", seen)
            assert error["payload"]["code"] == "session_restore_failed"
            snapshot = _wait_web_event(websocket, lambda event: event["type"] == "session.snapshot" and
                                       event.get("request_id") == "resume-missing", seen)
            assert snapshot["session_id"] == original_id
            assert application.components["session"].session_id == original_id
            assert provider.calls == 0


def test_session_list_is_available_while_turn_busy_but_resume_is_rejected(tmp_path):
    from threading import Event
    from newcode.providers.base import FinishReasonEvent, TextDelta

    started = Event()
    release = Event()

    class SlowProvider:
        calls = 0

        def stream_chat(self, messages, tools=None, allow_tool_calls=True):
            self.calls += 1
            if self.calls == 1:
                started.set()
                release.wait(5)
            yield TextDelta("完成")
            yield FinishReasonEvent("stop")

    provider = SlowProvider()
    application = _real_application(tmp_path, provider)
    archive = application.components["session_archive"]
    archived = ChatSession()
    archived.add_user_message("must not be removed while busy")
    archived_id = archive.create(archived, suffix_factory=lambda: "mn34")
    archive.checkpoint(archived)
    app = create_web_app(application, port=8765, access_token="t" * 48)
    seen = []
    try:
        with TestClient(app) as client:
            with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
                websocket.send_json({"type": "auth", "token": "t" * 48})
                websocket.receive_json()
                websocket.receive_json()
                websocket.send_json({"type": "turn.submit", "request_id": "slow-1", "text": "slow"})
                assert started.wait(3)
                websocket.send_json({"type": "session.list", "request_id": "list-busy"})
                listed = _wait_web_event(websocket, lambda event: event["type"] == "session.listed", seen)
                assert listed["request_id"] == "list-busy"
                websocket.send_json({"type": "session.trash", "request_id": "trash-busy", "session_id": archived_id})
                busy_mutation = _wait_web_event(websocket, lambda event: event["type"] == "server.error" and
                                                event.get("request_id") == "trash-busy", seen)
                assert busy_mutation["payload"]["code"] == "session_busy"
                assert (archive.sessions_root / f"{archived_id}.jsonl").exists()
                websocket.send_json({"type": "turn.submit", "request_id": "resume-busy", "text": "/resume 20261208-123456-ab12"})
                rejected = _wait_web_event(websocket, lambda event: event["type"] == "turn.rejected" and
                                           event.get("request_id") == "resume-busy", seen)
                assert rejected["payload"]["code"] == "session_busy"
                assert application.components["session"].session_id == "20261020-120000-ab12"
                release.set()
                _wait_web_event(websocket, lambda event: event["type"] == "session.state" and
                                event.get("request_id") == "slow-1" and event["payload"].get("busy") is False, seen)
    finally:
        release.set()


def test_web_session_order_trash_restore_and_physical_delete_are_workspace_scoped(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from newcode.session import ChatSession
    from newcode.persistence import SessionArchive

    class NeverCalledProvider:
        def stream_chat(self, *args, **kwargs):
            raise AssertionError("local session operations must not call Provider")

    application = _real_application(tmp_path, NeverCalledProvider())
    archive = application.components["session_archive"]
    now = datetime.now(timezone.utc)
    active_session = application.components["session"]
    active_session.add_user_message("active session must survive empty trash")
    active_id = archive.create(active_session, now=now - timedelta(minutes=10), suffix_factory=lambda: "zz99")
    archive.checkpoint(active_session, now=now - timedelta(minutes=10))

    def create_session(suffix, text, created):
        item = ChatSession()
        item.add_user_message(text)
        item.add_assistant_message("回答：" + text[:24])
        session_id = archive.create(item, now=created, suffix_factory=lambda: suffix)
        archive.checkpoint(item, now=created)
        return session_id

    old_question = "OLD_ARCHIVE 私密正文不应完整出现在列表标题中。" + "更长的提问内容" * 24
    old_id = create_session("aa11", old_question, now - timedelta(minutes=3))
    newer_id = create_session("bb22", "NEW_ARCHIVE", now - timedelta(minutes=1))
    foreign_root = tmp_path / "foreign"
    foreign_root.mkdir()
    foreign_archive = SessionArchive(foreign_root, sessions_root=archive.sessions_root)
    foreign = ChatSession()
    foreign.add_user_message("FOREIGN_ARCHIVE")
    foreign_id = foreign_archive.create(foreign, now=now, suffix_factory=lambda: "cc33")
    foreign_archive.checkpoint(foreign)

    app = create_web_app(application, port=8765, access_token="t" * 48)
    seen = []
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as ws:
            ws.send_json({"type": "auth", "token": "t" * 48})
            ws.receive_json(); ws.receive_json()

            ws.send_json({"type": "session.list", "request_id": "order-list-1"})
            listed = _wait_web_event(ws, lambda event: event["type"] == "session.listed" and
                                     event.get("request_id") == "order-list-1", seen)
            assert [row["session_id"] for row in listed["payload"]["sessions"][:2]] == [newer_id, old_id]

            ws.send_json({"type": "session.rename", "request_id": "rename-old", "session_id": old_id,
                          "title": "  人工标题  "})
            renamed = _wait_web_event(ws, lambda event: event["type"] == "session.renamed" and
                                      event.get("request_id") == "rename-old", seen)
            assert renamed["payload"] == {"session_id": old_id, "title": "人工标题"}
            ws.send_json({"type": "session.list", "request_id": "renamed-list"})
            renamed_list = _wait_web_event(ws, lambda event: event["type"] == "session.listed" and
                                           event.get("request_id") == "renamed-list", seen)
            assert [row["session_id"] for row in renamed_list["payload"]["sessions"][:2]] == [newer_id, old_id]
            assert next(row["title"] for row in renamed_list["payload"]["sessions"]
                        if row["session_id"] == old_id) == "人工标题"

            ws.send_json({"type": "session.trash", "request_id": "trash-active",
                          "session_id": active_session.session_id})
            active_rejected = _wait_web_event(ws, lambda event: event["type"] == "server.error" and
                                              event.get("request_id") == "trash-active", seen)
            assert active_rejected["payload"]["code"] == "session_is_active"
            assert (archive.sessions_root / f"{active_id}.jsonl").exists()

            ws.send_json({"type": "session.reorder", "request_id": "order-1", "session_id": old_id,
                          "before_session_id": newer_id})
            _wait_web_event(ws, lambda event: event["type"] == "session.reordered" and event.get("request_id") == "order-1", seen)
            ws.send_json({"type": "session.list", "request_id": "order-list-2"})
            listed = _wait_web_event(ws, lambda event: event["type"] == "session.listed" and
                                     event.get("request_id") == "order-list-2", seen)
            assert [row["session_id"] for row in listed["payload"]["sessions"][:2]] == [old_id, newer_id]
            ws.send_json({"type": "session.reorder", "request_id": "order-append", "session_id": old_id,
                          "before_session_id": None})
            _wait_web_event(ws, lambda event: event["type"] == "session.reordered" and
                            event.get("request_id") == "order-append", seen)
            assert [item.session_id for item in archive.list_recoverable()] == [newer_id, active_id, old_id]
            ws.send_json({"type": "session.reorder", "request_id": "order-restore", "session_id": old_id,
                          "before_session_id": newer_id})
            _wait_web_event(ws, lambda event: event["type"] == "session.reordered" and
                            event.get("request_id") == "order-restore", seen)

            ws.send_json({"type": "session.trash", "request_id": "trash-foreign", "session_id": foreign_id})
            rejected = _wait_web_event(ws, lambda event: event["type"] == "server.error" and
                                       event.get("request_id") == "trash-foreign", seen)
            assert rejected["payload"]["code"] == "session_not_found"
            assert (archive.sessions_root / f"{foreign_id}.jsonl").exists()

            ws.send_json({"type": "session.trash", "request_id": "trash-1", "session_id": old_id})
            _wait_web_event(ws, lambda event: event["type"] == "session.trashed" and event.get("request_id") == "trash-1", seen)
            # Locate the workspace-hashed trash directory without trusting a client path.
            trash_dir = next(path for path in archive.sessions_root.glob(".trash-*") if path.is_dir())
            trash_file = trash_dir / f"{old_id}.jsonl"
            assert not (archive.sessions_root / f"{old_id}.jsonl").exists() and trash_file.exists()
            ws.send_json({"type": "session.list", "request_id": "after-trash-list"})
            active_rows = _wait_web_event(ws, lambda event: event["type"] == "session.listed" and
                                          event.get("request_id") == "after-trash-list", seen)
            assert old_id not in {row["session_id"] for row in active_rows["payload"]["sessions"]}
            assert archive.restore(old_id).session is None
            original_active_id = application.components["session"].session_id
            ws.send_json({"type": "turn.submit", "request_id": "resume-trashed", "text": f"/resume {old_id}"})
            failed_resume = _wait_web_event(ws, lambda event: event["type"] == "command.error" and
                                            event.get("request_id") == "resume-trashed", seen)
            assert failed_resume["payload"]["code"] == "session_restore_failed"
            unchanged = _wait_web_event(ws, lambda event: event["type"] == "session.snapshot" and
                                        event.get("request_id") == "resume-trashed", seen)
            assert unchanged["session_id"] == original_active_id
            assert application.components["session"].session_id == original_active_id
            ws.send_json({"type": "session.trash.list", "request_id": "trash-list-1"})
            recycled = _wait_web_event(ws, lambda event: event["type"] == "session.trash_listed" and
                                       event.get("request_id") == "trash-list-1", seen)
            assert [row["session_id"] for row in recycled["payload"]["sessions"]] == [old_id]
            assert old_question not in json.dumps(recycled["payload"], ensure_ascii=False)
            assert len(recycled["payload"]["sessions"][0]["title"]) <= 64

            ws.send_json({"type": "session.trash.restore", "request_id": "restore-1", "session_id": old_id})
            _wait_web_event(ws, lambda event: event["type"] == "session.trash.restored" and event.get("request_id") == "restore-1", seen)
            assert (archive.sessions_root / f"{old_id}.jsonl").exists() and not trash_file.exists()
            assert archive.restore(old_id).session is not None

            ws.send_json({"type": "session.trash", "request_id": "trash-2", "session_id": old_id})
            _wait_web_event(ws, lambda event: event["type"] == "session.trashed" and event.get("request_id") == "trash-2", seen)
            ws.send_json({"type": "session.trash.delete", "request_id": "delete-1", "session_id": old_id})
            deleted = _wait_web_event(ws, lambda event: event["type"] == "session.trash.deleted" and
                                      event.get("request_id") == "delete-1", seen)
            assert deleted["payload"]["deleted_count"] == 1 and deleted["payload"]["failed_count"] == 0
            assert not trash_file.exists()

            ws.send_json({"type": "session.trash", "request_id": "trash-3", "session_id": newer_id})
            _wait_web_event(ws, lambda event: event["type"] == "session.trashed" and event.get("request_id") == "trash-3", seen)
            ws.send_json({"type": "session.trash.empty", "request_id": "empty-1"})
            emptied = _wait_web_event(ws, lambda event: event["type"] == "session.trash.deleted" and
                                      event.get("request_id") == "empty-1", seen)
            assert emptied["payload"]["deleted_count"] == 1 and emptied["payload"]["failed_count"] == 0
            assert not (archive.sessions_root / f"{newer_id}.jsonl").exists()
            # Empty trash does not touch a normal archive, another workspace, or its files.
            assert active_session.session_id == active_id
            assert (archive.sessions_root / f"{active_id}.jsonl").exists()
            assert (archive.sessions_root / f"{foreign_id}.jsonl").exists()


def test_web_trash_partial_delete_keeps_failed_archive_and_reports_actual_results(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from newcode.session import ChatSession
    from newcode.persistence import SessionArchive

    class NeverCalledProvider:
        def stream_chat(self, *args, **kwargs):
            raise AssertionError("session trash must not call Provider")

    application = _real_application(tmp_path, NeverCalledProvider())
    archive = application.components["session_archive"]
    created_ids = []
    for suffix in ("dd44", "ee55"):
        item = ChatSession(); item.add_user_message("safe title")
        session_id = archive.create(item, now=datetime.now(timezone.utc), suffix_factory=lambda suffix=suffix: suffix)
        archive.checkpoint(item)
        archive.move_to_trash(session_id)
        created_ids.append(session_id)
    trash_dir = next(path for path in archive.sessions_root.glob(".trash-*") if path.is_dir())
    failing_path = trash_dir / f"{created_ids[1]}.jsonl"
    original_unlink = Path.unlink

    def fail_one_archive(self, *args, **kwargs):
        if self == failing_path:
            raise PermissionError("controlled unlink failure")
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_one_archive)
    app = create_web_app(application, port=8765, access_token="t" * 48)
    seen = []
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as ws:
            ws.send_json({"type": "auth", "token": "t" * 48})
            ws.receive_json(); ws.receive_json()
            ws.send_json({"type": "session.trash.delete_many", "request_id": "partial-delete",
                          "session_ids": created_ids})
            result = _wait_web_event(ws, lambda event: event["type"] == "session.trash.deleted" and
                                     event.get("request_id") == "partial-delete", seen)
            assert result["payload"]["total_count"] == 2
            assert result["payload"]["deleted_count"] == 1 and result["payload"]["failed_count"] == 1
            assert result["payload"]["failed"] == [{"session_id": created_ids[1], "code": "session_archive_failed"}]
            assert not (trash_dir / f"{created_ids[0]}.jsonl").exists()
            assert failing_path.exists()
            assert [item.session_id for item in archive.list_trash()] == [created_ids[1]]
