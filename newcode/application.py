"""CLI 与后续交互入口共用的应用服务和会话控制器。"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from threading import Condition, RLock
from time import monotonic
from typing import Any
from uuid import uuid4
from pathlib import Path
import os

from newcode.commands.dispatcher import CommandDispatcher
from newcode.commands.types import (
    CommandOutcome,
    CommandOutcomeKind,
    CommandParseKind,
)
from newcode.commands.ui import UIControl
from newcode.permissions.types import (
    ConfirmationResult,
    ConfirmationScope,
    PermissionDecision,
    PermissionRequest,
)


@dataclass(frozen=True)
class CleanupFailure:
    """不含原始异常内容的资源清理诊断。"""

    resource: str
    code: str = "cleanup_failed"


class ApplicationService:
    """共享依赖容器和唯一、可重复调用的资源关闭 owner。

    Cleanup 由调用方注册并给出顺序。每个 key 只能注册一次；执行前即标记
    已消费，因此回调重入或 CLI 外层 finally 不会造成重复 shutdown。
    """

    def __init__(self, **components: object) -> None:
        self.components = dict(components)
        self._lock = RLock()
        self._cleanups: dict[str, tuple[int, Callable[[], object]]] = {}
        self._closed: set[str] = set()
        self._trace_deadline: float | None = None
        self.cleanup_failures: list[CleanupFailure] = []

    def local_trace(self, workspace, *, expected_root=None, domain="cli"):
        """仅供本机授权的宿主启动时使用。失败只留固定类别，不暴露路径。"""
        port = None
        try:
            from newcode.trace.policy import load_binding
            binding = load_binding(workspace, domain=domain)
            if binding is None or (expected_root is not None and binding.workspace != expected_root):
                return None
            from newcode.trace import TraceRecorder
            from newcode.trace.writer import open_sink
            port = open_sink(binding)
            recorder = TraceRecorder(origin="cli", sink=port)
            def close_trace():
                with self._lock:
                    if self._trace_deadline is None:
                        self._trace_deadline = monotonic() + 0.27
                    deadline = self._trace_deadline
                port.close(deadline=deadline)

            self.register_cleanup("trace" if domain == "cli" else "trace_" + domain, close_trace, order=51)
            self.components["trace_health" if domain == "cli" else "trace_health_"+domain] = recorder.health
            return recorder
        except Exception:
            if port is not None:
                port.close()
            self.components["trace_error"] = "unavailable"
            return None

    def register_cleanup(
        self,
        resource: str,
        callback: Callable[[], object],
        *,
        order: int,
    ) -> None:
        if not resource or not callable(callback):
            raise ValueError("cleanup_registration_invalid")
        with self._lock:
            if resource in self._cleanups:
                raise ValueError("cleanup_owner_duplicate")
            if resource in self._closed:
                raise ValueError("application_resource_already_closed")
            self._cleanups[resource] = (order, callback)

    def owns_resource(self, resource: str) -> bool:
        with self._lock:
            return resource in self._cleanups

    def close_resource(self, resource: str) -> None:
        with self._lock:
            item = self._cleanups.get(resource)
            if item is None or resource in self._closed:
                return
            self._closed.add(resource)
            callback = item[1]
        try:
            callback()
        except Exception:
            with self._lock:
                self.cleanup_failures.append(CleanupFailure(resource))

    def close_through(self, *, order: int) -> None:
        with self._lock:
            resources = sorted(
                (name for name, (priority, _) in self._cleanups.items() if priority <= order),
                key=lambda name: (self._cleanups[name][0], name),
            )
        for resource in resources:
            self.close_resource(resource)

    def close(self) -> None:
        """关闭全部资源；单项失败不阻断后续资源。"""

        self.close_through(order=2**31 - 1)

    def is_closed(self, resource: str) -> bool:
        with self._lock:
            return resource in self._closed


def create_application_service(**components: object) -> ApplicationService:
    """为 CLI 或测试创建依赖可注入的共享服务容器。"""

    return ApplicationService(**components)


def create_cli_application(
    config_path: Path,
    *,
    memory_generator: Callable[[Any, Any], object],
    child_provider_factory: Callable[[Any, str], object],
    factories: dict[str, Callable[..., Any]] | None = None,
) -> ApplicationService:
    """创建 CLI/Web 共用的基础依赖；本 Phase 仅由 CLI 调用此工厂。

    配置、Provider、基础工具、Permission rules、MCP 与本地存储在一个
    可注入边界中创建。任何后续构造失败都关闭已创建的 MCP 资源。
    """

    from newcode.config import load_config, resolve_api_key
    from newcode.memory.service import MemoryService
    from newcode.memory.store import MemoryStore
    from newcode.mcp.adapter import MCPToolAdapter
    from newcode.mcp.config import load_mcp_config
    from newcode.mcp.manager import MCPManager
    from newcode.mcp.naming import MCPToolSchemaError, validate_input_schema
    from newcode.mcp.runtime import MCPRuntime
    from newcode.permissions.loader import load_permission_rules
    from newcode.persistence import SessionArchive
    from newcode.providers.deepseek import DeepSeekProvider
    from newcode.session import ChatSession
    from newcode.teams.config import load_team_config
    from newcode.teams.coordinator import CoordinatorPolicy
    from newcode.tools.registry import create_default_registry
    from newcode.tools.types import ToolContext

    injected = factories or {}

    def factory(name: str, default: Callable[..., Any]) -> Callable[..., Any]:
        return injected.get(name, default)

    config = factory("load_config", load_config)(Path(config_path))
    api_key = factory("resolve_api_key", resolve_api_key)(config.api_key_env)
    provider = factory("provider", DeepSeekProvider)(config=config, api_key=api_key)
    registry = factory("registry", create_default_registry)()
    from newcode.tools.weather import WeatherTool

    registry.register(WeatherTool(), read_only=True, do_visible=True)
    from newcode.tools.web_search import DeepSeekSearchTool

    if callable(search_web := getattr(provider, "search_web", None)):
        registry.register(DeepSeekSearchTool(search_web), read_only=True, do_visible=True)
    tool_context = factory("tool_context", ToolContext)(
        workspace_root=Path(config.workspace_root),
        default_timeout_seconds=config.tool_timeout_seconds,
        command_timeout_seconds=config.command_timeout_seconds,
        sensitive_values=(api_key,),
    )
    permission_rules = factory("permission_rules", load_permission_rules)(tool_context.workspace_root)
    mcp_runtime = factory("mcp_runtime", MCPRuntime)()
    manager: Any | None = None
    app = ApplicationService()
    app.register_cleanup("mcp_runtime", mcp_runtime.shutdown, order=70)
    try:
        mcp_config = factory("mcp_config", load_mcp_config)(tool_context.workspace_root)
        manager = factory("mcp_manager", MCPManager)(mcp_config.servers.values(), runtime=mcp_runtime)
        app.register_cleanup("mcp_manager", manager.shutdown, order=60)
        team_settings = factory("team_config", load_team_config)(tool_context.workspace_root).config
        coordinator = factory("coordinator", CoordinatorPolicy.from_config)(team_settings, os.environ)
        discovered = {} if coordinator.enabled else manager.discover_all()
        diagnostics = [
            f"MCP server unavailable ({name}): {error.code}"
            for name, error in mcp_config.errors.items()
        ]
        for name, descriptors in discovered.items():
            config_entry = mcp_config.servers[name]
            for descriptor in descriptors:
                try:
                    factory("schema_validator", validate_input_schema)(descriptor.input_schema)
                    registry.register(
                        factory("mcp_adapter", MCPToolAdapter)(manager, config_entry, descriptor),
                        read_only=False,
                        do_visible=True,
                    )
                except (MCPToolSchemaError, ValueError):
                    diagnostics.append(f"MCP tool unavailable ({name}): mcp_tool_schema_invalid")
        archive = factory("session_archive", SessionArchive)(
            tool_context.workspace_root,
            sensitive_values=tool_context.sensitive_values,
        )
        memory = factory("memory_service", MemoryService)(
            factory("memory_store", MemoryStore)(
                tool_context.workspace_root,
                sensitive_values=tool_context.sensitive_values,
            ),
            lambda request: memory_generator(provider, request),
            sensitive_values=tool_context.sensitive_values,
        )
        app.components.update({
            "config": config,
            "provider": provider,
            "session": factory("session", ChatSession)(),
            "registry": registry,
            "tool_context": tool_context,
            "permission_rules": permission_rules,
            "session_archive": archive,
            "memory_service": memory,
            "mcp_manager": manager,
            "mcp_runtime": mcp_runtime,
            "mcp_status_summary": (
                f"MCP 已配置 {len(mcp_config.servers)} 个服务，"
                f"已发现 {sum(len(items) for items in discovered.values())} 个工具。"
            ),
            "startup_diagnostics": tuple(diagnostics),
            "subagent_provider_factory": child_provider_factory(config, api_key),
        })
        app.register_cleanup("memory", memory.shutdown, order=40)
        return app
    except BaseException:
        app.close()
        raise


@dataclass(frozen=True)
class ConversationSubmission:
    """输入分派结果；纯文本仅以 AI_INPUT 返回，不在此调用模型。"""

    outcome: CommandOutcome
    parse_kind: CommandParseKind


class ConversationController:
    """无终端依赖的输入分派和 AgentLoop 事件入口。"""

    def __init__(self, dispatcher: CommandDispatcher) -> None:
        self.dispatcher = dispatcher

    def submit(
        self,
        text: str,
        *,
        runtime: object | Callable[[], object],
        ui: UIControl,
    ) -> ConversationSubmission:
        parsed = self.dispatcher.dispatch_input(text, ui)
        if parsed.kind is CommandParseKind.TEXT:
            return ConversationSubmission(
                CommandOutcome(CommandOutcomeKind.AI_INPUT, ai_input=text), parsed.kind
            )
        if parsed.kind is CommandParseKind.COMMAND and parsed.command is not None:
            selected_runtime = runtime() if callable(runtime) else runtime
            outcome = self.dispatcher.execute(parsed.command, selected_runtime, ui)
            return ConversationSubmission(outcome, parsed.kind)
        return ConversationSubmission(
            CommandOutcome(CommandOutcomeKind.HANDLED), parsed.kind
        )

    @staticmethod
    def run_agent_input(
        agent_loop: Any,
        text: str,
        *,
        mode: Any,
        cancel_flag: Any | None = None,
        trace: Any | None = None,
        input_kind: str = "plain",
    ) -> Iterator[Any]:
        """委托给现有同步 AgentLoop；不复制执行、权限或调度逻辑。"""

        if trace is not None:
            from newcode.agent.loop import AgentLoop
            from newcode.trace.recorder import observe, trace_options

            run = agent_loop.run
            options = trace_options(run, AgentLoop.run, trace, input_kind=input_kind)
            if not options:
                # 旧签名收不到句柄。入口代为认领，复用封口句柄时同样撤销续接资格。
                observe(trace, lambda: trace.claim(agent_loop.session))
            return run(text, mode=mode, cancel_flag=cancel_flag, **options)
        return agent_loop.run(text, mode=mode, cancel_flag=cancel_flag)


@dataclass(frozen=True)
class ConfirmationBinding:
    """一次确认的完整身份；由受信任的 controller 提供，不能来自页面。"""

    request_id: str
    confirmation_id: str
    tool_call_id: str
    session_id: str
    generation: int


@dataclass(frozen=True)
class ConfirmationDiagnostic:
    """有界且不含操作正文的确认生命周期记录。"""

    event: str
    confirmation_id: str | None
    request_id: str | None
    tool_call_id: str | None
    reason: str


@dataclass
class _PendingConfirmation:
    binding: ConfirmationBinding
    deadline: float
    choice: str | None = None
    timed_out: bool = False


class SynchronousConfirmationBroker:
    """把既有同步 PermissionConfirmer 接到 request-bound responder。

    `binding_provider` 必须从运行时调用上下文提供完整身份。缺少任何字段、
    没有 responder、超时、关闭、重复或不匹配回复都会 fail closed。
    """

    def __init__(
        self,
        *,
        binding_provider: Callable[[PermissionRequest, PermissionDecision, str], ConfirmationBinding | None],
        request_sink: Callable[[ConfirmationBinding, PermissionRequest, PermissionDecision], None],
        resolution_sink: Callable[[ConfirmationBinding, ConfirmationResult], None] | None = None,
        timeout_seconds: float = 120.0,
        diagnostic_limit: int = 128,
    ) -> None:
        if (not isinstance(timeout_seconds, (int, float)) or isinstance(timeout_seconds, bool) or timeout_seconds <= 0
                or type(diagnostic_limit) is not int or diagnostic_limit < 1):
            raise ValueError("confirmation_timeout_invalid")
        self._binding_provider = binding_provider
        self._request_sink = request_sink
        self._resolution_sink = resolution_sink or (lambda _binding, _result: None)
        self._timeout = timeout_seconds
        self._condition = Condition()
        self._pending: dict[str, _PendingConfirmation] = {}
        self._diagnostics: deque[ConfirmationDiagnostic] = deque(maxlen=diagnostic_limit)
        self._closed = False

    @property
    def diagnostics(self) -> tuple[ConfirmationDiagnostic, ...]:
        with self._condition:
            return tuple(self._diagnostics)

    def _record_locked(
        self,
        event: str,
        *,
        binding: ConfirmationBinding | None = None,
        confirmation_id: str | None = None,
        reason: str,
    ) -> None:
        self._diagnostics.append(ConfirmationDiagnostic(
            event=event,
            confirmation_id=_safe_confirmation_identity(
                binding.confirmation_id if binding is not None else confirmation_id
            ),
            request_id=_safe_confirmation_identity(binding.request_id) if binding is not None else None,
            tool_call_id=_safe_confirmation_identity(binding.tool_call_id) if binding is not None else None,
            reason=reason,
        ))

    def confirm(
        self,
        request: PermissionRequest,
        decision: PermissionDecision,
    ) -> ConfirmationResult:
        confirmation_id = uuid4().hex
        try:
            binding = self._binding_provider(request, decision, confirmation_id)
        except Exception:
            with self._condition:
                self._record_locked("rejected", confirmation_id=confirmation_id, reason="identity_unavailable")
            return _denied("Confirmation identity is unavailable.")
        if not _valid_binding(binding, confirmation_id):
            with self._condition:
                self._record_locked("rejected", binding=binding, confirmation_id=confirmation_id, reason="identity_invalid")
            return _denied("Confirmation identity is unavailable.")

        deadline = monotonic() + self._timeout
        with self._condition:
            if self._closed or self._pending:
                self._record_locked(
                    "rejected", binding=binding,
                    reason="broker_closed" if self._closed else "confirmation_in_progress",
                )
                return _denied("Confirmation channel is unavailable.")
            pending = _PendingConfirmation(binding, deadline)
            self._pending[confirmation_id] = pending
            self._record_locked("requested", binding=binding, reason="pending")
        try:
            self._request_sink(binding, request, decision)
        except Exception:
            with self._condition:
                self._pending.pop(confirmation_id, None)
                self._record_locked("rejected", binding=binding, reason="request_delivery_failed")
            return _denied("Confirmation request could not be delivered.")

        with self._condition:
            while True:
                current = self._pending.get(confirmation_id)
                if current is None:
                    self._record_locked("rejected", binding=binding, reason="pending_removed")
                    cause = "timeout" if pending.timed_out else "confirmation_interrupted"
                    return _denied("Confirmation is no longer pending.", cause)
                choice = current.choice
                if choice is not None:
                    self._pending.pop(confirmation_id, None)
                    result = _confirmation_result(choice)
                    self._record_locked(
                        "resolved", binding=binding,
                        reason={"n": "deny", "o": "allow_once", "s": "allow_session"}[choice],
                    )
                    try:
                        self._resolution_sink(binding, result)
                    except Exception:
                        self._record_locked("diagnostic", binding=binding, reason="resolution_delivery_failed")
                    return result
                remaining = deadline - monotonic()
                if self._closed or remaining <= 0:
                    self._pending.pop(confirmation_id, None)
                    self._record_locked(
                        "rejected", binding=binding,
                        reason="broker_closed" if self._closed else "timeout",
                    )
                    result = _denied("Confirmation expired or was cancelled.",
                                     "confirmation_interrupted" if self._closed else "timeout")
                    try:
                        self._resolution_sink(binding, result)
                    except Exception:
                        self._record_locked("diagnostic", binding=binding, reason="resolution_delivery_failed")
                    return result
                self._condition.wait(remaining)

    def respond(self, binding: ConfirmationBinding, choice: str) -> bool:
        """仅接受当前 pending 且完整匹配的一次 n/o/s 回复。"""

        with self._condition:
            return self._accept_locked(binding, choice)

    def respond_client(
        self,
        *,
        request_id: str,
        confirmation_id: str,
        tool_call_id: str,
        session_id: str,
        generation: int,
        choice: str,
    ) -> bool:
        """以客户端可见 ID 查找 binding，并由服务端补全 scope 身份。"""

        with self._condition:
            current = self._pending.get(confirmation_id)
            if current is None:
                self._record_locked(
                    "rejected", confirmation_id=confirmation_id, reason="not_pending_or_stale",
                )
                return False
            binding = current.binding
            if (
                binding.request_id != request_id
                or binding.tool_call_id != tool_call_id
                or binding.session_id != session_id
                or binding.generation != generation
            ):
                self._record_locked("rejected", binding=binding, reason="binding_mismatch")
                return False
            return self._accept_locked(binding, choice)

    def _accept_locked(self, binding: ConfirmationBinding, choice: str) -> bool:
        if not isinstance(binding, ConfirmationBinding):
            self._record_locked("rejected", reason="binding_invalid")
            return False
        current = self._pending.get(binding.confirmation_id)
        if self._closed:
            self._record_locked("rejected", binding=binding, reason="broker_closed")
            return False
        if current is None or current.binding != binding:
            self._record_locked("rejected", binding=binding, reason="not_pending_or_stale")
            return False
        if not isinstance(choice, str) or choice not in {"n", "o", "s"}:
            self._record_locked("rejected", binding=binding, reason="choice_invalid")
            return False
        if current.choice is not None:
            self._record_locked("rejected", binding=binding, reason="decision_already_received")
            return False
        if monotonic() >= current.deadline:
            current.timed_out = True
            self._pending.pop(binding.confirmation_id, None)
            self._condition.notify_all()
            self._record_locked("rejected", binding=binding, reason="timeout")
            return False
        current.choice = choice
        self._record_locked(
            "accepted", binding=binding,
            reason={"n": "deny", "o": "allow_once", "s": "allow_session"}[choice],
        )
        self._condition.notify_all()
        return True

    def remaining_seconds(self, binding: ConfirmationBinding) -> float:
        """返回当前未决确认的剩余秒数；不为显示重新启动或延长计时。"""

        with self._condition:
            current = self._pending.get(binding.confirmation_id)
            if current is None or current.binding != binding or current.choice is not None:
                return 0.0
            return max(0.0, current.deadline - monotonic())

    def current_binding(self) -> ConfirmationBinding | None:
        """仅供服务端当前 scope 校验；客户端不能提交完整 binding。"""

        with self._condition:
            if len(self._pending) != 1:
                return None
            current = next(iter(self._pending.values()))
            if current.choice is not None or monotonic() >= current.deadline:
                return None
            return current.binding

    def reject_pending(self) -> None:
        """断连/取消时拒绝当前确认，但允许后续连接继续使用 broker。"""

        with self._condition:
            for pending in self._pending.values():
                self._record_locked("rejected", binding=pending.binding, reason="connection_lost_or_cancelled")
            self._pending.clear()
            self._condition.notify_all()

    def close(self) -> None:
        with self._condition:
            self._closed = True
            for pending in self._pending.values():
                self._record_locked("rejected", binding=pending.binding, reason="broker_closed")
            self._pending.clear()
            self._condition.notify_all()


def _valid_binding(binding: ConfirmationBinding | None, confirmation_id: str) -> bool:
    return (
        isinstance(binding, ConfirmationBinding)
        and binding.confirmation_id == confirmation_id
        and all(
            isinstance(value, str) and 0 < len(value) <= 128
            for value in (binding.request_id, binding.confirmation_id, binding.tool_call_id, binding.session_id)
        )
        and isinstance(binding.generation, int)
        and binding.generation >= 0
    )


def _safe_confirmation_identity(value: str | None) -> str | None:
    import re

    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value, re.ASCII):
        return value
    return None


def _denied(reason: str, cause: str = "unknown") -> ConfirmationResult:
    return ConfirmationResult(False, ConfirmationScope.ONCE, reason, cause=cause)


def _confirmation_result(choice: str) -> ConfirmationResult:
    if choice == "o":
        return ConfirmationResult(True, ConfirmationScope.ONCE, "Allowed once by UI confirmation.", cause="user_allowed")
    if choice == "s":
        return ConfirmationResult(True, ConfirmationScope.SESSION, "Allowed for this session by UI confirmation.", cause="user_allowed")
    return _denied("Denied by UI confirmation.", cause="user_denied")
