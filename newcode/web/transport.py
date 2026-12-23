"""有界 WebSocket 事件桥与复用 CLI 会话服务的单 worker。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from dataclasses import replace
import hashlib
import json
from queue import Empty, Full, Queue
import threading
from typing import Any, Callable
from uuid import uuid4

from newcode.agent.events import AgentFinalAnswer, AgentIterationStarted, AgentStopped, AgentTextDelta, AgentToolError
from newcode.application import (
    ApplicationService, ConfirmationBinding, SynchronousConfirmationBroker,
)
from newcode.commands.ui import UIControl
from newcode.context.redaction import redact_text
from newcode.permissions.types import ConfirmationResult, PermissionDecision, PermissionRequest
from newcode.permissions.session import session_allow_scope_description
from newcode.web.protocol import EventSequencer
from newcode.web.serialization import (
    safe_agent_event, safe_session_list, safe_session_snapshot, safe_text, safe_text_chunks, safe_trash_list,
)


MAX_EVENTS = 256
MAX_EVENT_QUEUE_BYTES = 1024 * 1024
MAX_EVENT_BYTES = 64 * 1024
_STOP = object()


class EventQueueOverflow(RuntimeError):
    pass


class BoundedEventBridge:
    """线程安全投递到 ASGI loop 的有界队列；超限取消当前 turn。"""

    def __init__(self, on_overflow: Callable[[], None]) -> None:
        self._on_overflow = on_overflow
        self._lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: int | None = None
        self._queue: asyncio.Queue[dict[str, Any]] | None = None
        self._overflow_event: asyncio.Event | None = None
        self._sequencer = EventSequencer()
        self._queued_bytes = 0

    def attach(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._loop = loop
            self._loop_thread = threading.get_ident()
            self._queue = queue
            self._overflow_event = asyncio.Event()
            self._sequencer = EventSequencer()
            self._queued_bytes = 0

    def detach(self) -> None:
        with self._lock:
            self._loop = None
            self._loop_thread = None
            self._queue = None
            self._overflow_event = None
            self._queued_bytes = 0

    @property
    def current_sequence(self) -> int:
        with self._lock:
            return self._sequencer.sequence

    def publish(
        self, event_type: str, payload: dict[str, Any], *, request_id: str | None = None,
        session_id: str | None = None,
    ) -> None:
        with self._lock:
            loop, loop_thread = self._loop, self._loop_thread
        if loop is None or loop.is_closed():
            return
        if threading.get_ident() == loop_thread:
            self._enqueue(event_type, payload, request_id, session_id)
        else:
            try:
                loop.call_soon_threadsafe(self._enqueue, event_type, payload, request_id, session_id)
            except RuntimeError:
                return

    def _enqueue(self, event_type: str, payload: dict[str, Any], request_id: str | None, session_id: str | None) -> None:
        with self._lock:
            queue = self._queue
            if queue is None:
                return
            overflow = False
            envelope = None
            encoded_size = 0
            try:
                envelope = self._sequencer.envelope(event_type, payload, request_id=request_id, session_id=session_id)
                encoded_size = len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            except Exception:
                overflow = True
            if envelope is None or encoded_size > MAX_EVENT_BYTES or self._queued_bytes + encoded_size > MAX_EVENT_QUEUE_BYTES:
                overflow = True
            elif not overflow:
                try:
                    queue.put_nowait(envelope)
                    self._queued_bytes += encoded_size
                    overflow = False
                except asyncio.QueueFull:
                    overflow = True
        if overflow:
            self._on_overflow()

    async def get(self) -> dict[str, Any]:
        with self._lock:
            queue = self._queue
            overflow_event = self._overflow_event
        if queue is None or overflow_event is None:
            raise RuntimeError("event_channel_closed")
        get_task = asyncio.create_task(queue.get())
        overflow_task = asyncio.create_task(overflow_event.wait())
        done, _pending = await asyncio.wait((get_task, overflow_task), return_when=asyncio.FIRST_COMPLETED)
        if overflow_task in done and overflow_task.result():
            get_task.cancel()
            await asyncio.gather(get_task, return_exceptions=True)
            raise EventQueueOverflow("event_queue_full")
        overflow_task.cancel()
        await asyncio.gather(overflow_task, return_exceptions=True)
        envelope = get_task.result()
        size = len(json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        with self._lock:
            self._queued_bytes = max(0, self._queued_bytes - size)
        return envelope

    def mark_overflow(self) -> None:
        with self._lock:
            event = self._overflow_event
            loop = self._loop
            loop_thread = self._loop_thread
        if event is None or loop is None or loop.is_closed():
            return
        if threading.get_ident() == loop_thread:
            event.set()
        else:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                return


class WebUIControl(UIControl):
    def __init__(self, runtime: "WebConversationRuntime") -> None:
        self.runtime = runtime

    def info(self, text: str) -> None:
        self.runtime._mark_command_outcome("command_completed")
        self.runtime._publish("command.output", {"text": safe_text(text, self.runtime.sensitive_values)})

    def error(self, code: str, text: str) -> None:
        self.runtime._mark_command_outcome("command_error")
        self.runtime._publish("command.error", {"code": self.runtime.safe_code(code), "message": safe_text(text, self.runtime.sensitive_values, limit=512)})

    def show_help(self, entries) -> None:
        self.info("\n".join(f"{entry.usage} — {entry.description}" for entry in entries))

    def show_completion_menu(self, entries) -> None:
        self.info("可用命令：" + "、".join(entry.name for entry in entries))

    def set_mode(self, mode: str) -> None:
        self.runtime._publish("session.state", {"mode": mode, "busy": self.runtime.is_busy})


class WebConversationRuntime:
    """把既有同步 `run_conversation` 作为唯一共享会话 worker 驱动。"""

    def __init__(self, application: ApplicationService) -> None:
        self.application = application
        self.application.components["web_reset_permission_scope_on_switch"] = True
        self._input: Queue[object] = Queue(maxsize=1)
        self._lock = threading.RLock()
        self._local = threading.local()
        self._active_request: str | None = None
        self._suppressed_inflight_request: str | None = None
        self._active_cancel: threading.Event | None = None
        self._busy = False
        self._session_operation = False
        self._shutdown = False
        self._worker_stopped = threading.Event()
        self._worker_ready = threading.Event()
        self._startup_failed = False
        self._thread: threading.Thread | None = None
        self.bridge = BoundedEventBridge(self._overflow)
        self.sensitive_values = tuple(getattr(application.components.get("tool_context"), "sensitive_values", ()))
        self.confirmations = SynchronousConfirmationBroker(
            binding_provider=self._make_binding,
            request_sink=self._permission_requested,
            resolution_sink=self._permission_resolved,
            timeout_seconds=120.0,
        )

    @property
    def is_busy(self) -> bool:
        with self._lock:
            return self._busy

    def begin_session_operation(self) -> bool:
        """保留会话操作窗口，防止与新一轮执行竞争。"""

        with self._lock:
            if self._shutdown or self._busy or self._session_operation:
                return False
            self._session_operation = True
            return True

    def end_session_operation(self) -> None:
        with self._lock:
            self._session_operation = False

    @property
    def active_request_id(self) -> str | None:
        with self._lock:
            return self._active_request

    @property
    def worker_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None:
                return
            self._thread = threading.Thread(target=self._run_cli_service, name="newcode-web-session", daemon=True)
            self._thread.start()
        if not self._worker_ready.wait(5.0):
            raise RuntimeError("web_start_failed")
        if self._startup_failed:
            raise RuntimeError("web_start_failed")

    def attach(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self.bridge.attach(loop, queue)
        with self._lock:
            busy = self._busy
            active_request = self._active_request if busy else None
            self._suppressed_inflight_request = active_request
        payload = {"protocol_version": 1, "busy": busy}
        if active_request is not None:
            payload["active_request_id"] = active_request
        self._publish("connection.ready", payload)
        self.publish_snapshot()

    def detach(self) -> None:
        self.confirmations.reject_pending()
        self.cancel(self.active_request_id)
        self.bridge.detach()

    def submit(self, request_id: str, text: str, *, permission_manager: Any | None = None) -> bool:
        with self._lock:
            if (self._shutdown or self._busy or self._session_operation or self._worker_stopped.is_set()
                    or self._thread is None or not self._thread.is_alive()):
                return False
            cancel_event = threading.Event()
            self._busy = True
            self._active_request = request_id
            self._active_cancel = cancel_event
            try:
                self.bridge.publish("turn.accepted", {}, request_id=request_id, session_id=self.session_id)
                self.bridge.publish("message.user", {"text": safe_text(text, self.sensitive_values)}, request_id=request_id, session_id=self.session_id)
                self._input.put_nowait((request_id, text, cancel_event, permission_manager))
            except Full:
                self._busy = False
                self._active_request = None
                self._active_cancel = None
                return False
            return True

    def submit_webhook(self, request_id: str, text: str, session: Any, permission_manager: Any) -> bool:
        """直到 HTTP 处理完成收据写入前，阻止下一轮修改当前会话。"""
        with self._lock:
            if self.application.components.get("session") is not session:
                return False
            if not self.submit(request_id, text, permission_manager=permission_manager):
                return False
            self._session_operation = True
            return True

    def cancel(self, request_id: str | None, *, acknowledge: bool = False) -> bool:
        with self._lock:
            if not request_id or request_id != self._active_request or self._active_cancel is None:
                return False
            already_requested = self._active_cancel.is_set()
            self._active_cancel.set()
            if acknowledge and not already_requested:
                self._publish("session.state", {"busy": True, "cancel_requested": True},
                              request_id=request_id, session_id=self.session_id)
        self.confirmations.reject_pending()
        return True

    def respond_permission(self, *, request_id: str, confirmation_id: str, tool_call_id: str, choice: str) -> bool:
        return self.confirmations.respond_client(
            request_id=request_id,
            confirmation_id=confirmation_id,
            tool_call_id=tool_call_id,
            session_id=self.session_id,
            generation=self.session_generation,
            choice=choice,
        )

    def publish_session_list(self, request_id: str) -> None:
        archive = self.application.components.get("session_archive")
        try:
            summaries = archive.list_recoverable() if archive is not None else ()
        except Exception:
            self._publish("server.error", {"code": "session_archive_failed"},
                          request_id=request_id, session_id=self.session_id)
            return
        payload = safe_session_list(summaries, self.sensitive_values)
        self._publish("session.listed", payload, request_id=request_id, session_id=self.session_id)

    def publish_trash_list(self, request_id: str) -> None:
        archive = self.application.components.get("session_archive")
        try:
            summaries = archive.list_trash() if archive is not None else ()
        except Exception:
            self._publish("server.error", {"code": "session_archive_failed"},
                          request_id=request_id, session_id=self.session_id)
            return
        payload = safe_trash_list(summaries, self.sensitive_values)
        self._publish("session.trash_listed", payload, request_id=request_id, session_id=self.session_id)

    def publish_snapshot(self, *, request_id: str | None = None) -> None:
        session = self.application.components.get("session")
        if session is None:
            return
        mode = getattr(self.application.components.get("mode"), "value", "do")
        self._publish("session.snapshot", safe_session_snapshot(
            session, mode=mode, busy=self.is_busy, sensitive_values=self.sensitive_values,
        ), request_id=request_id, session_id=self.session_id)

    @property
    def session_id(self) -> str:
        session = self.application.components.get("session")
        return str(getattr(session, "session_id", "") or "")

    @property
    def session_generation(self) -> int:
        return int(self.application.components.get("session_generation", 0))

    def shutdown(self, wait_budget: float = 1.0) -> bool:
        with self._lock:
            self._shutdown = True
            if self._active_cancel is not None:
                self._active_cancel.set()
        self.confirmations.close()
        try:
            self._input.put_nowait(_STOP)
        except Full:
            pass
        thread = self._thread
        if thread is not None:
            thread.join(max(0.0, wait_budget))
        stopped = thread is None or not thread.is_alive()
        if stopped:
            self._worker_stopped.set()
            self.application.close()
        else:
            self.application.components["web_deferred_cleanup"] = True
        return stopped

    def _run_cli_service(self) -> None:
        from newcode.cli import run_conversation
        from newcode.trace import flows
        from contextlib import suppress
        recorders = {}
        with suppress(Exception):
            ctx = self.application.components["tool_context"]
            for domain in ("web", "webhook"):
                recorders[domain] = self.application.local_trace(
                    ctx.original_workspace_root, expected_root=ctx.workspace_root, domain=domain)
        self._delivery_trace = None
        mixed = False
        def input_func(_prompt: str) -> str:
            nonlocal mixed
            self._worker_ready.set()
            self._finish_previous_turn()
            item = self._input.get()
            if item is _STOP:
                raise EOFError
            request_id, text, cancel_event, permission_manager = item
            self.application.components["web_recorder"] = None
            if permission_manager is not None:
                mixed = True
                with suppress(Exception):
                    manager = flows.flow("webhook", recorder=recorders.get("webhook"))
                    turn = manager.__enter__()
                    self._delivery_trace = (request_id, manager, turn)
                    flows.emit(turn, "boundary", state="accepted")
            elif not mixed:
                self.application.components["web_recorder"] = recorders.get("web")
            self._local.request_id = request_id
            self._local.streamed_text = ""
            self._local.stream_id = None
            self._local.chunk_index = 0
            self._local.end_reason = "running"
            self._local.input_text = text
            self._local.message_id = None
            self._local.output_bytes = 0
            self._local.output_sha256 = None
            self._local.finish_reason = None
            self._local.had_tool_error = False
            self._local.cancel_event = cancel_event
            self._local.permission_manager_override = permission_manager
            base_permission_manager = self.application.components.get("permission_manager")
            self.application.components["active_permission_manager"] = permission_manager or base_permission_manager
            if self._shutdown:
                self._publish("turn.stopped", {"code": "turn_cancel_requested", "reason": "server_shutdown"}, request_id=request_id)
                self._finish_previous_turn()
                raise EOFError
            return text

        try:
            run_conversation(
                self.application.components["provider"],
                self.application.components["session"],
                registry=self.application.components["registry"],
                tool_context=self.application.components["tool_context"],
                permission_mode=self.application.components["config"].permission_mode,
                permission_rules=self.application.components["permission_rules"],
                session_archive=self.application.components["session_archive"],
                memory_service=self.application.components["memory_service"],
                mcp_status_summary=self.application.components["mcp_status_summary"],
                subagent_provider_factory=self.application.components.get("subagent_provider_factory"),
                agent_user_home=self.application.components.get("agent_user_home"),
                permission_confirmer=self.confirmations,
                application_service=self.application,
                input_func=input_func,
                output=_NullWriter(),
                error_output=_NullWriter(),
                ui_control=WebUIControl(self),
                agent_event_sink=self._agent_event,
                cancel_flag_provider=lambda: getattr(self._local, "cancel_event", None),
                permission_manager_provider=lambda: getattr(self._local, "permission_manager_override", None),
            )
        except Exception:
            self._startup_failed = not self._worker_ready.is_set()
            active = self.active_request_id
            if active is not None:
                self._local.end_reason = "provider_error"
                self._publish("turn.stopped", {"code": "provider_error", "reason": "worker_exception"}, request_id=active)
            self._publish("server.error", {"code": "web_start_failed"})
        finally:
            self._finish_previous_turn()
            self._local.permission_manager_override = None
            if self.application.components.get("permission_manager") is not None:
                self.application.components["active_permission_manager"] = self.application.components["permission_manager"]
            self._worker_stopped.set()
            if self._shutdown:
                self.application.close()
                self.application.components.pop("web_deferred_cleanup", None)

    def trace_delivery(self, request_id, state):
        from newcode.trace.recorder import emit
        delivery = getattr(self, "_delivery_trace", None)
        if delivery and delivery[0] == request_id:
            emit(delivery[2], "boundary", state=state)

    def _finish_previous_turn(self) -> None:
        delivery = getattr(self, "_delivery_trace", None)
        if delivery:
            from contextlib import suppress
            with suppress(Exception):
                self.trace_delivery(delivery[0], "delivered" if self._local.end_reason == "completed" else "error")
                delivery[1].__exit__(None, None, None)
            self._delivery_trace = None
        request_id = self.active_request_id
        if request_id is not None:
            self._bind_user_message(request_id)
        with self._lock:
            if not self._busy:
                return
            request_id = self._active_request
            end_reason = getattr(self._local, "end_reason", "worker_ended_without_terminal_event")
            if end_reason == "completed" and getattr(self._local, "had_tool_error", False):
                end_reason = "completed_with_tool_errors"
            message_id = getattr(self._local, "message_id", None)
            output_bytes = getattr(self._local, "output_bytes", 0)
            finish_reason = getattr(self._local, "finish_reason", None)
            output_sha256 = getattr(self._local, "output_sha256", None)
            if getattr(self._local, "permission_manager_override", None) is not None:
                self._local.permission_manager_override = None
                self.application.components["active_permission_manager"] = self.application.components["permission_manager"]
            self._busy = False
            self._active_request = None
            self._active_cancel = None
            self._local.request_id = None
            self._local.input_text = None
            self._local.cancel_event = None
            self._suppressed_inflight_request = None
        payload: dict[str, Any] = {
            "busy": False,
            "end_reason": end_reason,
            "output_bytes": output_bytes,
        }
        if message_id is not None:
            payload["message_id"] = message_id
        if finish_reason is not None:
            payload["finish_reason"] = finish_reason
        if output_sha256 is not None:
            payload["output_sha256"] = output_sha256
        self._publish("session.state", payload, request_id=request_id, session_id=self.session_id)
        self.publish_snapshot(request_id=request_id)

    def _agent_event(self, event: object) -> None:
        if isinstance(event, AgentIterationStarted):
            request_id = getattr(self._local, "request_id", None)
            self._local.stream_id = f"{request_id}:{event.iteration}" if request_id else None
            self._local.streamed_text = ""
            self._local.chunk_index = 0
            if request_id:
                # 在本轮 checkpoint 前绑定用户消息，使刷新/进程恢复仍可按 request 关联。
                self._bind_user_message(request_id)
            return
        if isinstance(event, AgentTextDelta):
            cancel = getattr(self._local, "cancel_event", None)
            if cancel is not None and cancel.is_set():
                return
            if getattr(self._local, "stream_id", None) is None:
                request_id = getattr(self._local, "request_id", None)
                self._local.stream_id = f"{request_id}:0" if request_id else "legacy-stream"
            chunks = safe_text_chunks(event.text, self.sensitive_values)
            self._local.streamed_text = getattr(self._local, "streamed_text", "") + "".join(chunks)
            for chunk in chunks:
                if cancel is not None and cancel.is_set():
                    break
                payload = {
                    "text": chunk,
                    "stream_id": self._local.stream_id,
                    "chunk_index": getattr(self._local, "chunk_index", 0),
                }
                self._local.chunk_index = payload["chunk_index"] + 1
                self._publish("assistant.delta", payload)
            return
        if isinstance(event, AgentFinalAnswer):
            message_id = self._bind_final_message(event.content)
            self._local.message_id = message_id
            self._local.end_reason = "completed"
            self._local.finish_reason = event.finish_reason
            content = safe_text(event.content, self.sensitive_values, limit=None)
            self._local.output_bytes = len(content.encode("utf-8"))
            self._local.output_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
            stream_id = getattr(self._local, "stream_id", None) or f"{getattr(self._local, 'request_id', 'web')}:0"
            if len(content) <= 1_200:
                self._publish("assistant.final", {
                    "content": content, "message_id": message_id, "stream_id": stream_id,
                    "content_bytes": self._local.output_bytes, "chunk_count": 0,
                    "content_sha256": self._local.output_sha256,
                    **({"finish_reason": event.finish_reason} if event.finish_reason else {}),
                })
                return
            streamed = getattr(self._local, "streamed_text", "")
            replace_stream = not content.startswith(streamed)
            if replace_stream:
                self._local.streamed_text = ""
                self._local.chunk_index = 0
                streamed = ""
            remainder = content[len(streamed):]
            chunks = safe_text_chunks(remainder, chunk_size=1_200)
            for index, chunk in enumerate(chunks):
                payload = {
                    "text": chunk,
                    "stream_id": stream_id,
                    "chunk_index": self._local.chunk_index,
                }
                self._local.chunk_index += 1
                if index == 0 and replace_stream:
                    payload["replace"] = True
                self._publish("assistant.delta", payload)
            self._local.streamed_text = content
            self._publish("assistant.final", {
                "content": "", "message_id": message_id, "stream_id": stream_id,
                "content_bytes": self._local.output_bytes, "chunk_count": self._local.chunk_index,
                "content_sha256": self._local.output_sha256,
                **({"finish_reason": event.finish_reason} if event.finish_reason else {}),
            })
            return
        if isinstance(event, AgentToolError):
            self._local.had_tool_error = True
        if isinstance(event, AgentStopped):
            reason = getattr(event.reason, "value", str(event.reason))
            self._local.end_reason = reason[:64]
            self._local.finish_reason = event.finish_reason
            partial = getattr(self._local, "streamed_text", "")
            self._local.output_bytes = len(partial.encode("utf-8"))
            self._local.output_sha256 = hashlib.sha256(partial.encode("utf-8")).hexdigest()
        projected = safe_agent_event(event, self.sensitive_values)
        if projected is not None:
            event_type, payload = projected
            if event_type == "turn.stopped":
                payload["output_bytes"] = getattr(self._local, "output_bytes", 0)
                output_sha256 = getattr(self._local, "output_sha256", None)
                if output_sha256 is not None:
                    payload["output_sha256"] = output_sha256
            self._publish(event_type, payload)

    def _mark_command_outcome(self, value: str) -> None:
        if getattr(self._local, "request_id", None):
            self._local.end_reason = value

    def _bind_final_message(self, content: str) -> str:
        """给已写入 session 的最终回复绑定稳定消息 ID 与当前 request ID。"""

        session = self.application.components.get("session")
        request_id = getattr(self._local, "request_id", None)
        if session is None or not request_id:
            return f"msg_{uuid4().hex}"
        for index in range(len(session.messages) - 1, -1, -1):
            message = session.messages[index]
            if message.role == "assistant" and message.content == content:
                message_id = message.message_id or f"msg_{uuid4().hex}"
                session.messages[index] = replace(message, message_id=message_id, request_id=request_id)
                self._bind_user_message(request_id, before_index=index)
                return message_id
        return f"msg_{uuid4().hex}"

    def _bind_user_message(self, request_id: str, *, before_index: int | None = None) -> None:
        session = self.application.components.get("session")
        input_text = getattr(self._local, "input_text", None)
        if session is None or not isinstance(input_text, str):
            return
        stop = len(session.messages) if before_index is None else before_index
        for index in range(stop - 1, -1, -1):
            message = session.messages[index]
            if message.role != "user" or message.content != input_text:
                continue
            if message.request_id not in (None, request_id):
                return
            message_id = message.message_id or f"msg_{uuid4().hex}"
            session.messages[index] = replace(message, message_id=message_id, request_id=request_id)
            return

    def _publish(self, event_type: str, payload: dict[str, Any], *, request_id: str | None = None, session_id: str | None = None) -> None:
        if request_id is None:
            request_id = getattr(self._local, "request_id", None)
        with self._lock:
            suppressed = self._suppressed_inflight_request
        if request_id is not None and request_id == suppressed and event_type not in {"session.state", "session.snapshot"}:
            return
        self.bridge.publish(event_type, payload, request_id=request_id, session_id=session_id or self.session_id or None)

    def _permission_requested(self, binding: ConfirmationBinding, request: PermissionRequest, decision: PermissionDecision) -> None:
        cancel = getattr(self._local, "cancel_event", None)
        if cancel is not None and cancel.is_set():
            raise RuntimeError("confirmation_cancelled")
        summary = self._safe_permission_summary(request, decision)
        # 使用 broker 的剩余期限并向下取整，传输延迟只会让 UI 更早关闭，不会延期确认。
        remaining = int(self.confirmations.remaining_seconds(binding))
        self._publish("permission.required", {
            "confirmation_id": binding.confirmation_id,
            "tool_call_id": binding.tool_call_id,
            "tool_name": request.tool_name,
            "risk": decision.risk_level.value,
            "summary": summary,
            "expires_in_seconds": max(0, min(120, remaining)),
        }, request_id=binding.request_id, session_id=binding.session_id)

    def _permission_resolved(self, binding: ConfirmationBinding, result: ConfirmationResult) -> None:
        self._publish("permission.resolved", {
            "confirmation_id": binding.confirmation_id,
            "tool_call_id": binding.tool_call_id,
            "allowed": result.allowed,
            "scope": result.scope.value,
        }, request_id=binding.request_id, session_id=binding.session_id)

    def _make_binding(self, request: PermissionRequest, _decision: PermissionDecision, confirmation_id: str) -> ConfirmationBinding | None:
        request_id = getattr(self._local, "request_id", None)
        if not isinstance(request_id, str) or not request.tool_call_id:
            return None
        return ConfirmationBinding(request_id, confirmation_id, request.tool_call_id, self.session_id, self.session_generation)

    def _safe_permission_summary(self, request: PermissionRequest, decision: PermissionDecision) -> str:
        operation: dict[str, str] = {}
        for key in ("command", "relative_path", "mcp_server", "mcp_tool"):
            value = request.normalized_args.get(key)
            if isinstance(value, str):
                operation[key] = value
        if request.tool_name == "deepseek_web_search":
            question = request.original_args.get("question")
            if isinstance(question, str):
                operation["公开查询"] = question
        try:
            content = json.dumps(operation, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            content = "{}"
        reason = safe_text(decision.reason, self.sensitive_values, limit=256)
        try:
            session_scope = session_allow_scope_description(request)
        except ValueError:
            session_scope = "本会话允许无法为该请求建立复用规则；请仅本次允许或拒绝。"
        return safe_text(
            f"{reason}\n本次操作：工具 {request.tool_name}；参数 {content}\n{session_scope}",
            self.sensitive_values,
            limit=1024,
        )

    @staticmethod
    def safe_code(code: str) -> str:
        import re
        return code if re.fullmatch(r"[a-z0-9_-]{1,64}", code or "") else "command_error"

    def _overflow(self) -> None:
        self.application.components.setdefault("cleanup_diagnostics", []).append("event_queue_full")
        self.bridge.mark_overflow()
        self.confirmations.reject_pending()
        self.cancel(self.active_request_id)


class _NullWriter:
    encoding = "utf-8"

    def write(self, _text: str) -> int:
        return len(_text)

    def flush(self) -> None:
        return None
