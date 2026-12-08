"""Local FastAPI, WebSocket, and static frontend entry point."""
from __future__ import annotations

from contextlib import asynccontextmanager
import asyncio
import json
from pathlib import Path
import stat
from typing import Any

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from starlette.staticfiles import StaticFiles

from newcode.application import ApplicationService
from newcode.web.protocol import (
    MAX_FRAME_BYTES, ProtocolError, parse_client_message,
)
from newcode.web.security import new_access_token, token_matches, valid_web_origin
from newcode.web.transport import WebConversationRuntime


_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_FRONTEND_DIST = _PROJECT_ROOT / "web-ui" / "dist"


def create_web_app(
    application: ApplicationService,
    *,
    port: int = 8765,
    access_token: str | None = None,
    dev_origin: str | None = None,
):
    """创建 ASGI app；application 仍是业务服务与持久资源的唯一 owner。"""

    if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
        raise ValueError("web_port_invalid")
    if dev_origin not in (None, "http://127.0.0.1:5173"):
        raise ValueError("web_origin_invalid")

    token = access_token or new_access_token()
    if not isinstance(token, str) or len(token) < 16:
        raise ValueError("web_token_invalid")
    runtime = WebConversationRuntime(application)
    connection_lock = asyncio.Lock()

    @asynccontextmanager
    async def lifespan(_app):
        runtime.start()
        yield
        stopped = await asyncio.to_thread(runtime.shutdown, 1.0)
        if not stopped:
            # worker 仍可能使用共享资源；由 worker 真正退出时完成 owner cleanup。
            application.components.setdefault("cleanup_diagnostics", []).append("web_worker_still_running")

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.application = application
    app.state.runtime = runtime
    app.state.access_token = token
    app.state.port = port

    @app.middleware("http")
    async def check_http_host_origin(request, call_next):
        host = request.headers.get("host")
        origin = request.headers.get("origin")
        if request.url.query or host != f"127.0.0.1:{port}" or (
            origin is not None and not valid_web_origin(host=host, origin=origin, port=port, dev_origin=dev_origin)
        ):
            return JSONResponse({"code": "web_origin_forbidden"}, status_code=403)
        return await call_next(request)

    @app.get("/health")
    async def health():
        return JSONResponse({"status": "ok"})

    @app.get("/ws")
    async def websocket_requires_upgrade():
        # 防止 SPA fallback 把普通 HTTP GET /ws 误当成页面；WS 路由仍独立匹配。
        return JSONResponse({"code": "web_message_invalid"}, status_code=426)

    frontend_dist = _validated_frontend_dist(_FRONTEND_DIST)
    if frontend_dist is None:
        @app.get("/")
        async def no_frontend_yet():
            return JSONResponse({"code": "web_frontend_unavailable"}, status_code=503)

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket):
        host = websocket.headers.get("host")
        origin = websocket.headers.get("origin")
        if websocket.url.query or not valid_web_origin(host=host, origin=origin, port=port, dev_origin=dev_origin):
            await websocket.close(code=4403)
            return
        await websocket.accept()
        attempts = 0
        try:
            first = await websocket.receive()
            raw = first.get("text")
            if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_FRAME_BYTES:
                await _ws_error(websocket, "web_message_invalid")
                await websocket.close(code=4400)
                return
            try:
                message = parse_client_message(raw)
            except ProtocolError as exc:
                await _ws_error(websocket, exc.code)
                await websocket.close(code=4400)
                return
            if message.type != "auth" or not token_matches(token, message.fields["token"]):
                attempts += 1
                await _ws_error(websocket, "web_auth_required")
                await websocket.close(code=4401 if attempts <= 5 else 4429)
                return
            if connection_lock.locked():
                await _ws_error(websocket, "session_busy")
                await websocket.close(code=4429)
                return
            await connection_lock.acquire()
            queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
            loop = asyncio.get_running_loop()
            runtime.attach(loop, queue)
            sender = asyncio.create_task(_send_events(websocket, runtime))
            seen_request_ids: set[str] = set()
            try:
                while True:
                    incoming = await websocket.receive()
                    if incoming.get("type") == "websocket.disconnect":
                        break
                    raw = incoming.get("text")
                    if not isinstance(raw, str):
                        runtime._publish("server.error", {"code": "web_message_invalid"})
                        continue
                    try:
                        client_message = parse_client_message(raw)
                    except ProtocolError as exc:
                        runtime._publish("server.error", {"code": exc.code})
                        continue
                    kind = client_message.type
                    fields = client_message.fields
                    if kind == "auth":
                        runtime._publish("server.error", {"code": "web_message_invalid"})
                    elif kind == "connection.ping":
                        runtime._publish("connection.pong", {})
                    elif kind == "turn.submit":
                        request_id = fields["request_id"]
                        if request_id in seen_request_ids:
                            runtime._publish("turn.rejected", {"code": "request_id_reused"}, request_id=request_id)
                        elif fields["text"].strip().lower() in {"/exit", "/quit", "exit"}:
                            seen_request_ids.add(request_id)
                            runtime._publish("turn.rejected", {"code": "command_unsupported"}, request_id=request_id)
                        elif not fields["text"].strip():
                            seen_request_ids.add(request_id)
                            runtime._publish("turn.rejected", {"code": "web_message_invalid"}, request_id=request_id)
                        elif len(seen_request_ids) >= 4096:
                            runtime._publish("turn.rejected", {"code": "request_id_reused"}, request_id=request_id)
                        else:
                            seen_request_ids.add(request_id)
                            if not runtime.submit(request_id, fields["text"]):
                                code = "session_busy" if runtime.is_busy else "web_start_failed"
                                runtime._publish("turn.rejected", {"code": code}, request_id=request_id, session_id=runtime.session_id)
                    elif kind == "permission.respond":
                        accepted = runtime.respond_permission(
                            request_id=fields["request_id"],
                            confirmation_id=fields["confirmation_id"],
                            tool_call_id=fields["tool_call_id"],
                            choice=fields["choice"],
                        )
                        if accepted:
                            runtime._publish(
                                "permission.accepted",
                                {
                                    "confirmation_id": fields["confirmation_id"],
                                    "tool_call_id": fields["tool_call_id"],
                                },
                                request_id=fields["request_id"],
                                session_id=runtime.session_id,
                            )
                        else:
                            runtime._publish(
                                "server.error",
                                {
                                    "code": "confirmation_stale",
                                    "confirmation_id": fields["confirmation_id"],
                                    "tool_call_id": fields["tool_call_id"],
                                },
                                request_id=fields["request_id"],
                                session_id=runtime.session_id,
                            )
                    elif kind == "turn.cancel":
                        if not runtime.cancel(fields["request_id"], acknowledge=True):
                            runtime._publish("server.error", {"code": "turn_cancel_requested"}, request_id=fields["request_id"], session_id=runtime.session_id)
            finally:
                runtime.detach()
                sender.cancel()
                try:
                    await sender
                except asyncio.CancelledError:
                    pass
                connection_lock.release()
        except WebSocketDisconnect:
            runtime.detach()
        except Exception:
            runtime.detach()
            try:
                await _ws_error(websocket, "web_message_invalid")
            except Exception:
                pass

    # Starlette/FastAPI 按注册顺序匹配路由。静态 mount 最后注册，不能遮蔽
    # 上面的 /health 或 /ws；follow_symlink=False 拒绝静态目录内的链接逃逸。
    if frontend_dist is not None:
        app.mount("/", StaticFiles(directory=str(frontend_dist), html=True, follow_symlink=False), name="web-frontend")

    return app


