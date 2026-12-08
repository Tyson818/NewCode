"""严格、版本化的 WebSocket 消息契约。"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any


MAX_FRAME_BYTES = 64 * 1024
MAX_INPUT_CHARS = 16_000
REQUEST_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}\Z", re.ASCII)


class ProtocolError(ValueError):
    def __init__(self, code: str, *, request_id: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        # 只有符合固定 request_id 语法的值才可用于把拒绝反馈关联到等待中的 UI 操作。
        self.request_id = request_id if isinstance(request_id, str) and REQUEST_ID_RE.fullmatch(request_id) else None


@dataclass(frozen=True)
class ClientMessage:
    type: str
    fields: dict[str, Any]


_FIELDS = {
    "auth": {"type", "token"},
    "turn.submit": {"type", "request_id", "text"},
    "session.list": {"type", "request_id"},
    "session.rename": {"type", "request_id", "session_id", "title"},
    "session.reorder": {"type", "request_id", "session_id", "before_session_id"},
    "session.trash.list": {"type", "request_id"},
    "session.trash": {"type", "request_id", "session_id"},
    "session.trash.restore": {"type", "request_id", "session_id"},
    "session.trash.delete": {"type", "request_id", "session_id"},
    "session.trash.delete_many": {"type", "request_id", "session_ids"},
    "session.trash.empty": {"type", "request_id"},
    "permission.respond": {"type", "request_id", "confirmation_id", "tool_call_id", "choice"},
    "turn.cancel": {"type", "request_id"},
    "connection.ping": {"type"},
}

_SERVER_FIELDS = {
    "connection.ready": ({"protocol_version", "busy", "active_request_id"}, {"protocol_version", "busy"}),
    "session.snapshot": ({"session_id", "mode", "busy", "messages", "tool_records", "history_truncated"}, {"session_id", "mode", "busy", "messages", "tool_records", "history_truncated"}),
    "session.listed": ({"sessions", "truncated"}, {"sessions", "truncated"}),
    "session.trash_listed": ({"sessions", "truncated", "total_count"}, {"sessions", "truncated", "total_count"}),
    "session.reordered": ({"session_id"}, {"session_id"}),
    "session.renamed": ({"session_id", "title"}, {"session_id", "title"}),
    "session.trashed": ({"session_id"}, {"session_id"}),
    "session.trash.restored": ({"session_id"}, {"session_id"}),
    "session.trash.deleted": ({"total_count", "deleted_count", "failed_count", "deleted_session_ids", "failed", "truncated"},
                               {"total_count", "deleted_count", "failed_count", "deleted_session_ids", "failed", "truncated"}),
    "session.state": ({"busy", "mode", "cancel_requested", "active_request_id", "end_reason", "message_id", "output_bytes", "output_sha256", "finish_reason"}, {"busy"}),
    "turn.accepted": (set(), set()),
    "turn.rejected": ({"code"}, {"code"}),
    "message.user": ({"text"}, {"text"}),
    "assistant.delta": ({"text", "replace", "stream_id", "chunk_index"}, {"text"}),
    "tool.started": ({"tool_call_id", "tool_name", "iteration"}, {"tool_call_id", "tool_name"}),
    "tool.finished": ({"tool_call_id", "tool_name", "ok", "summary", "iteration"}, {"tool_call_id", "tool_name", "ok", "summary"}),
    "tool.error": ({"tool_call_id", "code", "message", "tool_name", "iteration", "rule_id"}, {"tool_call_id", "code", "message"}),
    "permission.required": ({"confirmation_id", "tool_call_id", "tool_name", "risk", "summary", "expires_in_seconds"},
                             {"confirmation_id", "tool_call_id", "tool_name", "risk", "summary", "expires_in_seconds"}),
    "permission.accepted": ({"confirmation_id", "tool_call_id"}, {"confirmation_id", "tool_call_id"}),
    "permission.resolved": ({"confirmation_id", "tool_call_id", "allowed", "scope"},
                             {"confirmation_id", "tool_call_id", "allowed", "scope"}),
    "command.output": ({"text"}, {"text"}),
    "command.error": ({"code", "message"}, {"code", "message"}),
    "assistant.final": ({"content", "message_id", "stream_id", "content_bytes", "chunk_count", "content_sha256", "finish_reason"}, {"content"}),
    "turn.stopped": ({"code", "reason", "iteration", "max_iterations", "finish_reason", "output_bytes", "output_sha256"}, {"code", "reason"}),
    "server.error": ({"code", "confirmation_id", "tool_call_id"}, {"code"}),
    "connection.pong": (set(), set()),
}

_REQUEST_SCOPED_EVENTS = {
    "turn.accepted", "turn.rejected", "message.user", "assistant.delta", "assistant.final",
    "tool.started", "tool.finished", "tool.error", "permission.required", "permission.accepted", "permission.resolved",
    "command.output", "command.error", "turn.stopped", "session.listed", "session.trash_listed",
    "session.reordered", "session.renamed", "session.trashed", "session.trash.restored", "session.trash.deleted",
}


def parse_client_message(raw: str) -> ClientMessage:
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_FRAME_BYTES:
        raise ProtocolError("web_input_too_large")
    try:
        value = json.loads(raw, object_pairs_hook=_unique_object)
    except (json.JSONDecodeError, UnicodeError, RecursionError, ValueError):
        raise ProtocolError("web_message_invalid") from None
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ProtocolError("web_message_invalid")
    message_type = value.get("type")
    allowed = _FIELDS.get(message_type) if isinstance(message_type, str) else None
    if allowed is None or set(value) != allowed:
        raise ProtocolError("web_message_invalid", request_id=_safe_request_id(value))
    if message_type == "auth":
        if not isinstance(value["token"], str) or not 16 <= len(value["token"]) <= 256:
            raise ProtocolError("web_auth_required")
    elif message_type == "turn.submit":
        _validate_request_id(value["request_id"])
        if not isinstance(value["text"], str):
            raise ProtocolError("web_message_invalid")
        if len(value["text"]) > MAX_INPUT_CHARS:
            raise ProtocolError("web_input_too_large")
    elif message_type == "session.list":
        _validate_request_id(value["request_id"])
    elif message_type in {"session.rename", "session.reorder", "session.trash", "session.trash.restore",
                          "session.trash.delete", "session.trash.list", "session.trash.empty",
                          "session.trash.delete_many"}:
        _validate_request_id(value["request_id"])
        for key in ("session_id", "before_session_id"):
            if key in value and value[key] is not None and (
                not isinstance(value[key], str) or re.fullmatch(r"\d{8}-\d{6}-[a-z0-9]{4}", value[key]) is None
            ):
                raise ProtocolError("web_message_invalid", request_id=_safe_request_id(value))
        if "session_id" in value and not isinstance(value["session_id"], str):
            raise ProtocolError("web_message_invalid", request_id=_safe_request_id(value))
        if message_type == "session.rename" and (
            not isinstance(value.get("title"), str) or not value["title"].strip()
            or len(value["title"]) > 64
            or any(ord(character) < 32 or ord(character) == 127 for character in value["title"])
        ):
            raise ProtocolError("web_message_invalid", request_id=_safe_request_id(value))
        if "session_ids" in value:
            ids = value["session_ids"]
            if (not isinstance(ids, list) or not 1 <= len(ids) <= 256
                    or any(not isinstance(item, str) or re.fullmatch(r"\d{8}-\d{6}-[a-z0-9]{4}", item) is None for item in ids)
                    or len(set(ids)) != len(ids)):
                raise ProtocolError("web_message_invalid", request_id=_safe_request_id(value))
    elif message_type == "permission.respond":
        _validate_request_id(value["request_id"])
        for key in ("confirmation_id", "tool_call_id"):
            if not isinstance(value[key], str) or not REQUEST_ID_RE.fullmatch(value[key]):
                raise ProtocolError("web_message_invalid")
        if not isinstance(value["choice"], str) or value["choice"] not in {"n", "o", "s"}:
            raise ProtocolError("web_message_invalid")
    elif message_type == "turn.cancel":
        _validate_request_id(value["request_id"])
    return ClientMessage(message_type, value)


def _validate_request_id(value: object) -> None:
    if not isinstance(value, str) or not REQUEST_ID_RE.fullmatch(value):
        raise ProtocolError("request_id_invalid")


def _safe_request_id(value: dict[str, Any]) -> str | None:
    """从已解析对象中仅提取可安全回显的关联 ID，不放宽字段校验。"""

    request_id = value.get("request_id")
    return request_id if isinstance(request_id, str) and REQUEST_ID_RE.fullmatch(request_id) else None


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_field")
        result[key] = value
    return result


class EventSequencer:
    def __init__(self) -> None:
        self._seq = 0

    def envelope(
        self, event_type: str, payload: dict[str, Any], *, request_id: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        schema = _SERVER_FIELDS.get(event_type)
        if schema is None:
            raise ProtocolError("web_message_invalid")
        if event_type in _REQUEST_SCOPED_EVENTS and (
            not isinstance(request_id, str) or not REQUEST_ID_RE.fullmatch(request_id)
        ):
            raise ProtocolError("web_message_invalid")
        allowed, required = schema
        if not isinstance(payload, dict) or not required <= set(payload) or not set(payload) <= allowed:
            raise ProtocolError("web_message_invalid")
        if not _valid_server_payload(event_type, payload):
            raise ProtocolError("web_message_invalid")
        self._seq += 1
        result: dict[str, Any] = {"type": event_type, "seq": self._seq}
        if request_id is not None:
            result["request_id"] = request_id
        if session_id is not None:
            result["session_id"] = session_id
        result["payload"] = payload
        return result

    @property
    def sequence(self) -> int:
        return self._seq


def _valid_server_payload(event_type: str, payload: dict[str, Any]) -> bool:
    """校验 Web 端身份、长度和终态元数据，避免不完整事件进入序列。"""

    if event_type == "session.listed":
        rows = payload.get("sessions")
        if not isinstance(rows, list) or len(rows) > 256 or type(payload.get("truncated")) is not bool:
            return False
        for row in rows:
            if not isinstance(row, dict) or set(row) != {"session_id", "title", "updated_at", "message_count"}:
                return False
            if (not isinstance(row.get("session_id"), str)
                    or re.fullmatch(r"\d{8}-\d{6}-[a-z0-9]{4}", row["session_id"]) is None
                    or not isinstance(row.get("title"), str) or len(row["title"]) > 120
                    or not isinstance(row.get("updated_at"), str) or len(row["updated_at"]) > 64
                    or type(row.get("message_count")) is not int or row["message_count"] < 0):
                return False
        return True
    if event_type == "session.trash_listed":
        rows = payload.get("sessions")
        if (not isinstance(rows, list) or len(rows) > 256 or type(payload.get("truncated")) is not bool
                or type(payload.get("total_count")) is not int or payload["total_count"] < len(rows)):
            return False
        for row in rows:
            if not isinstance(row, dict) or set(row) != {"session_id", "title", "deleted_at", "message_count"}:
                return False
            if (not isinstance(row.get("session_id"), str)
                    or re.fullmatch(r"\d{8}-\d{6}-[a-z0-9]{4}", row["session_id"]) is None
                    or not isinstance(row.get("title"), str) or len(row["title"]) > 64
                    or not isinstance(row.get("deleted_at"), str) or len(row["deleted_at"]) > 64
                    or type(row.get("message_count")) is not int or row["message_count"] < 0):
                return False
        return True
    if event_type == "session.trash.deleted":
        for key in ("total_count", "deleted_count", "failed_count"):
            if type(payload.get(key)) is not int or payload[key] < 0:
                return False
        if type(payload.get("truncated")) is not bool:
            return False
        deleted = payload.get("deleted_session_ids")
        failed = payload.get("failed")
        if (not isinstance(deleted, list) or len(deleted) > 256 or not isinstance(failed, list) or len(failed) > 256
                or any(not isinstance(item, str) or re.fullmatch(r"\d{8}-\d{6}-[a-z0-9]{4}", item) is None for item in deleted)):
            return False
        for item in failed:
            if (not isinstance(item, dict) or set(item) != {"session_id", "code"}
                    or not isinstance(item["session_id"], str)
                    or re.fullmatch(r"\d{8}-\d{6}-[a-z0-9]{4}", item["session_id"]) is None
                    or not isinstance(item["code"], str) or len(item["code"]) > 64):
                return False
        return payload["deleted_count"] + payload["failed_count"] == payload["total_count"]
    if event_type == "session.renamed":
        return (isinstance(payload.get("session_id"), str)
                and re.fullmatch(r"\d{8}-\d{6}-[a-z0-9]{4}", payload["session_id"]) is not None
                and isinstance(payload.get("title"), str)
                and 1 <= len(payload["title"]) <= 64
                and payload["title"].strip() == payload["title"])
    if event_type == "session.state":
        return (
            isinstance(payload.get("busy"), bool)
            and _optional_text(payload, "end_reason", 64)
            and _optional_text(payload, "message_id", 128)
            and _optional_text(payload, "finish_reason", 64)
            and _optional_nonnegative_int(payload, "output_bytes")
            and _optional_digest(payload, "output_sha256")
        )
    if event_type == "assistant.delta":
        return (
            isinstance(payload.get("text"), str)
            and len(payload["text"]) <= 1_200
            and _optional_text(payload, "stream_id", 256)
            and _optional_nonnegative_int(payload, "chunk_index")
            and ("replace" not in payload or isinstance(payload["replace"], bool))
        )
    if event_type == "assistant.final":
        return (
            isinstance(payload.get("content"), str)
            and len(payload["content"]) <= 1_200
            and _optional_text(payload, "message_id", 128)
            and _optional_text(payload, "stream_id", 256)
            and _optional_nonnegative_int(payload, "content_bytes")
            and _optional_nonnegative_int(payload, "chunk_count")
            and _optional_digest(payload, "content_sha256")
            and _optional_text(payload, "finish_reason", 64)
        )
    if event_type == "turn.stopped":
        return (
            _optional_iteration(payload, "iteration")
            and _optional_max_iterations(payload, "max_iterations")
            and _optional_text(payload, "finish_reason", 64)
            and _optional_nonnegative_int(payload, "output_bytes")
            and _optional_digest(payload, "output_sha256")
        )
    if event_type == "permission.required":
        return (
            all(_valid_identity(payload.get(key)) for key in ("confirmation_id", "tool_call_id"))
            and isinstance(payload.get("expires_in_seconds"), int)
            and type(payload.get("expires_in_seconds")) is int
            and 0 <= payload["expires_in_seconds"] <= 120
            and isinstance(payload.get("tool_name"), str)
            and len(payload["tool_name"]) <= 128
            and isinstance(payload.get("risk"), str)
            and payload["risk"] in {"low", "medium", "high"}
            and isinstance(payload.get("summary"), str)
            and len(payload["summary"]) <= 1_024
        )
    if event_type in {"permission.accepted", "permission.resolved"}:
        return (
            all(_valid_identity(payload.get(key)) for key in ("confirmation_id", "tool_call_id"))
            and (event_type != "permission.resolved" or isinstance(payload.get("allowed"), bool))
        )
    if event_type == "server.error":
        return (
            _optional_text(payload, "code", 64)
            and _optional_identity(payload, "confirmation_id")
            and _optional_identity(payload, "tool_call_id")
        )
    if event_type in {"tool.started", "tool.finished", "tool.error"}:
        return (
            _optional_iteration(payload, "iteration")
            and _optional_text(payload, "rule_id", 128)
            and ("rule_id" not in payload or re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", payload["rule_id"]) is not None)
        )
    return True


def _optional_text(payload: dict[str, Any], key: str, limit: int) -> bool:
    value = payload.get(key)
    return key not in payload or isinstance(value, str) and len(value) <= limit


def _optional_nonnegative_int(payload: dict[str, Any], key: str) -> bool:
    value = payload.get(key)
    return key not in payload or type(value) is int and value >= 0


def _optional_iteration(payload: dict[str, Any], key: str) -> bool:
    value = payload.get(key)
    return key not in payload or type(value) is int and 0 <= value <= 64


def _optional_max_iterations(payload: dict[str, Any], key: str) -> bool:
    value = payload.get(key)
    return key not in payload or type(value) is int and 1 <= value <= 64


def _optional_digest(payload: dict[str, Any], key: str) -> bool:
    value = payload.get(key)
    return key not in payload or isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _valid_identity(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value, re.ASCII) is not None


def _optional_identity(payload: dict[str, Any], key: str) -> bool:
    return key not in payload or _valid_identity(payload.get(key))
