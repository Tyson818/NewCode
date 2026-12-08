from types import SimpleNamespace
from threading import Event

from fastapi.testclient import TestClient

from newcode.agent.events import AgentStopped
from newcode.agent.loop import StopReason
from newcode.application import ApplicationService
from newcode.permissions.types import PermissionMode
from newcode.session import ChatSession
from newcode.web.app import create_web_app


def _app_components():
    return ApplicationService(
        provider=object(), session=ChatSession(session_id="20261020-120000-ab12"),
        registry=object(), tool_context=SimpleNamespace(workspace_root=".", sensitive_values=()),
        config=SimpleNamespace(permission_mode=PermissionMode.DEFAULT), permission_rules=object(),
        session_archive=object(), memory_service=object(), mcp_status_summary="",
        subagent_provider_factory=None,
    )


def test_busy_cancel_disconnect_and_shutdown_keep_owner_until_worker_stops(monkeypatch):
    import newcode.cli

    entered = Event()
    release = Event()
    cancel_flags = []
    def blocked_run(_provider, _session, **kwargs):
        try:
            kwargs["input_func"]("ignored")
        except EOFError:
            return 0
        cancel = kwargs["cancel_flag_provider"]()
        cancel_flags.append(cancel)
        entered.set()
        release.wait(3)
        kwargs["agent_event_sink"](AgentStopped(StopReason.USER_CANCELLED, "cancelled"))
        try:
            kwargs["input_func"]("ignored")
        except EOFError:
            return 0
    monkeypatch.setattr(newcode.cli, "run_conversation", blocked_run)

    application = _app_components()
    cleaned = []
    application.register_cleanup("owned", lambda: cleaned.append("closed"), order=10)
    web_app = create_web_app(application, port=8765, access_token="t" * 48)
    runtime = web_app.state.runtime
    try:
        with TestClient(web_app) as client:
            with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
                websocket.send_json({"type": "auth", "token": "t" * 48})
                websocket.receive_json()
                websocket.receive_json()
                websocket.send_json({"type": "turn.submit", "request_id": "slow-1", "text": "wait"})
                assert websocket.receive_json()["type"] == "turn.accepted"
                assert websocket.receive_json()["type"] == "message.user"
                assert entered.wait(1)
                websocket.send_json({"type": "turn.submit", "request_id": "slow-2", "text": "busy"})
                assert websocket.receive_json()["payload"]["code"] == "session_busy"
                websocket.send_json({"type": "connection.ping"})
                assert websocket.receive_json()["type"] == "connection.pong"
                websocket.send_json({"type": "turn.cancel", "request_id": "slow-1"})
                assert cancel_flags[0].is_set()
                assert runtime.is_busy
            # WebSocket disconnect 也只请求取消，不提前释放 worker 或资源 owner。
            assert cancel_flags[0].is_set()
            assert runtime.is_busy
            assert runtime.shutdown(0.01) is False
            assert application.components.get("web_deferred_cleanup") is True
            assert cleaned == []
        release.set()
        assert runtime._worker_stopped.wait(2)
        assert cleaned == ["closed"]
    finally:
        release.set()


def test_worker_exception_is_sanitized_and_owner_cleanup_runs_once(monkeypatch):
    import newcode.cli

    secret_marker = "exception-secret-marker"
    def broken_run(_provider, _session, **kwargs):
        kwargs["input_func"]("ignored")
        raise RuntimeError(secret_marker)
    monkeypatch.setattr(newcode.cli, "run_conversation", broken_run)
    application = _app_components()
    cleanup = []
    def failing_cleanup():
        cleanup.append("failed")
        raise RuntimeError("cleanup-sensitive-marker")
    application.register_cleanup("broken", failing_cleanup, order=1)
    application.register_cleanup("owned", lambda: cleanup.append("closed"), order=2)
    app = create_web_app(application, port=8765, access_token="t" * 48)
    events = []
    with TestClient(app) as client:
        with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
            websocket.send_json({"type": "auth", "token": "t" * 48})
            websocket.receive_json()
            websocket.receive_json()
            websocket.send_json({"type": "turn.submit", "request_id": "err-1", "text": "break"})
            while not any(event["type"] == "server.error" for event in events):
                events.append(websocket.receive_json())
            assert events[-1]["payload"]["code"] == "web_start_failed"
            assert secret_marker not in str(events)
    assert cleanup == ["failed", "closed"]
    assert len(application.cleanup_failures) == 1


def test_reconnect_shows_busy_id_without_replaying_inflight_events(monkeypatch):
    import newcode.cli

    entered = Event()
    release = Event()
    def running_service(_provider, _session, **kwargs):
        from newcode.agent.events import AgentFinalAnswer, AgentTextDelta
        try:
            kwargs["input_func"]("ignored")
        except EOFError:
            return 0
        entered.set()
        release.wait(3)
        kwargs["agent_event_sink"](AgentTextDelta("not replayed"))
        kwargs["agent_event_sink"](AgentFinalAnswer("not replayed"))
        try:
            kwargs["input_func"]("ignored")
        except EOFError:
            return 0
    monkeypatch.setattr(newcode.cli, "run_conversation", running_service)
    application = _app_components()
    app = create_web_app(application, port=8765, access_token="t" * 48)
    runtime = app.state.runtime
    try:
        with TestClient(app) as client:
            with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as first:
                first.send_json({"type": "auth", "token": "t" * 48})
                first.receive_json()
                first.receive_json()
                first.send_json({"type": "turn.submit", "request_id": "inflight-1", "text": "work"})
                first.receive_json()
                first.receive_json()
                assert entered.wait(1)
            with client.websocket_connect("/ws", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as second:
                second.send_json({"type": "auth", "token": "t" * 48})
                ready = second.receive_json()
                snapshot = second.receive_json()
                assert ready["payload"]["busy"] is True
                assert ready["payload"]["active_request_id"] == "inflight-1"
                assert snapshot["type"] == "session.snapshot"
                release.set()
                status = second.receive_json()
                snapshot_after = second.receive_json()
                assert status["type"] == "session.state" and status["payload"]["busy"] is False
                assert snapshot_after["type"] == "session.snapshot"
                assert runtime.shutdown(0.5) is True
    finally:
        release.set()
