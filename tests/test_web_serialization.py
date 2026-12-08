import hashlib
import json

from newcode.session import ChatSession
from newcode.tools.types import ToolCall, ToolResult
from newcode.web.serialization import (
    MAX_SNAPSHOT_BYTES, MAX_SNAPSHOT_CHAT_BYTES, MAX_SNAPSHOT_MESSAGE_CHARS,
    MAX_SNAPSHOT_MESSAGES, MAX_SNAPSHOT_TOOL_BYTES,
    safe_session_snapshot,
)
from newcode.web.transport import MAX_EVENT_BYTES


def test_web_snapshot_hides_tool_exchange_but_keeps_session_pair_for_provider():
    session = ChatSession(session_id="session-1")
    session.add_user_message("读取文件")
    call = ToolCall("call-1", "read_file", {"path": "README.md"})
    session.add_assistant_tool_call(call)
    session.add_tool_result("call-1", ToolResult.success("read_file", {"content": "文件内容"}))
    session.add_assistant_message("文件内容如下。")

    snapshot = safe_session_snapshot(session, mode="do", busy=False)

    assert snapshot["messages"] == [
        {"role": "user", "content": "读取文件", "truncated": False,
         "message_id": "legacy_" + hashlib.sha256(b"session-1").hexdigest()[:12] + "_0_user",
         "content_sha256": hashlib.sha256("读取文件".encode()).hexdigest()},
        {"role": "assistant", "content": "文件内容如下。", "truncated": False,
         "message_id": "legacy_" + hashlib.sha256(b"session-1").hexdigest()[:12] + "_3_assistant",
         "content_sha256": hashlib.sha256("文件内容如下。".encode()).hexdigest()},
    ]
    assert snapshot["tool_records"] == [{
        "tool_call_id": "call-1", "tool_name": "read_file", "status": "完成",
        "detail": '{"content": "文件内容"}',
    }]
    # Web 展示是脱重投影，不能破坏后续模型所需的 tool-call/result 配对。
    provider_messages = session.to_provider_messages()
    assert [message["role"] for message in provider_messages] == ["user", "assistant", "tool", "assistant"]
    assert provider_messages[1]["tool_calls"][0]["id"] == "call-1"
    assert provider_messages[2]["tool_call_id"] == "call-1"


def test_web_snapshot_restores_failed_tool_record_without_showing_raw_json_in_chat():
    session = ChatSession(session_id="session-errors")
    session.add_user_message("写入 spec.md")
    session.add_assistant_tool_call(ToolCall("write-1", "write_file", {"path": "spec.md"}))
    session.add_tool_result("write-1", ToolResult.failure(
        "write_file", "permission_denied", "需要确认后才能写入。",
    ))
    session.add_assistant_message("没有确认工具结果，我无法断言文件已写入。")

    snapshot = safe_session_snapshot(session, mode="do", busy=False)

    assert snapshot["messages"][-1]["content"] == "没有确认工具结果，我无法断言文件已写入。"
    assert snapshot["tool_records"] == [{
        "tool_call_id": "write-1", "tool_name": "write_file", "status": "失败",
        "detail": "permission_denied：需要确认后才能写入。",
    }]
    assert "\"ok\": false" not in snapshot["messages"][-1]["content"]


