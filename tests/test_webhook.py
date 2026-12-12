from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
import json
import secrets
import time

from fastapi.testclient import TestClient
import pytest

from newcode.application import ApplicationService
from newcode.permissions.loader import load_permission_rules
from newcode.permissions.types import PermissionMode
from newcode.persistence import SessionArchive
from newcode.session import ChatSession
from newcode.tools.registry import create_default_registry
from newcode.tools.types import ToolContext
from newcode.web.app import create_web_app
from newcode.web.webhook import WEBHOOK_PATH


SECRET = "local-test-webhook-secret-do-not-use-in-production-0123456789"
HOST = {"Host": "127.0.0.1:8765"}


class _Memory:
    def submit(self, _messages):
        return True

    def shutdown(self, **_kwargs):
        return None


class _TextProvider:
    def __init__(self, answer: str = "fake answer", *, started: Event | None = None, release: Event | None = None):
        self.answer = answer
        self.started = started
        self.release = release
        self.calls = 0

    def stream_chat(self, _messages, tools=None, allow_tool_calls=True):
        from newcode.providers.base import TextDelta
        self.calls += 1
        if self.started is not None:
            self.started.set()
        if self.release is not None:
            self.release.wait(3)
        yield TextDelta(self.answer)


class _WriteThenTextProvider:
    def __init__(self):
        self.calls = 0

    def stream_chat(self, _messages, tools=None, allow_tool_calls=True):
        from newcode.providers.base import TextDelta, ToolCallEvent
        from newcode.tools.types import ToolCall
        self.calls += 1
        if self.calls == 1:
            arguments = {"path": "webhook-created.txt", "content": "must not be written"}
            yield ToolCallEvent([ToolCall("webhook-tool-1", "write_file", arguments, json.dumps(arguments))])
        else:
            yield TextDelta("request finished safely")


def _application(tmp_path: Path, provider):
    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    workspace.mkdir(parents=True, exist_ok=True)
    home.mkdir(exist_ok=True)
    sessions = home / ".newcode" / "sessions"
    archive = SessionArchive(workspace, sessions_root=sessions)
    session = ChatSession()
    archive.create(session)
    context = ToolContext(workspace_root=workspace, sensitive_values=())
    return ApplicationService(
        provider=provider,
        session=session,
        registry=create_default_registry(),
        tool_context=context,
        config=SimpleNamespace(permission_mode=PermissionMode.DEFAULT),
        permission_rules=load_permission_rules(workspace, user_global_path=home / ".newcode" / "permissions.yaml"),
        session_archive=archive,
        memory_service=_Memory(),
        mcp_status_summary="MCP 未配置。",
        subagent_provider_factory=None,
        agent_user_home=home,
    )


def _client(monkeypatch, tmp_path, provider):
    import newcode.cli
    monkeypatch.setenv("NEWCODE_WEBHOOK_SECRET", SECRET)
    application = _application(tmp_path, provider)
    app = create_web_app(application, port=8765, access_token="web-access-token-for-tests-123456")
    return TestClient(app, base_url="http://127.0.0.1:8765"), app, application


def _signed_headers(app, *, key="delivery-1", nonce=None, timestamp=None, body=b'{"input":"hello"}'):
    nonce = nonce or secrets.token_hex(16)
    timestamp = timestamp or str(int(time.time()))
    signature = app.state.webhook.authenticator.sign(
        method="POST", path=WEBHOOK_PATH, timestamp=timestamp, nonce=nonce, key=key, body=body,
    )
    return {
        **HOST,
        "Content-Type": "application/json",
        "Idempotency-Key": key,
        "X-NewCode-Timestamp": timestamp,
        "X-NewCode-Nonce": nonce,
        "X-NewCode-Signature": signature,
    }


def _post(client, app, *, key="delivery-1", nonce=None, body=b'{"input":"hello"}'):
    return client.post(WEBHOOK_PATH, content=body, headers=_signed_headers(app, key=key, nonce=nonce, body=body))


