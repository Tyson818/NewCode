"""Web 事件与会话的脱敏、限长投影。"""

from __future__ import annotations

import json
import hashlib
import re
from typing import Any

from newcode.agent.events import (
    AgentFinalAnswer, AgentStopped, AgentTextDelta, AgentToolCallStarted,
    AgentToolError, AgentToolResult,
)
from newcode.context.redaction import redact_text, redact_value
from newcode.persistence import MAX_SESSION_TITLE_CHARS
from newcode.session import ChatSession


_SECRET = re.compile(
    r"(?i)([\"']?[A-Za-z0-9_-]*(?:api[_-]?key|token|secret|password|authorization|cookie|credential)[A-Za-z0-9_-]*[\"']?\s*[:=]\s*[\"']?)[^\"'\s,;}]+"
)
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_URL_CREDENTIALS = re.compile(r"(?i)(https?://)[^/@\s:]+:[^/@\s]+@")
MAX_EVENT_TEXT = 8_000
MAX_DELTA_CHUNK_CHARS = 1_200
MAX_SNAPSHOT_MESSAGES = 80
MAX_SNAPSHOT_MESSAGE_CHARS = 32_000
MAX_SNAPSHOT_BYTES = 48 * 1024
MAX_SNAPSHOT_CHAT_BYTES = 38 * 1024
MAX_SNAPSHOT_TOOL_BYTES = 8 * 1024
MAX_SNAPSHOT_TOOL_RECORDS = 8
MAX_SNAPSHOT_TOOL_DETAIL_CHARS = 512
MAX_SESSION_LIST_ITEMS = 256
MAX_SESSION_LIST_BYTES = 48 * 1024