def test_web_snapshot_is_bounded_for_multibyte_history():
    session = ChatSession(session_id="session-long")
    for index in range(20):
        session.add_user_message(f"用户消息-{index}-" + "中" * 512)
        session.add_assistant_message(f"回答-{index}-" + "中" * 512)
    session.add_assistant_message("最新长答复-" + "中" * 20_000)

    snapshot = safe_session_snapshot(session, mode="do", busy=False)

    import json
    assert len(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= MAX_SNAPSHOT_BYTES
    assert len(json.dumps({"type": "session.snapshot", "seq": 1, "payload": snapshot}, ensure_ascii=False).encode("utf-8")) <= MAX_EVENT_BYTES
    assert snapshot["messages"][-1]["role"] == "assistant"
    assert len(snapshot["messages"][-1]["content"]) > 512
    assert snapshot["messages"][-1]["truncated"] is True
    assert snapshot["history_truncated"] is True


def test_web_snapshot_keeps_user_and_final_text_outside_tool_message_window():
    session = ChatSession(session_id="session-2")
    session.add_user_message("请检查这个项目")
    for index in range(12):
        call_id = f"call-{index}"
        session.add_assistant_tool_call(ToolCall(call_id, "read_file", {"path": f"file-{index}.txt"}))
        session.add_tool_result(call_id, ToolResult.success("read_file", {"content": f"内容-{index}"}))
    session.add_assistant_message("检查完成，发现一个问题。")

    snapshot = safe_session_snapshot(session, mode="do", busy=False)

    assert snapshot["messages"] == [
        {"role": "user", "content": "请检查这个项目", "truncated": False,
         "message_id": "legacy_" + hashlib.sha256(b"session-2").hexdigest()[:12] + "_0_user",
         "content_sha256": hashlib.sha256("请检查这个项目".encode()).hexdigest()},
        {"role": "assistant", "content": "检查完成，发现一个问题。", "truncated": False,
         "message_id": "legacy_" + hashlib.sha256(b"session-2").hexdigest()[:12] + "_25_assistant",
         "content_sha256": hashlib.sha256("检查完成，发现一个问题。".encode()).hexdigest()},
    ]
    assert len(session.messages) == 26


def test_web_snapshot_budget_is_fourfold_and_reports_older_history_omission():
    session = ChatSession(session_id="session-budget")
    for index in range(55):
        session.add_user_message(f"用户问题-{index}")
        session.add_assistant_message(f"回答-{index}")

    snapshot = safe_session_snapshot(session, mode="do", busy=False)

    assert MAX_SNAPSHOT_MESSAGES == 4 * 20
    assert len(snapshot["messages"]) == MAX_SNAPSHOT_MESSAGES
    assert snapshot["messages"][0]["content"] == "用户问题-15"
    assert snapshot["messages"][-1]["content"] == "回答-54"
    assert snapshot["history_truncated"] is True


def test_web_snapshot_supports_long_document_preview_with_coordinated_event_bound():
    session = ChatSession(session_id="session-document")
    session.add_user_message("请阅读文档")
    session.add_assistant_message("文档内容：" + "段落内容。" * 4_000)

    snapshot = safe_session_snapshot(session, mode="do", busy=False)
    encoded_event = json.dumps(
        {"type": "session.snapshot", "seq": 1, "payload": snapshot},
        ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")

    assert MAX_SNAPSHOT_MESSAGE_CHARS == 4 * 8_000
    assert len(snapshot["messages"][-1]["content"]) > 8_000
    assert snapshot["messages"][-1]["truncated"] is True
    assert snapshot["history_truncated"] is True
    assert len(encoded_event) <= MAX_EVENT_BYTES


def test_tool_details_remain_a_separate_bounded_projection_and_do_not_consume_message_count():
    session = ChatSession(session_id="session-tool-budget")
    session.add_user_message("用户问题")
    for index in range(12):
        call_id = f"detail-{index}"
        session.add_assistant_tool_call(ToolCall(call_id, "read_file", {"path": f"doc-{index}.md"}))
        session.add_tool_result(call_id, ToolResult.success("read_file", {"content": f"文档段落-{index}"}))
    session.add_assistant_message("已完成阅读。")

    snapshot = safe_session_snapshot(session, mode="do", busy=False)

    assert [message["role"] for message in snapshot["messages"]] == ["user", "assistant"]
    assert len(snapshot["tool_records"]) == 8
    assert all(len(record["detail"]) <= 512 for record in snapshot["tool_records"])
    assert len(json.dumps({"messages": snapshot["messages"]}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= MAX_SNAPSHOT_CHAT_BYTES
    assert len(json.dumps(snapshot["tool_records"], ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= MAX_SNAPSHOT_TOOL_BYTES


def test_session_list_projects_only_safe_metadata_and_marks_bounded_truncation():
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from newcode.web.serialization import MAX_SESSION_LIST_BYTES, safe_session_list

    # 使用符合归档格式的唯一 ID；超长安全元数据触发事件字节上限。
    base_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = []
    for index in range(400):
        updated = base_time - timedelta(seconds=index)
        rows.append(SimpleNamespace(
            session_id=f"{updated:%Y%m%d-%H%M%S}-{index % 36:04x}",
            title="t" * 112 + "secret-marker", updated_at="u" * 64, message_count=index,
            body="private body", path="C:/private",
        ))
    result = safe_session_list(rows, ("secret-marker",))
    encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    event = {"type": "session.listed", "seq": 1, "request_id": "list-1",
             "session_id": "20261208-123456-ab12", "payload": result}
    assert result["truncated"] is True
    assert 0 < len(result["sessions"]) <= 256
    assert len(result["sessions"]) < 256
    assert set(result["sessions"][0]) == {"session_id", "title", "updated_at", "message_count"}
    assert "secret-marker" not in result["sessions"][0]["title"]
    assert "private body" not in encoded.decode("utf-8")
    assert "C:/private" not in encoded.decode("utf-8")
    assert len(encoded) <= MAX_SESSION_LIST_BYTES
    assert len(json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= MAX_EVENT_BYTES


def test_trash_projection_exposes_only_short_title_deleted_time_and_count():
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from newcode.web.serialization import MAX_SESSION_LIST_BYTES, safe_trash_list

    result = safe_trash_list((SimpleNamespace(
        session_id="20261208-120000-ab12", title="安全短标题" * 20,
        deleted_at=datetime(2026, 12, 8, 12, tzinfo=timezone.utc), message_count=4,
        body="private body", path="C:/private/archive.jsonl",
    ),), ("private",))
    encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    assert set(result["sessions"][0]) == {"session_id", "title", "deleted_at", "message_count"}
    assert len(result["sessions"][0]["title"]) <= 64
    assert "private body" not in encoded and "C:/private" not in encoded
    assert len(encoded.encode("utf-8")) <= MAX_SESSION_LIST_BYTES
