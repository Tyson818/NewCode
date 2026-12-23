"""固定本机 Webhook 入口、HMAC 验证与有界幂等接收。"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from hashlib import sha256
import hmac
import json
import logging
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable
from uuid import uuid4

from fastapi import Request
from fastapi.responses import JSONResponse

from newcode.web.serialization import safe_text


WEBHOOK_PATH = "/api/webhook/v1/turn"
MAX_BODY_BYTES = 64 * 1024
MAX_INPUT_CHARS = 8_000
MAX_NONCES = 10_000
NONCE_TTL_SECONDS = 600
TIMESTAMP_SKEW_SECONDS = 300
EXECUTION_TIMEOUT_SECONDS = 60
_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$", re.ASCII)
_NONCE_RE = re.compile(r"^[0-9a-f]{32}$", re.ASCII)
_HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
_LOGGER = logging.getLogger(__name__)


class WebhookAuthenticator:
    """验证固定字段 HMAC，并在进程内原子消费 nonce。"""

    def __init__(self, secret: str, *, clock: Callable[[], float] = time.time) -> None:
        if not isinstance(secret, str) or not secret or len(secret.encode("utf-8")) > 4096:
            raise ValueError("webhook_secret_invalid")
        self._secret = secret.encode("utf-8")
        self._clock = clock
        self._lock = threading.Lock()
        self._nonces: OrderedDict[str, float] = OrderedDict()

    @staticmethod
    def canonical(method: str, path: str, timestamp: str, nonce: str, key: str, body_digest: str) -> bytes:
        # 按批准契约直接连接六个字段；timestamp/nonce/digest 格式固定且路径唯一。
        return "".join((method.upper(), path, timestamp, nonce, key, body_digest)).encode("ascii")

    def sign(self, *, method: str, path: str, timestamp: str, nonce: str, key: str, body: bytes) -> str:
        digest = sha256(body).hexdigest()
        canonical = self.canonical(method, path, timestamp, nonce, key, digest)
        return hmac.new(self._secret, canonical, sha256).hexdigest()

    def authenticate(
        self, *, method: str, path: str, timestamp: str | None, nonce: str | None,
        key: str | None, signature: str | None, body: bytes,
    ) -> bool:
        if (
            method.upper() != "POST" or path != WEBHOOK_PATH
            or timestamp is None or not re.fullmatch(r"[0-9]{10}", timestamp, re.ASCII)
            or nonce is None or not _NONCE_RE.fullmatch(nonce)
            or key is None or not _KEY_RE.fullmatch(key)
            or signature is None or not _HEX_SHA256_RE.fullmatch(signature)
        ):
            return False
        now = self._clock()
        try:
            sent = int(timestamp)
        except ValueError:
            return False
        if abs(now - sent) > TIMESTAMP_SKEW_SECONDS:
            return False
        expected = self.sign(method=method, path=path, timestamp=timestamp, nonce=nonce, key=key, body=body)
        if not hmac.compare_digest(expected, signature):
            return False
        with self._lock:
            cutoff = now - NONCE_TTL_SECONDS
            for old_nonce, seen_at in tuple(self._nonces.items()):
                if seen_at < cutoff:
                    self._nonces.pop(old_nonce, None)
            if nonce in self._nonces or len(self._nonces) >= MAX_NONCES:
                return False
            self._nonces[nonce] = now
        return True


class WebhookService:
    """通过已有 WebConversationRuntime 接收请求，不创建第二条 Agent 执行链。"""

    def __init__(self, application: Any, runtime: Any, secret: str | None) -> None:
        self.application = application
        self.runtime = runtime
        self.authenticator = WebhookAuthenticator(secret) if secret else None
        self._sensitive_values = tuple(getattr(runtime, "sensitive_values", ()))
        archive = application.components.get("session_archive")
        context = application.components.get("tool_context")
        self._local_path_values: tuple[str, ...] = ()
        if secret:
            local_paths = [Path.home()]
            archive_workspace = getattr(archive, "workspace_root", None)
            archive_sessions = getattr(archive, "sessions_root", None)
            context_workspace = getattr(context, "workspace_root", None)
            if isinstance(archive_workspace, (str, Path)):
                local_paths.append(Path(archive_workspace))
            if isinstance(archive_sessions, (str, Path)):
                local_paths.append(Path(archive_sessions))
            elif isinstance(context_workspace, (str, Path)):
                local_paths.append(Path(context_workspace))
            for local_path in local_paths:
                try:
                    resolved = str(local_path.resolve(strict=False))
                    self._local_path_values += (resolved, resolved.replace("\\", "/"))
                except (OSError, RuntimeError):
                    continue
            self._sensitive_values = tuple(dict.fromkeys((*self._sensitive_values, secret, *self._local_path_values)))
            runtime.sensitive_values = self._sensitive_values
            if archive is not None and hasattr(archive, "sensitive_values"):
                archive.sensitive_values = tuple(dict.fromkeys((*getattr(archive, "sensitive_values", ()), secret, *self._local_path_values)))

    async def handle(self, request: Request) -> JSONResponse:
        if self.authenticator is None:
            return _error(503, "webhook_disabled")
        body = await _read_limited_body(request)
        if body is None:
            return _error(422, "webhook_payload_invalid")
        headers = request.headers
        if any(len(headers.getlist(name)) != 1 for name in (
            "idempotency-key", "x-newcode-timestamp", "x-newcode-nonce", "x-newcode-signature",
        )):
            return _error(401, "webhook_auth_failed")
        if headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            return _error(422, "webhook_payload_invalid")
        key = headers.get("idempotency-key")
        authenticated = self.authenticator.authenticate(
            method=request.method,
            path=request.url.path,
            timestamp=headers.get("x-newcode-timestamp"),
            nonce=headers.get("x-newcode-nonce"),
            key=key,
            signature=headers.get("x-newcode-signature"),
            body=body,
        )
        if not authenticated:
            return _error(401, "webhook_auth_failed")
        payload = _parse_payload(body)
        if payload is None:
            return _error(422, "webhook_payload_invalid")
        archive = self.application.components.get("session_archive")
        session = self.application.components.get("session")
        permission_manager = self.application.components.get("permission_manager")
        if archive is None or session is None or permission_manager is None or not self.runtime.worker_alive:
            return _error(503, "webhook_unavailable")
        try:
            webhook_permission_manager = permission_manager.clone_noninteractive(include_session_rules=False)
        except Exception:
            return _error(503, "webhook_unavailable")

        key_hash = sha256(key.encode("ascii")).hexdigest()
        body_digest = sha256(body).hexdigest()
        try:
            prior = archive.find_webhook_receipt(key_hash)
        except Exception:
            return _error(503, "webhook_unavailable")
        if prior is not None:
            _prior_session_id, receipt = prior
            if receipt.get("body_digest") != body_digest:
                return _error(409, "idempotency_conflict")
            if receipt.get("status") == "completed":
                response = receipt.get("response")
                if isinstance(response, dict):
                    return JSONResponse(response, status_code=200)
            return _error(409, "webhook_outcome_unknown")
        if self.runtime.is_busy:
            return _error(409, "session_busy")

        request_id = uuid4().hex
        now = _utc_timestamp()
        receipt = {
            "body_digest": body_digest,
            "status": "running",
            "request_id": request_id,
            "updated_at": now,
        }
        try:
            existing = archive.reserve_webhook_receipt(session, key_hash, receipt)
        except Exception as error:
            if getattr(error, "code", None) == "webhook_receipt_capacity":
                # 只记录固定诊断码；不含幂等键、正文、路径或异常原文。
                _LOGGER.warning("webhook_receipt_capacity")
                return _error(503, "webhook_receipt_capacity")
            return _error(503, "webhook_unavailable")
        if existing is not None:
            _existing_session, previous = existing
            if previous.get("body_digest") != body_digest:
                return _error(409, "idempotency_conflict")
            if previous.get("status") == "completed" and isinstance(previous.get("response"), dict):
                return JSONResponse(previous["response"], status_code=200)
            return _error(409, "webhook_outcome_unknown")

        start_index = len(session.messages)
        if not self.runtime.submit_webhook(
            request_id, payload["input"], session, webhook_permission_manager,
        ):
            try:
                # 未接收的任务无业务副作用，释放 reservation，允许相同 key 安全重试。
                archive.remove_webhook_receipt(session.session_id, key_hash)
            except Exception:
                pass
            return _error(409, "session_busy")

        try:
            return await self._finish_delivery(archive, session, key_hash, request_id, start_index)
        except asyncio.CancelledError:
            self.runtime.cancel(request_id)
            self._mark_unknown(archive, session.session_id, key_hash)
            raise
        finally:
            self.runtime.end_session_operation()

    @staticmethod
    def _mark_unknown(archive, session_id: str, key_hash: str) -> None:
        try:
            archive.mark_webhook_outcome_unknown(session_id, key_hash)
        except Exception:
            # 原有 running 收据仍阻止重复执行，重启时再恢复。
            pass

    async def _finish_delivery(self, archive, session, key_hash: str, request_id: str, start_index: int) -> JSONResponse:
        deadline = time.monotonic() + EXECUTION_TIMEOUT_SECONDS
        while self.runtime.active_request_id == request_id:
            if time.monotonic() >= deadline:
                try:
                    self.runtime.trace_delivery(request_id, "timeout")
                except Exception:
                    pass
                self.runtime.cancel(request_id)
                self._mark_unknown(archive, session.session_id, key_hash)
                return _error(504, "webhook_outcome_unknown", request_id=request_id, status_name="outcome_unknown")
            await asyncio.sleep(0.025)

        answer = _last_answer(session.messages[start_index:], self._sensitive_values, self._local_path_values)
        if answer is not None:
            response = {"request_id": request_id, "status": "completed", "answer": answer}
            try:
                archive.complete_webhook_receipt(session, key_hash, response)
            except Exception:
                self._mark_unknown(archive, session.session_id, key_hash)
            else:
                return JSONResponse(response, status_code=200)
        else:
            self._mark_unknown(archive, session.session_id, key_hash)
        return _error(409, "webhook_outcome_unknown", request_id=request_id, status_name="outcome_unknown")


async def _read_limited_body(request: Request) -> bytes | None:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        if len(content_length) > 20 or not content_length.isascii() or not content_length.isdecimal() or int(content_length) > MAX_BODY_BYTES:
            return None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _parse_payload(body: bytes) -> dict[str, str] | None:
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate_json_key")
            result[key] = value
        return result

    try:
        value = json.loads(body.decode("utf-8"), object_pairs_hook=unique_object)
    except (UnicodeError, ValueError, RecursionError):
        return None
    if not isinstance(value, dict) or set(value) != {"input"}:
        return None
    text = value.get("input")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_INPUT_CHARS:
        return None
    # Webhook 是请求入口而非远端 slash-command 控制面。
    if text.lstrip().startswith("/") or text.strip() == "exit":
        return None
    try:
        text.encode("utf-8")
    except UnicodeError:
        return None
    return {"input": text}


def _last_answer(messages: list[Any], sensitive_values: tuple[str, ...], local_paths: tuple[str, ...] = ()) -> str | None:
    for message in reversed(messages):
        if getattr(message, "role", None) == "assistant" and getattr(message, "content", None) is not None:
            answer = safe_text(str(message.content), sensitive_values, limit=4096)
            for path in sorted(local_paths, key=len, reverse=True):
                answer = re.sub(re.escape(path), "[LOCAL_PATH]", answer, flags=re.IGNORECASE)
            return answer[:4096]
    return None


def _error(status: int, code: str, *, request_id: str | None = None, status_name: str = "rejected") -> JSONResponse:
    payload: dict[str, Any] = {"status": status_name, "error": code}
    if request_id:
        payload["request_id"] = request_id
    return JSONResponse(payload, status_code=status)


def _utc_timestamp() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()