def test_webhook_rejects_cli_exit_and_keeps_worker_available(monkeypatch, tmp_path):
    provider = _TextProvider()
    client, app, _ = _client(monkeypatch, tmp_path, provider)
    with client:
        assert _post(client, app, body=b'{"input":" exit "}').status_code == 422
        assert provider.calls == 0
        assert _post(client, app).status_code == 200
        assert provider.calls == 1


def test_webhook_receipt_survives_rename_switch_trash_and_restore(monkeypatch, tmp_path):
    provider = _TextProvider()
    client, app, application = _client(monkeypatch, tmp_path, provider)
    with client:
        archive = application.components["session_archive"]
        original = application.components["session"]
        archive.rename_title(original.session_id, "测试标题")
        first = _post(client, app)
        assert first.status_code == 200
        assert application.components["active_permission_manager"] is application.components["permission_manager"]
        assert app.state.runtime.submit("switch", "/clear")
        deadline = time.monotonic() + 3
        while app.state.runtime.is_busy and time.monotonic() < deadline:
            time.sleep(0.01)
        active = application.components["session"]
        assert active is not original
        summary = archive.move_to_trash(original.session_id, active_session_id=active.session_id)
        assert summary.title == "测试标题"
        assert not archive.permanently_delete(original.session_id).success
        assert _post(client, app).json() == first.json()
        archive.restore_from_trash(original.session_id)
        assert _post(client, app).json() == first.json()
        assert provider.calls == 1


# 五类课程流程：正常请求、无效输入、不匹配路径、人为错误、随后读取持久数据。
def test_course_normal_request_runs_shared_agentloop_and_saved_data_can_be_reopened(monkeypatch, tmp_path):
    provider = _TextProvider("result from fake AgentLoop")
    client, app, application = _client(monkeypatch, tmp_path, provider)
    with client:
        first_headers = _signed_headers(app, timestamp=str(int(time.time()) - 1))
        response = client.post(WEBHOOK_PATH, content=b'{"input":"hello"}', headers=first_headers)
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "completed"
        assert response.json()["answer"] == "result from fake AgentLoop"
        assert provider.calls == 1

        retry_headers = _signed_headers(app, key=first_headers["Idempotency-Key"])
        assert retry_headers["X-NewCode-Nonce"] != first_headers["X-NewCode-Nonce"]
        duplicate = client.post(WEBHOOK_PATH, content=b'{"input":"hello"}', headers=retry_headers)
        assert duplicate.status_code == 200
        assert duplicate.json() == response.json()
        assert provider.calls == 1

    restarted_provider = _TextProvider("must not be called after restart")
    restarted_client, restarted_app, _restarted_application = _client(monkeypatch, tmp_path, restarted_provider)
    with restarted_client:
        after_restart = _post(restarted_client, restarted_app)
    assert after_restart.status_code == 200
    assert after_restart.json() == response.json()
    assert restarted_provider.calls == 0

    archive = SessionArchive(
        application.components["tool_context"].workspace_root,
        sessions_root=application.components["session_archive"].sessions_root,
    )
    receipt = archive.find_webhook_receipt(__import__("hashlib").sha256(b"delivery-1").hexdigest())
    restored = archive.restore(application.components["session"].session_id)
    assert receipt is not None and receipt[1]["status"] == "completed"
    assert any(message.content == "result from fake AgentLoop" for message in restored.session.messages)


