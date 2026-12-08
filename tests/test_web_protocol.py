import json

import pytest

from newcode.web.protocol import EventSequencer, ProtocolError, parse_client_message


def test_protocol_accepts_fixed_messages_and_rejects_extra_fields():
    assert parse_client_message('{"type":"turn.submit","request_id":"r-1","text":"hello"}').fields["text"] == "hello"
    for message in (
        {"type": "turn.submit", "request_id": "r", "text": "x", "workspace_root": "C:/"},
        {"type": "permission.respond", "request_id": "r", "confirmation_id": "c", "tool_call_id": "t", "choice": "y"},
        {"type": "unknown"},
    ):
        with pytest.raises(ProtocolError):
            parse_client_message(json.dumps(message))
    with pytest.raises(ProtocolError, match="web_message_invalid"):
        parse_client_message('{"type":"connection.ping","type":"auth","token":"x"}')
    with pytest.raises(ProtocolError, match="web_message_invalid"):
        parse_client_message('{"type":"permission.respond","request_id":"r","confirmation_id":"c","tool_call_id":"t","choice":[]}')


def test_protocol_bounds_input_and_validates_request_id():
    with pytest.raises(ProtocolError, match="request_id_invalid"):
        parse_client_message('{"type":"turn.submit","request_id":"../x","text":"x"}')
    with pytest.raises(ProtocolError, match="web_input_too_large"):
        parse_client_message(json.dumps({"type": "turn.submit", "request_id": "r", "text": "x" * 16_001}))
    with pytest.raises(ProtocolError, match="web_input_too_large"):
        parse_client_message(" " * (64 * 1024 + 1))


def test_event_sequence_is_monotonic_and_envelope_is_fixed():
    sequencer = EventSequencer()
    first = sequencer.envelope("turn.accepted", {}, request_id="r", session_id="s")
    second = sequencer.envelope("assistant.final", {
        "content": "ok", "message_id": "msg_1", "stream_id": "r:1", "content_bytes": 2,
        "chunk_count": 0, "content_sha256": "a" * 64,
    }, request_id="r", session_id="s")
    assert first["seq"] == 1 and second["seq"] == 2
    assert set(first) == {"type", "seq", "request_id", "session_id", "payload"}
    with pytest.raises(ProtocolError, match="web_message_invalid"):
        sequencer.envelope("assistant.delta", {"text": "ok", "api_key": "must-not-appear"}, request_id="r")
    with pytest.raises(ProtocolError, match="web_message_invalid"):
        sequencer.envelope("assistant.delta", {"text": "orphaned"})


def test_session_snapshot_requires_explicit_history_truncation_status():
    sequencer = EventSequencer()
    event = sequencer.envelope("session.snapshot", {
        "session_id": "s1", "mode": "do", "busy": False,
        "messages": [], "tool_records": [], "history_truncated": True,
    })
    assert event["payload"]["history_truncated"] is True
    with pytest.raises(ProtocolError, match="web_message_invalid"):
        sequencer.envelope("session.snapshot", {
            "session_id": "s1", "mode": "do", "busy": False,
            "messages": [], "tool_records": [],
        })


def test_terminal_stream_events_validate_identity_sequence_and_lengths():
    sequencer = EventSequencer()
    delta = sequencer.envelope("assistant.delta", {
        "text": "一块", "stream_id": "r1:2", "chunk_index": 0,
    }, request_id="r1", session_id="s1")
    final = sequencer.envelope("assistant.final", {
        "content": "", "message_id": "msg_final", "stream_id": "r1:2",
        "content_bytes": 6, "chunk_count": 1, "content_sha256": "a" * 64, "finish_reason": "stop",
    }, request_id="r1", session_id="s1")
    state = sequencer.envelope("session.state", {
        "busy": False, "end_reason": "completed", "message_id": "msg_final",
        "output_bytes": 6, "output_sha256": "a" * 64, "finish_reason": "stop",
    }, request_id="r1", session_id="s1")

    assert [delta["seq"], final["seq"], state["seq"]] == [1, 2, 3]
    with pytest.raises(ProtocolError, match="web_message_invalid"):
        sequencer.envelope("assistant.delta", {"text": "x", "stream_id": "r1:2", "chunk_index": -1})
    with pytest.raises(ProtocolError, match="web_message_invalid"):
        sequencer.envelope("assistant.final", {"content": "x" * 1_201})
    with pytest.raises(ProtocolError, match="web_message_invalid"):
        sequencer.envelope("assistant.final", {"content": "ok", "content_sha256": "not-a-digest"})


def test_turn_stop_validates_iteration_budget_and_tool_diagnostic_fields():
    sequencer = EventSequencer()
    stopped = sequencer.envelope("turn.stopped", {
        "code": "max_iterations", "reason": "max_iterations", "iteration": 24, "max_iterations": 24,
    }, request_id="r1")
    tool_error = sequencer.envelope("tool.error", {
        "tool_call_id": "call-1", "tool_name": "write_file", "code": "permission_denied",
        "message": "拒绝", "iteration": 8, "rule_id": "workspace.write",
    }, request_id="r1")

    assert stopped["payload"]["iteration"] == stopped["payload"]["max_iterations"] == 24
    assert tool_error["payload"]["rule_id"] == "workspace.write"
    for payload in (
        {"code": "max_iterations", "reason": "max_iterations", "iteration": 65, "max_iterations": 24},
        {"code": "max_iterations", "reason": "max_iterations", "iteration": 24, "max_iterations": 0},
    ):
        with pytest.raises(ProtocolError, match="web_message_invalid"):
            sequencer.envelope("turn.stopped", payload, request_id="r1")


def test_permission_feedback_events_are_request_scoped_and_expiry_is_bounded():
    sequencer = EventSequencer()
    accepted = sequencer.envelope(
        "permission.accepted",
        {"confirmation_id": "confirm-1", "tool_call_id": "call-1"},
        request_id="request-1", session_id="session-1",
    )
    stale = sequencer.envelope(
        "server.error",
        {"code": "confirmation_stale", "confirmation_id": "confirm-1", "tool_call_id": "call-1"},
        request_id="request-1", session_id="session-1",
    )
    assert accepted["request_id"] == stale["request_id"] == "request-1"
    assert accepted["payload"]["confirmation_id"] == stale["payload"]["confirmation_id"]

    with pytest.raises(ProtocolError, match="web_message_invalid"):
        sequencer.envelope("permission.accepted", {"confirmation_id": "confirm-1", "tool_call_id": "call-1"})
    for expiry in (-1, 121, True):
        with pytest.raises(ProtocolError, match="web_message_invalid"):
            sequencer.envelope("permission.required", {
                "confirmation_id": "confirm-1", "tool_call_id": "call-1", "tool_name": "write_file",
                "risk": "high", "summary": "安全摘要", "expires_in_seconds": expiry,
            }, request_id="request-1", session_id="session-1")
