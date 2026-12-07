from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from threading import Event, Thread
import time

import pytest

from newcode.application import (
    ApplicationService,
    ConfirmationBinding,
    ConversationController,
    SynchronousConfirmationBroker,
)
from newcode.commands.dispatcher import CommandDispatcher
from newcode.commands.registry import CommandRegistry
from newcode.commands.types import (
    CommandCategory,
    CommandDefinition,
    CommandOutcome,
    CommandOutcomeKind,
    CommandParseKind,
)
from newcode.commands.ui import FakeUIControl
from newcode.permissions.types import (
    ConfirmationScope,
    PermissionDecision,
    PermissionDecisionValue,
    PermissionLayer,
    PermissionMode,
    PermissionRequest,
    RiskLevel,
)


def _permission_pair():
    request = PermissionRequest(
        tool_name="write_file",
        original_args={"path": "note.txt"},
        normalized_args={"relative_path": "note.txt"},
        workspace_root=Path("."),
        mode=PermissionMode.DEFAULT,
    )
    decision = PermissionDecision(
        decision=PermissionDecisionValue.REQUIRE_CONFIRMATION,
        tool_name="write_file",
        reason="needs confirmation",
        risk_level=RiskLevel.MEDIUM,
        matched_rule=None,
        layer=PermissionLayer.PERMISSION_MODE,
    )
    return request, decision


def test_application_service_closes_each_owner_once_and_continues_after_failure():
    calls = []
    service = ApplicationService()

    def broken():
        calls.append("hook")
        raise RuntimeError("do not leak this detail")

    service.register_cleanup("hook", broken, order=30)
    service.register_cleanup("memory", lambda: calls.append("memory"), order=40)
    service.register_cleanup("mcp", lambda: calls.append("mcp"), order=60)
    service.close_through(order=50)
    service.close()

    assert calls == ["hook", "memory", "mcp"]
    assert service.is_closed("hook")
    assert len(service.cleanup_failures) == 1
    assert service.cleanup_failures[0].resource == "hook"
    assert service.cleanup_failures[0].code == "cleanup_failed"


def test_application_service_rejects_duplicate_cleanup_owner():
    service = ApplicationService()
    service.register_cleanup("memory", lambda: None, order=1)
    with pytest.raises(ValueError, match="cleanup_owner_duplicate"):
        service.register_cleanup("memory", lambda: None, order=1)


def test_controller_routes_text_commands_and_unknown_slash_without_terminal_or_provider():
    called = []

    def local_handler(runtime, parsed, ui):
        called.append((runtime, parsed.invoked_name))
        ui.info("local result")
        return CommandOutcome(CommandOutcomeKind.HANDLED)

    registry = CommandRegistry((
        CommandDefinition(
            name="/local",
            description="local test",
            usage="/local",
            category=CommandCategory.LOCAL,
            handler=local_handler,
        ),
    ))
    ui = FakeUIControl()
    controller = ConversationController(CommandDispatcher(registry))
    runtime_builds = []

    text = controller.submit(
        "please help",
        runtime=lambda: runtime_builds.append("built"),
        ui=ui,
    )
    command = controller.submit(
        "/local",
        runtime=lambda: runtime_builds.append("built") or object(),
        ui=ui,
    )
    unknown = controller.submit(
        "/unknown",
        runtime=lambda: runtime_builds.append("unexpected"),
        ui=ui,
    )

    assert text.parse_kind is CommandParseKind.TEXT
    assert text.outcome == CommandOutcome(CommandOutcomeKind.AI_INPUT, ai_input="please help")
    assert command.outcome.kind is CommandOutcomeKind.HANDLED
    assert len(called) == 1 and called[0][1] == "/local"
    assert unknown.outcome.kind is CommandOutcomeKind.HANDLED
    assert ui.errors == [("command_unknown", "未知命令。输入 /help 查看可用命令。")]
    assert runtime_builds == ["built"]


def test_controller_forwards_agent_loop_mode_and_cancellation_without_wrapping_events():
    marker = object()

    class Loop:
        def run(self, text, *, mode, cancel_flag):
            assert (text, mode, cancel_flag) == ("task", "plan", marker)
            yield marker

    assert list(ConversationController.run_agent_input(
        Loop(), "task", mode="plan", cancel_flag=marker
    )) == [marker]


@pytest.mark.parametrize(
    ("choice", "allowed", "scope"),
    [
        ("n", False, ConfirmationScope.ONCE),
        ("o", True, ConfirmationScope.ONCE),
        ("s", True, ConfirmationScope.SESSION),
    ],
)
def test_confirmation_broker_accepts_one_exact_bound_response(choice, allowed, scope):
    captured = []
    requested = Event()

    def make_binding(_request, _decision, confirmation_id):
        return ConfirmationBinding("req-1", confirmation_id, "call-1", "session-1", 7)

    broker = SynchronousConfirmationBroker(
        binding_provider=make_binding,
        request_sink=lambda binding, _request, _decision: (captured.append(binding), requested.set()),
        timeout_seconds=1,
    )
    request, decision = _permission_pair()
    result_holder = []
    worker = Thread(target=lambda: result_holder.append(broker.confirm(request, decision)))
    worker.start()
    assert requested.wait(1)
    binding = captured[0]

    assert not broker.respond(replace(binding, request_id="stale-request"), choice)
    assert broker.respond(binding, choice)
    assert not broker.respond(binding, choice)
    worker.join(1)

    assert not worker.is_alive()
    assert result_holder[0].allowed is allowed
    assert result_holder[0].scope is scope