def test_course_invalid_input_auth_replay_and_extra_fields_have_zero_execution(monkeypatch, tmp_path):
    provider = _TextProvider()
    client, app, _application_service = _client(monkeypatch, tmp_path, provider)
    with client:
        bad_signature = _signed_headers(app)
        bad_signature["X-NewCode-Signature"] = "0" * 64
        assert client.post(WEBHOOK_PATH, content=b'{"input":"hello"}', headers=bad_signature).status_code == 401

        invalid_body = b'{"input":"hello","workspace_root":"C:/private"}'
        invalid = client.post(WEBHOOK_PATH, content=invalid_body,
                              headers=_signed_headers(app, key="bad-body", body=invalid_body))
        assert invalid.status_code == 422 and invalid.json()["error"] == "webhook_payload_invalid"
        duplicate_fields = b'{"input":"first","input":"second"}'
        duplicate = client.post(WEBHOOK_PATH, content=duplicate_fields,
                                headers=_signed_headers(app, key="duplicate-fields", body=duplicate_fields))
        assert duplicate.status_code == 422 and duplicate.json()["error"] == "webhook_payload_invalid"
        assert provider.calls == 0

        replay_nonce = "a" * 32
        replay_headers = _signed_headers(app, key="replay", nonce=replay_nonce)
        first = client.post(WEBHOOK_PATH, content=b'{"input":"hello"}', headers=replay_headers)
        assert first.status_code == 200
        replay = client.post(WEBHOOK_PATH, content=b'{"input":"hello"}', headers=replay_headers)
        assert replay.status_code == 401 and replay.json()["error"] == "webhook_auth_failed"
        assert provider.calls == 1


def test_course_unmatched_path_returns_explicit_error_without_execution(monkeypatch, tmp_path):
    provider = _TextProvider()
    client, _app, _application_service = _client(monkeypatch, tmp_path, provider)
    with client:
        response = client.post("/api/webhook/v1/wrong", content=b'{"input":"hello"}', headers=HOST)
    assert response.status_code == 404
    assert response.json()["error"] == "webhook_path_not_found"
    assert provider.calls == 0


def test_course_injected_archive_failure_is_safe_and_later_request_works(monkeypatch, tmp_path):
    provider = _TextProvider("still works")
    client, _app, application = _client(monkeypatch, tmp_path, provider)
    archive = application.components["session_archive"]
    original = archive.complete_webhook_receipt
    failures = {"remaining": 1}

    def fail_once(*args, **kwargs):
        if failures["remaining"]:
            failures["remaining"] -= 1
            raise OSError("sensitive path /private/home and secret=" + SECRET)
        return original(*args, **kwargs)

    archive.complete_webhook_receipt = fail_once
    with client:
        failed = _post(client, _app, key="fault-injected")
        assert failed.status_code == 409
        assert failed.json()["error"] == "webhook_outcome_unknown"
        assert SECRET not in failed.text and "/private/home" not in failed.text
        assert not _app.state.runtime.is_busy

        archive.complete_webhook_receipt = original
        succeeded = _post(client, _app, key="later-valid")
        assert succeeded.status_code == 200 and succeeded.json()["answer"] == "still works"
        assert provider.calls == 2


def test_idempotency_concurrent_same_key_and_different_body_never_duplicate(monkeypatch, tmp_path):
    started, release = Event(), Event()
    provider = _TextProvider(started=started, release=release)
    client, app, _application_service = _client(monkeypatch, tmp_path, provider)
    with client:
        with ThreadPoolExecutor(max_workers=1) as executor:
            first_future = executor.submit(_post, client, app, key="race-key")
            assert started.wait(2)
            duplicate = _post(client, app, key="race-key")
            conflict_body = b'{"input":"different"}'
            conflict = _post(client, app, key="race-key", body=conflict_body)
            assert duplicate.status_code == 409
            assert conflict.status_code == 409 and conflict.json()["error"] == "idempotency_conflict"
            release.set()
            assert first_future.result(timeout=3).status_code == 200
    assert provider.calls == 1


def test_web_busy_gate_is_shared_and_does_not_queue_webhook(monkeypatch, tmp_path):
    started, release = Event(), Event()
    provider = _TextProvider(started=started, release=release)
    client, app, _application_service = _client(monkeypatch, tmp_path, provider)
    with client:
        runtime = app.state.runtime
        assert runtime.submit("web-inflight", "ordinary web request")
        assert started.wait(2)
        response = _post(client, app, key="while-web-busy")
        assert response.status_code == 409 and response.json()["error"] == "session_busy"
        assert provider.calls == 1
        release.set()


