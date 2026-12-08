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


def test_invalid_fixed_schema_carries_only_safe_request_id_for_rejection_feedback():
    with pytest.raises(ProtocolError, match="web_message_invalid") as caught:
        parse_client_message('{"type":"session.trash","request_id":"trash-1",'
                             '"session_id":"20261208-120000-ab12","path":"C:/private"}')
    assert caught.value.request_id == "trash-1"
    with pytest.raises(ProtocolError, match="web_message_invalid") as invalid_id:
        parse_client_message('{"type":"session.trash","request_id":"../secret",'
                             '"session_id":"20261208-120000-ab12","path":"C:/private"}')
    assert invalid_id.value.request_id is None


def test_protocol_bounds_input_and_validates_request_id():
    with pytest.raises(ProtocolError, match="request_id_invalid"):
        parse_client_message('{"type":"turn.submit","request_id":"../x","text":"x"}')
    with pytest.raises(ProtocolError, match="web_input_too_large"):
        parse_client_message(json.dumps({"type": "turn.submit", "request_id": "r", "text": "x" * 16_001}))
    with pytest.raises(ProtocolError, match="web_input_too_large"):
        parse_client_message(" " * (64 * 1024 + 1))


def test_session_list_request_and_response_are_correlated_and_strict():
    assert parse_client_message('{"type":"session.list","request_id":"list-1"}').type == "session.list"
    with pytest.raises(ProtocolError, match="request_id_invalid"):
        parse_client_message('{"type":"session.list","request_id":"../bad"}')
    sequencer = EventSequencer()
    event = sequencer.envelope("session.listed", {
        "sessions": [{"session_id": "20261208-120000-ab12", "title": "已归档会话",
                      "updated_at": "2026-12-08T12:00:00+00:00", "message_count": 3}],
        "truncated": False,
    }, request_id="list-1", session_id="20261208-120001-cd34")
    assert event["request_id"] == "list-1"
    assert event["payload"]["sessions"][0]["message_count"] == 3
    for rows in (
        [{"session_id": "../../outside", "title": "x", "updated_at": "now", "message_count": 0}],
        [{"session_id": "20261208-120000-ab12", "title": "x", "updated_at": "now", "message_count": True}],
    ):
        with pytest.raises(ProtocolError, match="web_message_invalid"):
            sequencer.envelope("session.listed", {"sessions": rows, "truncated": False},
                               request_id="list-1", session_id="20261208-120001-cd34")
    with pytest.raises(ProtocolError, match="web_message_invalid"):
        sequencer.envelope("session.listed", {"sessions": [], "truncated": False})


def test_session_reorder_and_trash_protocol_accepts_only_ids_and_bounded_results():
    for message in (
        {"type": "session.rename", "request_id": "n1", "session_id": "20261208-120000-ab12", "title": "新标题"},
        {"type": "session.reorder", "request_id": "o1", "session_id": "20261208-120000-ab12", "before_session_id": None},
        {"type": "session.trash.list", "request_id": "t1"},
        {"type": "session.trash", "request_id": "t2", "session_id": "20261208-120000-ab12"},
        {"type": "session.trash.restore", "request_id": "t3", "session_id": "20261208-120000-ab12"},
        {"type": "session.trash.delete", "request_id": "t4", "session_id": "20261208-120000-ab12"},
        {"type": "session.trash.delete_many", "request_id": "t5", "session_ids": ["20261208-120000-ab12"]},
        {"type": "session.trash.empty", "request_id": "t6"},
    ):
        assert parse_client_message(json.dumps(message)).fields == message
    for message in (
        {"type": "session.rename", "request_id": "n", "session_id": "20261208-120000-ab12", "title": "  "},
        {"type": "session.rename", "request_id": "n", "session_id": "20261208-120000-ab12", "title": "x" * 65},
        {"type": "session.rename", "request_id": "n", "session_id": "20261208-120000-ab12", "title": "a\nb"},
        {"type": "session.rename", "request_id": "n", "session_id": "20261208-120000-ab12", "title": "x", "path": "C:/private"},
        {"type": "session.trash", "request_id": "t", "session_id": "../../secret"},
        {"type": "session.reorder", "request_id": "r", "session_id": "20261208-120000-ab12",
         "before_session_id": "../../outside"},
        {"type": "session.trash", "request_id": "t", "session_id": "20261208-120000-ab12", "path": "C:/private"},
        {"type": "session.trash.delete_many", "request_id": "t", "session_ids": ["20261208-120000-ab12"] * 2},
    ):
        with pytest.raises(ProtocolError):
            parse_client_message(json.dumps(message))

    renamed = EventSequencer().envelope("session.renamed", {
        "session_id": "20261208-120000-ab12", "title": "新标题",
    }, request_id="n1", session_id="20261208-120001-cd34")
    assert renamed["payload"] == {"session_id": "20261208-120000-ab12", "title": "新标题"}
    with pytest.raises(ProtocolError, match="web_message_invalid"):
        EventSequencer().envelope("session.renamed", {
            "session_id": "20261208-120000-ab12", "title": " x ",
        }, request_id="n1", session_id="20261208-120001-cd34")

    sequencer = EventSequencer()
    listed = sequencer.envelope("session.trash_listed", {
        "sessions": [{"session_id": "20261208-120000-ab12", "title": "短标题",
                      "deleted_at": "2026-12-08T12:00:00+00:00", "message_count": 2}],
        "truncated": False, "total_count": 1,
    }, request_id="trash-list", session_id="20261208-120001-cd34")
    assert listed["payload"]["sessions"][0]["title"] == "短标题"
    assert listed["payload"]["total_count"] == 1
    with pytest.raises(ProtocolError):
        sequencer.envelope("session.trash_listed", {"sessions": [], "truncated": False, "total_count": -1},
                           request_id="trash-list", session_id="20261208-120001-cd34")
    deleted = sequencer.envelope("session.trash.deleted", {
        "total_count": 2, "deleted_count": 1, "failed_count": 1,
        "deleted_session_ids": ["20261208-120000-ab12"],
        "failed": [{"session_id": "20261208-120001-cd34", "code": "session_archive_failed"}],
        "truncated": False,
    }, request_id="delete", session_id="20261208-120002-ef56")
    assert deleted["payload"]["deleted_count"] == 1
    with pytest.raises(ProtocolError):
        sequencer.envelope("session.trash.deleted", {
            "total_count": 2, "deleted_count": 2, "failed_count": 0,
            "deleted_session_ids": ["../../bad"], "failed": [], "truncated": False,
        }, request_id="delete", session_id="20261208-120002-ef56")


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
