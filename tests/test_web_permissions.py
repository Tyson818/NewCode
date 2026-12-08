from pathlib import Path

from newcode.application import ConfirmationBinding, SynchronousConfirmationBroker
from newcode.permissions.normalizer import build_permission_request
from newcode.permissions.types import (
    ConfirmationResult, ConfirmationScope, PermissionDecision, PermissionDecisionValue,
    PermissionLayer, PermissionMode, PermissionRequest, RiskLevel,
)
from newcode.tools.types import ToolCall, ToolContext
from newcode.web.transport import WebConversationRuntime


def _decision():
    return PermissionDecision(PermissionDecisionValue.REQUIRE_CONFIRMATION, "write_file", "confirm",
                              RiskLevel.HIGH, None, PermissionLayer.HITL_CONFIRMATION)


def test_permission_request_carries_only_trusted_tool_call_id():
    request = build_permission_request(ToolCall("call-17", "write_file", {"path": "x"}),
                                      ToolContext(workspace_root=Path.cwd()), PermissionMode.DEFAULT)
    assert request.tool_call_id == "call-17"
    missing = build_permission_request(type("Call", (), {"name": "write_file", "arguments": {}})(),
                                       ToolContext(workspace_root=Path.cwd()), PermissionMode.DEFAULT)
    assert missing.tool_call_id is None


def test_broker_rejects_wrong_request_tool_scope_duplicate_and_stale_binding():
    bindings = []
    def make_binding(_request, _decision, confirmation_id):
        binding = ConfirmationBinding("r", confirmation_id, "call", "session", 4)
        bindings.append(binding)
        return binding
    broker = SynchronousConfirmationBroker(
        binding_provider=make_binding,
        request_sink=lambda *_: None,
        timeout_seconds=0.5,
    )
    request = PermissionRequest("write_file", {}, {}, Path.cwd(), PermissionMode.DEFAULT, "call")
    result_holder = []
    import threading
    thread = threading.Thread(target=lambda: result_holder.append(broker.confirm(request, _decision())))
    thread.start()
    import time
    deadline = time.monotonic() + 1
    while broker.current_binding() is None and time.monotonic() < deadline:
        time.sleep(0.001)
    binding = broker.current_binding()
    assert binding is not None
    assert not broker.respond_client(request_id="other", confirmation_id="c", tool_call_id="call",
                                     session_id="session", generation=4, choice="o")
    assert not broker.respond_client(request_id="r", confirmation_id="c", tool_call_id="wrong",
                                     session_id="session", generation=4, choice="o")
    assert not broker.respond_client(request_id="r", confirmation_id="c", tool_call_id="call",
                                     session_id="session", generation=3, choice="o")
    assert broker.respond(binding, "o")
    thread.join(1)
    assert result_holder == [ConfirmationResult(True, ConfirmationScope.ONCE, "Allowed once by UI confirmation.")]
    assert not broker.respond(binding, "s")


def test_disconnect_rejects_pending_confirmation_without_permanent_close():
    broker = SynchronousConfirmationBroker(binding_provider=lambda _r, _d, confirmation_id: ConfirmationBinding("r", confirmation_id, "call", "session", 1),
                                           request_sink=lambda *_: None, timeout_seconds=0.5)
    request = PermissionRequest("write_file", {}, {}, Path.cwd(), PermissionMode.DEFAULT, "call")
    import threading
    result_holder = []
    thread = threading.Thread(target=lambda: result_holder.append(broker.confirm(request, _decision())))
    thread.start()
    import time
    deadline = time.monotonic() + 1
    while broker.current_binding() is None and time.monotonic() < deadline:
        time.sleep(0.001)
    broker.reject_pending()
    thread.join(1)
    assert len(result_holder) == 1 and result_holder[0].allowed is False
    assert broker.current_binding() is None


def test_confirmation_timeout_fails_closed():
    broker = SynchronousConfirmationBroker(
        binding_provider=lambda _r, _d, confirmation_id: ConfirmationBinding("r", confirmation_id, "call", "session", 1),
        request_sink=lambda *_: None,
        timeout_seconds=0.01,
    )
    request = PermissionRequest("write_file", {}, {}, Path.cwd(), PermissionMode.DEFAULT, "call")
    result = broker.confirm(request, _decision())
    assert not result.allowed


def test_web_permission_summary_shows_operation_and_actual_session_scope_without_secret():
    transport = object.__new__(WebConversationRuntime)
    transport.sensitive_values = ("test-secret-value",)
    request = PermissionRequest(
        tool_name="replace_in_file",
        original_args={"path": "src/app.py", "old_text": "old", "new_text": "test-secret-value"},
        normalized_args={"workspace_root": "/private/workspace", "relative_path": "src/app.py"},
        workspace_root=Path("/private/workspace"),
        mode=PermissionMode.DEFAULT,
        tool_call_id="call-1",
    )
    decision = PermissionDecision(
        PermissionDecisionValue.REQUIRE_CONFIRMATION,
        "replace_in_file",
        "需要确认",
        RiskLevel.MEDIUM,
        None,
        PermissionLayer.PERMISSION_MODE,
    )

    summary = transport._safe_permission_summary(request, decision)

    assert "本次操作：工具 replace_in_file" in summary
    assert "src/app.py" in summary
    assert "相对路径完全相同" in summary
    assert "不是目录或任务级授权" in summary
    assert "test-secret-value" not in summary
    assert "/private/workspace" not in summary