def test_timeout_cancels_cooperatively_keeps_busy_and_marks_unknown(monkeypatch, tmp_path):
    import newcode.web.webhook as webhook_module

    monkeypatch.setattr(webhook_module, "EXECUTION_TIMEOUT_SECONDS", 0.05)
    started, release = Event(), Event()
    provider = _TextProvider(started=started, release=release)
    client, app, _application_service = _client(monkeypatch, tmp_path, provider)
    with client:
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(_post, client, app, key="will-timeout")
            assert started.wait(2)
            timed_out = future.result(timeout=2)
        assert timed_out.status_code == 504
        assert timed_out.json()["status"] == "outcome_unknown"
        assert app.state.runtime.is_busy
        busy = _post(client, app, key="must-not-queue")
        assert busy.status_code == 409 and busy.json()["error"] == "session_busy"
        unknown = _post(client, app, key="will-timeout")
        assert unknown.status_code == 409 and unknown.json()["error"] == "webhook_outcome_unknown"
        assert provider.calls == 1
        release.set()
        deadline = time.monotonic() + 2
        while app.state.runtime.is_busy and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not app.state.runtime.is_busy


def test_confirmation_required_is_noninteractive_and_executor_has_zero_side_effect(monkeypatch, tmp_path):
    provider = _WriteThenTextProvider()
    client, _app, application = _client(monkeypatch, tmp_path, provider)
    workspace = Path(application.components["tool_context"].workspace_root)
    with client:
        response = _post(client, _app, key="confirmation-deny")
    assert response.status_code == 200
    assert not (workspace / "webhook-created.txt").exists()
    assert provider.calls == 2


def test_webhook_does_not_borrow_or_destroy_existing_web_session_allow(monkeypatch, tmp_path):
    from newcode.permissions.normalizer import build_permission_request
    from newcode.tools.types import ToolCall

    provider = _WriteThenTextProvider()
    client, app, application = _client(monkeypatch, tmp_path, provider)
    workspace = Path(application.components["tool_context"].workspace_root)
    with client:
        permission_manager = application.components["permission_manager"]
        request = build_permission_request(
            ToolCall("seed-call", "write_file", {"path": "webhook-created.txt", "content": "x"}, "{}"),
            application.components["tool_context"], permission_manager.mode,
            application.components["registry"].get("write_file"),
        )
        permission_manager._session_rules.add_allow_for_request(request)
        response = _post(client, app, key="isolated-permission")
        assert response.status_code == 200
        assert len(permission_manager.session_rules.rules) == 1
    assert not (workspace / "webhook-created.txt").exists()
    assert provider.calls == 2


def test_webhook_permission_scope_is_request_local_during_concurrent_observation(monkeypatch, tmp_path):
    from newcode.permissions.types import PermissionDecisionValue
    from newcode.permissions.normalizer import build_permission_request
    from newcode.tools.types import ToolCall

    started, release = Event(), Event()
    provider = _TextProvider("isolated scope", started=started, release=release)
    client, app, application = _client(monkeypatch, tmp_path, provider)
    with client:
        base_manager = application.components["permission_manager"]
        tool = application.components["registry"].get("write_file")
        call = ToolCall("scope-check", "write_file", {"path": "scope.txt", "content": "x"}, "{}")
        permission_request = build_permission_request(call, application.components["tool_context"], base_manager.mode, tool)
        base_manager._session_rules.add_allow_for_request(permission_request)

        runtime = app.state.runtime
        original_submit = runtime.submit
        captured = []

        def capture_submit(request_id, text, *, permission_manager=None):
            captured.append(permission_manager)
            return original_submit(request_id, text, permission_manager=permission_manager)

        runtime.submit = capture_submit
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(_post, client, app, key="isolated-scope")
            assert started.wait(2)
            assert len(base_manager.session_rules.rules) == 1
            assert captured and captured[0] is not base_manager
            assert captured[0].session_rules.rules == ()
            assert base_manager.check(call, application.components["tool_context"], tool).decision is PermissionDecisionValue.ALLOW
            assert captured[0].check(call, application.components["tool_context"], tool).decision is PermissionDecisionValue.DENY
            release.set()
            assert future.result(timeout=3).status_code == 200
    assert base_manager.session_rules.rules