def test_confirmation_broker_timeout_and_close_fail_closed_and_stale_reply_is_rejected():
    captured = []
    requested = Event()
    broker = SynchronousConfirmationBroker(
        binding_provider=lambda _r, _d, confirmation_id: ConfirmationBinding(
            "req", confirmation_id, "call", "session", 2
        ),
        request_sink=lambda binding, _r, _d: (captured.append(binding), requested.set()),
        timeout_seconds=0.03,
    )
    request, decision = _permission_pair()
    results = []
    worker = Thread(target=lambda: results.append(broker.confirm(request, decision)))
    worker.start()
    assert requested.wait(1)
    worker.join(1)
    assert not worker.is_alive()
    assert results[0].allowed is False
    assert not broker.respond(captured[0], "s")

    pending = Event()
    closed = SynchronousConfirmationBroker(
        binding_provider=lambda _r, _d, confirmation_id: ConfirmationBinding(
            "req", confirmation_id, "call", "session", 2
        ),
        request_sink=lambda _b, _r, _d: pending.set(),
        timeout_seconds=1,
    )
    results.clear()
    worker = Thread(target=lambda: results.append(closed.confirm(request, decision)))
    worker.start()
    assert pending.wait(1)
    closed.close()
    worker.join(1)
    assert not worker.is_alive()
    assert results[0].allowed is False


def test_confirmation_broker_fails_closed_when_runtime_binding_is_missing():
    sink_calls = []
    broker = SynchronousConfirmationBroker(
        binding_provider=lambda _request, _decision, _confirmation_id: None,
        request_sink=lambda *_args: sink_calls.append("sent"),
        timeout_seconds=0.01,
    )
    request, decision = _permission_pair()
    result = broker.confirm(request, decision)

    assert result.allowed is False
    assert result.scope is ConfirmationScope.ONCE
    assert sink_calls == []


def test_confirmation_broker_response_race_accepts_exactly_one_choice_and_bounds_safe_diagnostics():
    from threading import Barrier

    captured = []
    requested = Event()
    broker = SynchronousConfirmationBroker(
        binding_provider=lambda _r, _d, confirmation_id: ConfirmationBinding(
            "req-1", confirmation_id, "call-1", "session-1", 1
        ),
        request_sink=lambda binding, _r, _d: (captured.append(binding), requested.set()),
        timeout_seconds=1,
        diagnostic_limit=8,
    )
    request, decision = _permission_pair()
    result_holder = []
    worker = Thread(target=lambda: result_holder.append(broker.confirm(request, decision)))
    worker.start()
    assert requested.wait(1)
    binding = captured[0]
    gate = Barrier(3)
    results = []
    responders = [
        Thread(target=lambda choice=choice: (gate.wait(), results.append((choice, broker.respond(binding, choice)))) )
        for choice in ("o", "n")
    ]
    for responder in responders:
        responder.start()
    gate.wait()
    for responder in responders:
        responder.join(1)
    worker.join(1)

    assert not worker.is_alive()
    assert sum(accepted for _choice, accepted in results) == 1
    assert result_holder[0].allowed is (next(choice for choice, accepted in results if accepted) != "n")
    assert not broker.respond(binding, "s")
    diagnostics = broker.diagnostics
    assert len(diagnostics) <= 8
    assert {row.event for row in diagnostics} >= {"requested", "accepted", "resolved", "rejected"}
    assert all(row.reason and "secret" not in row.reason for row in diagnostics)
    assert all(set(row.__dataclass_fields__) == {"event", "confirmation_id", "request_id", "tool_call_id", "reason"}
               for row in diagnostics)
    assert all(row.confirmation_id == binding.confirmation_id for row in diagnostics)


def test_confirmation_broker_reports_remaining_original_deadline_without_extending_it():
    captured = []
    requested = Event()
    broker = SynchronousConfirmationBroker(
        binding_provider=lambda _r, _d, confirmation_id: ConfirmationBinding(
            "req-ttl", confirmation_id, "call-ttl", "session-ttl", 2
        ),
        request_sink=lambda binding, _r, _d: (captured.append(binding), requested.set()),
        timeout_seconds=0.5,
    )
    request, decision = _permission_pair()
    worker = Thread(target=lambda: broker.confirm(request, decision))
    worker.start()
    assert requested.wait(1)
    binding = captured[0]
    first = broker.remaining_seconds(binding)
    time.sleep(0.02)
    second = broker.remaining_seconds(binding)
    assert 0 < second < first <= 0.5
    broker.reject_pending()
    worker.join(1)
    assert broker.remaining_seconds(binding) == 0