def _validated_frontend_dist(candidate: Path) -> Path | None:
    """只托管仓库固定 web-ui/dist，缺少构建时保留 API 并明确提示。"""

    try:
        candidate = Path(candidate)
        project_root = _PROJECT_ROOT.resolve(strict=True)
        # 不跟随构建目录中的 symlink/junction；逐段检查，避免父目录是 reparse point。
        relative = candidate.relative_to(_PROJECT_ROOT)
        cursor = _PROJECT_ROOT
        for part in relative.parts:
            cursor = cursor / part
            info = cursor.lstat()
            attrs = getattr(info, "st_file_attributes", 0)
            if stat.S_ISLNK(info.st_mode) or attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
                return None
        index_info = (candidate / "index.html").lstat()
        index_attrs = getattr(index_info, "st_file_attributes", 0)
        if not stat.S_ISREG(index_info.st_mode) or stat.S_ISLNK(index_info.st_mode) or index_attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
            return None
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(project_root) or not resolved.is_dir():
            return None
        return resolved
    except (OSError, ValueError, RuntimeError):
        return None


async def _send_events(websocket, runtime: WebConversationRuntime) -> None:
    from newcode.web.transport import EventQueueOverflow
    try:
        while True:
            event = await runtime.bridge.get()
            await websocket.send_json(event)
    except EventQueueOverflow:
        try:
            await websocket.send_json({
                "type": "server.error",
                "seq": runtime.bridge.current_sequence,
                "payload": {"code": "event_queue_full"},
            })
        finally:
            try:
                await websocket.close(code=1013)
            except Exception:
                pass


async def _ws_error(websocket, code: str) -> None:
    # 认证 token、异常文字及请求原文绝不回显。
    await websocket.send_json({"type": "server.error", "seq": 1, "payload": {"code": code}})