def test_webhook_receipt_capacity_fails_closed_with_safe_diagnostic(monkeypatch, tmp_path, caplog):
    import newcode.persistence as persistence

    monkeypatch.setattr(persistence, "MAX_WEBHOOK_RECEIPTS", 0)
    provider = _TextProvider()
    client, app, _application_service = _client(monkeypatch, tmp_path, provider)
    with client:
        response = _post(client, app, key="capacity-secret-key")
    assert response.status_code == 503
    assert response.json() == {"status": "rejected", "error": "webhook_receipt_capacity"}
    assert provider.calls == 0
    assert "webhook_receipt_capacity" in caplog.text
    assert "capacity-secret-key" not in caplog.text


def test_real_loopback_uvicorn_webhook_course_flows(monkeypatch, tmp_path):
    import socket
    from threading import Thread

    import httpx
    import uvicorn

    provider = _TextProvider("loopback fake response")
    application = _application(tmp_path, provider)
    token = "loopback-web-access-token-123456"
    monkeypatch.setenv("NEWCODE_WEBHOOK_SECRET", SECRET)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    port = sock.getsockname()[1]
    app = create_web_app(application, port=port, access_token=token)
    server = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False))
    thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 8
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started
        base_url = f"http://127.0.0.1:{port}"
        with httpx.Client(base_url=base_url, trust_env=False, timeout=5) as client:
            # 正常请求：实际 TCP 路径进入共享 AgentLoop，并返回可核对答案。
            body = b'{"input":"loopback question"}'
            headers = _signed_headers(app, key="loopback-normal", body=body)
            headers["Host"] = f"127.0.0.1:{port}"
            response = client.post(WEBHOOK_PATH, content=body, headers=headers)
            assert response.status_code == 200
            assert response.json()["answer"] == "loopback fake response"
            assert provider.calls == 1

            # 无效认证：Provider 调用数不增加。
            invalid = _signed_headers(app, key="loopback-invalid")
            invalid["Host"] = f"127.0.0.1:{port}"
            invalid["X-NewCode-Signature"] = "0" * 64
            assert client.post(WEBHOOK_PATH, content=b'{"input":"x"}', headers=invalid).status_code == 401
            assert provider.calls == 1

            # 不匹配路径：固定错误，零执行。
            wrong = client.post("/api/webhook/v1/not-turn", content=b'{"input":"x"}',
                                headers={"Host": f"127.0.0.1:{port}"})
            assert wrong.status_code == 404 and wrong.json()["error"] == "webhook_path_not_found"
            assert provider.calls == 1

            # 人为归档错误：结果标为 unknown，随后新请求仍可完成。
            archive = application.components["session_archive"]
            original = archive.complete_webhook_receipt
            archive.complete_webhook_receipt = lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError(SECRET))
            fault_body = b'{"input":"fault injection"}'
            fault_headers = _signed_headers(app, key="loopback-fault", body=fault_body)
            fault_headers["Host"] = f"127.0.0.1:{port}"
            fault = client.post(WEBHOOK_PATH, content=fault_body, headers=fault_headers)
            assert fault.status_code == 409 and fault.json()["error"] == "webhook_outcome_unknown"
            assert SECRET not in fault.text
            archive.complete_webhook_receipt = original

            later_body = b'{"input":"after fault"}'
            later_headers = _signed_headers(app, key="loopback-later", body=later_body)
            later_headers["Host"] = f"127.0.0.1:{port}"
            later = client.post(WEBHOOK_PATH, content=later_body, headers=later_headers)
            assert later.status_code == 200 and later.json()["answer"] == "loopback fake response"
            assert provider.calls == 3

        # 后续读取：全新 archive 实例从原 JSONL 读回 transcript 与完成收据。
        restored = SessionArchive(
            application.components["tool_context"].workspace_root,
            sessions_root=application.components["session_archive"].sessions_root,
        ).restore(application.components["session"].session_id)
        assert any(message.content == "loopback fake response" for message in restored.session.messages)
        assert restored.session.session_id == application.components["session"].session_id
    finally:
        server.should_exit = True
        thread.join(3)
        sock.close()
        assert not thread.is_alive()