def safe_session_list(summaries: object, sensitive_values=()) -> dict[str, Any]:
    """Project safe archive summaries and cap their websocket size."""

    try:
        items = tuple(summaries)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        items = ()
    rows: list[dict[str, Any]] = []
    truncated = len(items) > MAX_SESSION_LIST_ITEMS
    for summary in items[:MAX_SESSION_LIST_ITEMS]:
        session_id = getattr(summary, "session_id", None)
        updated_at = getattr(summary, "updated_at", None)
        message_count = getattr(summary, "message_count", None)
        if (not isinstance(session_id, str) or re.fullmatch(r"\d{8}-\d{6}-[a-z0-9]{4}", session_id) is None
                or type(message_count) is not int or message_count < 0 or updated_at is None):
            continue
        title = safe_text(
            getattr(summary, "title", "\u5df2\u5f52\u6863\u4f1a\u8bdd"),
            sensitive_values,
            limit=MAX_SESSION_TITLE_CHARS,
        )
        updated = safe_text(updated_at.isoformat() if hasattr(updated_at, "isoformat") else updated_at,
                            sensitive_values, limit=64)
        row = {"session_id": session_id, "title": title, "updated_at": updated,
               "message_count": message_count}
        candidate = {"sessions": [*rows, row], "truncated": truncated}
        if len(json.dumps(candidate, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_SESSION_LIST_BYTES:
            truncated = True
            break
        rows.append(row)
    return {"sessions": rows, "truncated": truncated}


def safe_trash_list(summaries: object, sensitive_values=()) -> dict[str, Any]:
    """只公开当前工作区回收站的短标题、删除时间和消息数。"""

    try:
        items = tuple(summaries)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        items = ()
    rows: list[dict[str, Any]] = []
    truncated = len(items) > MAX_SESSION_LIST_ITEMS
    for summary in items[:MAX_SESSION_LIST_ITEMS]:
        session_id = getattr(summary, "session_id", None)
        deleted_at = getattr(summary, "deleted_at", None)
        message_count = getattr(summary, "message_count", None)
        if (not isinstance(session_id, str) or re.fullmatch(r"\d{8}-\d{6}-[a-z0-9]{4}", session_id) is None
                or type(message_count) is not int or message_count < 0 or deleted_at is None):
            continue
        title = safe_text(getattr(summary, "title", "已归档会话"), sensitive_values,
                          limit=MAX_SESSION_TITLE_CHARS)
        deleted = safe_text(deleted_at.isoformat() if hasattr(deleted_at, "isoformat") else deleted_at,
                            sensitive_values, limit=64)
        row = {"session_id": session_id, "title": title, "deleted_at": deleted,
               "message_count": message_count}
        candidate = {"sessions": [*rows, row], "truncated": truncated}
        if len(json.dumps(candidate, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_SESSION_LIST_BYTES:
            truncated = True
            break
        rows.append(row)
    return {"sessions": rows, "truncated": truncated, "total_count": len(items)}


def safe_text(value: object, sensitive_values=(), *, limit: int | None = MAX_EVENT_TEXT) -> str:
    text = redact_text(str(value), sensitive_values)
    text = _BEARER.sub("Bearer [REDACTED]", text)
    text = _SECRET.sub(r"\1[REDACTED]", text)
    text = _URL_CREDENTIALS.sub(r"\1[REDACTED]@", text)
    return text if limit is None else text[:limit]


def safe_text_chunks(value: object, sensitive_values=(), *, chunk_size: int = MAX_DELTA_CHUNK_CHARS) -> list[str]:
    """完整脱敏后切成保守小块，避免单个 WebSocket frame 超限。"""
    if chunk_size <= 0:
        raise ValueError("chunk_size_invalid")
    text = safe_text(value, sensitive_values, limit=None)
    return [text[index:index + chunk_size] for index in range(0, len(text), chunk_size)]


def safe_agent_event(event: object, sensitive_values=()) -> tuple[str, dict[str, Any]] | None:
    if isinstance(event, AgentTextDelta):
        return "assistant.delta", {"text": safe_text(event.text, sensitive_values)}
    if isinstance(event, AgentToolCallStarted):
        payload = {"tool_call_id": _safe_tool_call_id(event.tool_call.id), "tool_name": _safe_tool_name(event.tool_call.name)}
        if event.iteration is not None:
            payload["iteration"] = event.iteration
        return "tool.started", payload
    if isinstance(event, AgentToolResult):
        data = safe_text(json.dumps(redact_value(event.result.data, sensitive_values), ensure_ascii=False, default=str), sensitive_values, limit=1_200)
        payload = {"tool_call_id": _safe_tool_call_id(event.tool_call.id), "tool_name": _safe_tool_name(event.tool_call.name),
                   "ok": event.result.ok, "summary": data}
        if event.iteration is not None:
            payload["iteration"] = event.iteration
        return "tool.finished", payload
    if isinstance(event, AgentToolError):
        payload = {"tool_call_id": _safe_tool_call_id(event.tool_call.id) if event.tool_call else None,
                   "code": _safe_code(event.code), "message": safe_text(event.message, sensitive_values, limit=512),
                   "tool_name": _safe_tool_name(event.tool_call.name) if event.tool_call else "工具"}
        if event.iteration is not None:
            payload["iteration"] = event.iteration
        rule_id = event.details.get("matched_rule")
        if isinstance(rule_id, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", rule_id):
            payload["rule_id"] = rule_id
        return "tool.error", payload
    if isinstance(event, AgentFinalAnswer):
        return "assistant.final", {"content": safe_text(event.content, sensitive_values)}
    if isinstance(event, AgentStopped):
        reason = getattr(event.reason, "value", str(event.reason))
        code = {
            "user_cancelled": "turn_cancelled",
            "provider_error": "provider_error",
            "internal_error": "internal_error",
            "provider_output_truncated": "provider_output_truncated",
            "provider_content_filtered": "provider_content_filtered",
            "provider_finish_reason_unsupported": "provider_finish_reason_unsupported",
            "empty_response": "empty_response",
            "max_iterations": "max_iterations",
            "tool_error_limit": "tool_error_limit",
            "unknown_tool_limit": "unknown_tool_limit",
            "disallowed_tool_call": "disallowed_tool_call",
        }.get(reason, "turn_stopped")
        payload = {"code": code, "reason": safe_text(reason, limit=64)}
        if event.iteration is not None:
            payload["iteration"] = event.iteration
        if event.max_iterations is not None:
            payload["max_iterations"] = event.max_iterations
        if event.finish_reason:
            payload["finish_reason"] = safe_text(event.finish_reason, limit=64)
        return "turn.stopped", payload
    return None


def safe_session_snapshot(session: ChatSession, *, mode: str, busy: bool, sensitive_values=()) -> dict[str, Any]:
    messages = []
    tool_records = []
    tool_names: dict[str, str] = {}
    history_truncated = False
    for source_index in range(len(session.messages) - 1, -1, -1):
        message = session.messages[source_index]
        # 工具调用/结果仍完整留在 ChatSession 供模型续接；网页聊天只投影可读文本。
        if message.role == "assistant" and message.tool_calls:
            tool_names.update({call.id: call.name for call in message.tool_calls})
            continue
        if message.role == "tool" and message.tool_call_id:
            record = _snapshot_tool_record(message, tool_names, sensitive_values) if len(tool_records) < MAX_SNAPSHOT_TOOL_RECORDS else None
            if record is not None:
                tool_records.append(record)
            continue
        if message.role not in {"user", "assistant"}:
            continue
        content = safe_text(message.content or "", sensitive_values, limit=None)
        if not content.strip():
            continue
        if len(messages) >= MAX_SNAPSHOT_MESSAGES:
            history_truncated = True
            break
        truncated = len(content) > MAX_SNAPSHOT_MESSAGE_CHARS
        if truncated:
            history_truncated = True
        item = {
            "role": message.role,
            "content": content[:MAX_SNAPSHOT_MESSAGE_CHARS],
            "truncated": truncated,
            "message_id": _message_identity(session, source_index, message),
            "content_sha256": hashlib.sha256(content[:MAX_SNAPSHOT_MESSAGE_CHARS].encode("utf-8")).hexdigest(),
        }
        if message.request_id is not None:
            item["request_id"] = message.request_id
        messages.append(item)
    messages.reverse()
    tool_records.reverse()
    # 聊天与右侧工具详情各有独立预算，工具摘要不会消耗聊天历史预算。
    while len(json.dumps({"messages": messages}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_SNAPSHOT_CHAT_BYTES:
        if len(messages) > 1:
            messages.pop(0)
            history_truncated = True
        elif messages and len(messages[0]["content"]) > 64:
            messages[0]["content"] = messages[0]["content"][: max(64, len(messages[0]["content"]) // 2)]
            messages[0]["truncated"] = True
            messages[0]["content_sha256"] = hashlib.sha256(messages[0]["content"].encode("utf-8")).hexdigest()
            history_truncated = True
        else:
            break
    while len(json.dumps(tool_records, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_SNAPSHOT_TOOL_BYTES:
        if tool_records:
            tool_records.pop(0)
        else:
            break
    snapshot = {
        "session_id": session.session_id or "", "mode": mode, "busy": busy,
        "messages": messages, "tool_records": tool_records,
        "history_truncated": history_truncated,
    }
    # 快照预算按 UTF-8 字节计算；超限时先缩短聊天预览，尽量保留右侧工具详情。
    while len(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_SNAPSHOT_BYTES:
        if len(messages) > 1:
            messages.pop(0)
            history_truncated = True
        elif messages and len(messages[0]["content"]) > 64:
            messages[0]["content"] = messages[0]["content"][: max(64, len(messages[0]["content"]) // 2)]
            messages[0]["truncated"] = True
            messages[0]["content_sha256"] = hashlib.sha256(messages[0]["content"].encode("utf-8")).hexdigest()
            history_truncated = True
        elif tool_records:
            tool_records.pop(0)
        else:
            break
        snapshot["history_truncated"] = history_truncated
    return snapshot


def _snapshot_tool_record(message, tool_names: dict[str, str], sensitive_values) -> dict[str, Any] | None:
    try:
        result = json.loads(message.content or "")
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
        return None
    name = result.get("tool_name")
    if not isinstance(name, str) or not name:
        name = tool_names.get(message.tool_call_id or "", "工具")
    if result["ok"]:
        detail = json.dumps(redact_value(result.get("data")), ensure_ascii=False, default=str)
        status = "完成"
    else:
        error = result.get("error") if isinstance(result.get("error"), dict) else {}
        code = _safe_code(error.get("code", "tool_error"))
        detail = f"{code}：{error.get('message', '工具执行失败。')}"
        status = "失败"
    return {
        "tool_call_id": safe_text(message.tool_call_id, limit=128),
        "tool_name": safe_text(name, limit=128),
        "status": status,
        "detail": safe_text(detail, sensitive_values, limit=MAX_SNAPSHOT_TOOL_DETAIL_CHARS),
    }


def _message_identity(session: ChatSession, index: int, message) -> str:
    if isinstance(message.message_id, str) and 1 <= len(message.message_id) <= 128:
        return message.message_id
    # 旧会话没有 message_id；用 session scope 与消息位置生成稳定、非内容派生的 ID。
    session_digest = hashlib.sha256((session.session_id or "anonymous").encode("utf-8")).hexdigest()[:12]
    return f"legacy_{session_digest}_{index}_{message.role}"


def _safe_code(value: object) -> str:
    text = str(value)
    return text if re.fullmatch(r"[a-z0-9_-]{1,64}", text) else "tool_error"


def _safe_tool_call_id(value: str) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value) else "unknown_tool_call"


def _safe_tool_name(value: str) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value) else "tool"