def test_restart_converts_running_receipt_to_unknown_and_never_replays(monkeypatch, tmp_path):
    provider = _TextProvider()
    client, _app, application = _client(monkeypatch, tmp_path, provider)
    archive = application.components["session_archive"]
    key_hash = __import__("hashlib").sha256(b"restart-key").hexdigest()
    archive.reserve_webhook_receipt(application.components["session"], key_hash, {
        "body_digest": __import__("hashlib").sha256(b'{"input":"hello"}').hexdigest(),
        "status": "running", "request_id": "1" * 32,
        "updated_at": "2026-10-21T00:00:00+00:00",
    })
    # lifespan 将遗留 running 改为 outcome_unknown；相同请求不可再次进入 AgentLoop。
    with client:
        response = _post(client, _app, key="restart-key")
    assert response.status_code == 409 and response.json()["error"] == "webhook_outcome_unknown"
    assert provider.calls == 0


def test_webhook_secret_is_redacted_from_response_and_archive(monkeypatch, tmp_path):
    provider = _TextProvider(SECRET)
    client, _app, application = _client(monkeypatch, tmp_path, provider)
    workspace = str(application.components["tool_context"].workspace_root)
    provider.answer = SECRET + " local path " + workspace
    with client:
        response = _post(client, _app, key="redact-answer")
    assert response.status_code == 200
    assert SECRET not in response.text
    assert workspace not in response.text
    path = application.components["session_archive"].sessions_root / f"{application.components['session'].session_id}.jsonl"
    assert SECRET not in path.read_text(encoding="utf-8")
    assert workspace not in path.read_text(encoding="utf-8")


def test_authenticator_rejects_expired_signature_without_consuming_nonce():
    import hashlib
    import hmac
    from newcode.web.webhook import WebhookAuthenticator

    clock = lambda: 1_700_000_000.0
    auth = WebhookAuthenticator(SECRET, clock=clock)
    body = b'{"input":"x"}'
    timestamp = "1699999699"
    nonce = "b" * 32
    signature = auth.sign(method="POST", path=WEBHOOK_PATH, timestamp=timestamp, nonce=nonce,
                          key="k1", body=body)
    body_digest = hashlib.sha256(body).hexdigest()
    expected = hmac.new(
        SECRET.encode("utf-8"),
        f"POST{WEBHOOK_PATH}{timestamp}{nonce}k1{body_digest}".encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    assert signature == expected
    assert not auth.authenticate(method="POST", path=WEBHOOK_PATH, timestamp=timestamp, nonce=nonce,
                                 key="k1", signature=signature, body=body)
    timestamp = "1700000000"
    signature = auth.sign(method="POST", path=WEBHOOK_PATH, timestamp=timestamp, nonce=nonce,
                          key="k1", body=body)
    assert auth.authenticate(method="POST", path=WEBHOOK_PATH, timestamp=timestamp, nonce=nonce,
                             key="k1", signature=signature, body=body)


def test_webhook_is_disabled_without_secret_and_large_body_is_rejected(monkeypatch, tmp_path):
    monkeypatch.delenv("NEWCODE_WEBHOOK_SECRET", raising=False)
    provider = _TextProvider()
    application = _application(tmp_path, provider)
    app = create_web_app(application, port=8765, access_token="web-access-token-for-tests-123456")
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        disabled = client.post(WEBHOOK_PATH, content=b"{}", headers=HOST)
        assert disabled.status_code == 503 and disabled.json()["error"] == "webhook_disabled"

    monkeypatch.setenv("NEWCODE_WEBHOOK_SECRET", SECRET)
    provider2 = _TextProvider()
    client2, app2, _application2 = _client(monkeypatch, tmp_path / "larger", provider2)
    body = b'{"input":"' + b"x" * (64 * 1024) + b'"}'
    with client2:
        too_large = client2.post(WEBHOOK_PATH, content=body,
                                 headers=_signed_headers(app2, key="oversize", body=body))
    assert too_large.status_code == 422 and too_large.json()["error"] == "webhook_payload_invalid"
    assert provider2.calls == 0
