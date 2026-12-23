from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import TextIO
from types import SimpleNamespace

from newcode.agent import (
    AgentFinalAnswer,
    AgentLoop,
    AgentStopped,
    AgentTextDelta,
    AgentToolCallStarted,
    AgentToolError,
    AgentToolResult,
    AgentUsage,
    StopReason,
)
from newcode.agent.mode import AgentMode
from newcode.application import (
    ApplicationService,
    ConversationController,
    create_application_service,
    create_cli_application,
)
from newcode.commands.builtins import CommandRuntime, create_builtin_registry
from newcode.commands.dispatcher import CommandDispatcher
from newcode.commands.types import CommandOutcomeKind, CommandParseKind
from newcode.commands.ui import CLIUIControl
from newcode.commands.ui import UIControl
from newcode.context.manager import ContextManager
from newcode.hooks.actions import (
    BoundedHostResolver, HookActionRunner, HookToolGateway, PinnedHttpsTransport,
)
from newcode.hooks.engine import HookEngine
from newcode.hooks.loader import load_hook_rules
from newcode.hooks.types import HookContext, HookEvent
from newcode.config import ConfigError, load_config, resolve_api_key
from newcode.config import DEFAULT_MAX_ITERATIONS
from newcode.agent import AgentLoopConfig
from newcode.mcp.adapter import MCPToolAdapter
from newcode.mcp.config import load_mcp_config
from newcode.mcp.manager import MCPManager
from newcode.mcp.naming import MCPToolSchemaError, validate_input_schema
from newcode.mcp.runtime import MCPRuntime
from newcode.permissions.confirmer import CliPermissionConfirmer, PermissionConfirmer
from newcode.permissions.loader import PermissionRulesLoadResult, load_permission_rules
from newcode.permissions.manager import PermissionManager
from newcode.permissions.types import PermissionMode
from newcode.providers.base import ChatProvider
from newcode.providers.deepseek import DeepSeekProvider
from newcode.memory.service import MemoryGenerationRequest, MemoryService
from newcode.memory.store import MemoryStore
from newcode.persistence import SessionArchive, SessionArchiveError
from newcode.session import ChatMessage, ChatSession
from newcode.trace import flows, TraceRecorder, Turn, emit
from newcode.trace.recorder import safe_begin, safe_close
from newcode.tools.registry import ToolRegistry, create_default_registry
from newcode.tools.types import ToolContext
from newcode.skills.commands import SkillCommandDispatcher, SkillCommandOverlay
from newcode.skills.discovery import SkillDiscovery
from newcode.skills.policy import visible_tool_names
from newcode.skills.runner import SkillRunner
from newcode.skills.state import ActiveSkillState
from newcode.subagents.discovery import AgentDiscovery
from newcode.subagents.manager import SubAgentManager
from newcode.subagents.runner import ProviderFactory, SubAgentRunner
from newcode.subagents.types import AgentCatalog, SessionScope, WorkerResult
from newcode.worktrees.git import WorktreeGitAdapter
from newcode.worktrees.manager import WorktreeManager
from newcode.worktrees.setup import load_worktree_config
from newcode.worktrees.types import WorktreeSetupPolicy
from newcode.teams.config import load_team_config
from newcode.teams.coordinator import CoordinatorPolicy
from newcode.teams.runtime import TeamAttachment, TeamRunnerFactory
from newcode.teams.tools import register_team_tools, registry_without_team_tools
from newcode.teams.types import TeamError
from newcode.teams.integration import IntegrationBarrier


DEFAULT_CONFIG_PATH = Path("config.yaml")
EXIT_COMMANDS = {"/exit", "/quit", "exit"}
PLAN_COMMAND = "/plan"
DO_COMMAND = "/do"
COMPACT_COMMAND = "/compact"
SESSIONS_COMMAND = "/sessions"
RESUME_COMMAND = "/resume"


def _confirm_team_integration(manager, context, bound):
    """绑定本次 B/T/M/digest 的单写者确认；不生成 Permission session grant。"""
    from newcode.permissions.types import (
        ConfirmationScope, PermissionDecision, PermissionDecisionValue,
        PermissionLayer, PermissionRequest, RiskLevel,
    )
    from newcode.teams.store import sanitize
    safe = sanitize(bound, context.sensitive_values)
    reason = "确认集成期间没有外部 Git/编辑器/写入者；仅本次允许：" + json.dumps(safe, ensure_ascii=False, sort_keys=True)
    request = PermissionRequest("team_integrate", safe, safe, context.workspace_root, manager.mode)
    decision = PermissionDecision(PermissionDecisionValue.REQUIRE_CONFIRMATION, "team_integrate", reason,
        RiskLevel.HIGH, None, PermissionLayer.HITL_CONFIRMATION)
    try:
        result = manager.confirmer.confirm(request, decision)
        return result.allowed is True and result.scope is ConfirmationScope.ONCE
    except Exception:
        return False


class _CLIProviderFactory:
    """仅封装当前配置模型；每次调用建立独立、有界请求超时的 client。"""

    def __init__(self, config, api_key: str, *, client_factory=None) -> None:
        self.config = config
        self._api_key = api_key
        self._client_factory = client_factory

    @property
    def available_models(self) -> tuple[str, ...]:
        return (self.config.model,)

    @property
    def default_model(self) -> str:
        return self.config.model

    def create(self, model: str, *, timeout_seconds: float) -> ChatProvider:
        if model != self.config.model:
            raise RuntimeError("subagent_model_unavailable")
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or timeout_seconds <= 0:
            raise RuntimeError("subagent_model_unavailable")
        request_timeout = min(float(timeout_seconds), 60.0)
        if self._client_factory is None:
            from openai import OpenAI

            client = OpenAI(
                api_key=self._api_key,
                base_url=self.config.base_url,
                timeout=request_timeout,
            )
        else:
            client = self._client_factory(
                api_key=self._api_key,
                base_url=self.config.base_url,
                timeout=request_timeout,
            )
        return DeepSeekProvider(config=self.config, api_key=self._api_key, client=client)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="newcode")
    parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG_PATH),
        help="配置文件路径，默认 config.yaml",
    )
    parser.add_argument("--web", action="store_true", help="启动仅监听本机的网页控制入口")
    parser.add_argument("--web-port", type=int, default=8765, help="网页入口端口（默认 8765）")
    parser.add_argument("--web-dev", action="store_true", help="仅允许固定 Vite 开发 Origin（127.0.0.1:5173）")
    args = parser.parse_args(argv)

    application: ApplicationService | None = None
    memory_cleanup_state = {"attempted": False}
    try:
        try:
            application = create_cli_application(
                Path(args.config),
                memory_generator=lambda provider, request: _generate_memory(provider, request),
                child_provider_factory=lambda config, api_key: _CLIProviderFactory(config, api_key),
                factories={
                    "load_config": load_config,
                    "resolve_api_key": resolve_api_key,
                    "provider": DeepSeekProvider,
                    "registry": create_default_registry,
                    "tool_context": ToolContext,
                    "permission_rules": load_permission_rules,
                    "mcp_config": load_mcp_config,
                    "mcp_runtime": MCPRuntime,
                    "mcp_manager": MCPManager,
                    "schema_validator": validate_input_schema,
                    "mcp_adapter": MCPToolAdapter,
                    "session_archive": SessionArchive,
                    "memory_store": MemoryStore,
                    "memory_service": MemoryService,
                    "team_config": load_team_config,
                    "coordinator": CoordinatorPolicy.from_config,
                    "session": ChatSession,
                },
            )
        except ConfigError as exc:
            print(f"配置错误：{exc}", file=sys.stderr)
            return 1
        except Exception:
            print("启动失败：startup_failed", file=sys.stderr)
            return 1
        for message in application.components["startup_diagnostics"]:
            print(message, file=sys.stderr)
        if args.web:
            if isinstance(args.web_port, bool) or not 1024 <= args.web_port <= 65535:
                print("网页启动失败：web_start_failed", file=sys.stderr)
                return 1
            try:
                return _serve_web(application, args.web_port, dev_mode=args.web_dev)
            except Exception:
                print("网页启动失败：web_start_failed", file=sys.stderr)
                return 1
        application.components["memory_cleanup_state"] = memory_cleanup_state
        return run_conversation(
            provider=application.components["provider"],
            session=application.components["session"],
            registry=application.components["registry"],
            tool_context=application.components["tool_context"],
            permission_mode=application.components["config"].permission_mode,
            permission_rules=application.components["permission_rules"],
            session_archive=application.components["session_archive"],
            memory_service=application.components["memory_service"],
            mcp_status_summary=application.components["mcp_status_summary"],
            memory_cleanup_state=memory_cleanup_state,
            subagent_provider_factory=application.components["subagent_provider_factory"],
            application_service=application,
        )
    finally:
        if application is not None and not application.components.get("web_deferred_cleanup"):
            application.close()


def _serve_web(application: ApplicationService, port: int, *, dev_mode: bool = False) -> int:
    """启动 loopback-only ASGI 服务；地址和 token 只显示在启动终端。"""

    import uvicorn
    from newcode.web.app import create_web_app

    web_app = create_web_app(
        application,
        port=port,
        dev_origin="http://127.0.0.1:5173" if dev_mode else None,
    )
    host = "127.0.0.1"
    print(f"NewCode 网页地址：http://{host}:{port}", file=sys.stderr)
    print(f"NewCode 网页访问令牌：{web_app.state.access_token}", file=sys.stderr)
    print("请打开网页并输入令牌连接。", file=sys.stderr)
    uvicorn.run(web_app, host=host, port=port, log_level="warning", ws_max_size=64 * 1024)
    return 0


def run_conversation(
    provider: ChatProvider,
    session: ChatSession,
    *,
    registry: ToolRegistry | None = None,
    tool_context: ToolContext | None = None,
    input_func: Callable[[str], str] = input,
    output: TextIO = sys.stdout,
    error_output: TextIO = sys.stderr,
    permission_manager: PermissionManager | None = None,
    permission_confirmer: PermissionConfirmer | None = None,
    permission_mode: PermissionMode = PermissionMode.DEFAULT,
    permission_rules: PermissionRulesLoadResult | None = None,
    context_manager: ContextManager | None = None,
    session_archive: SessionArchive | None = None,
    memory_service: MemoryService | None = None,
    mcp_status_summary: str = "MCP 状态未提供。",
    memory_cleanup_state: dict[str, bool] | None = None,
    subagent_provider_factory: ProviderFactory | None = None,
    agent_user_home: Path | None = None,
    worktree_manager: WorktreeManager | None = None,
    team_attachment: TeamAttachment | None = None,
    application_service: ApplicationService | None = None,
    ui_control: UIControl | None = None,
    agent_event_sink: Callable[[object], None] | None = None,
    cancel_flag_provider: Callable[[], object | None] | None = None,
    permission_manager_provider: Callable[[], PermissionManager | None] | None = None,
    trace_recorder: TraceRecorder | None = None,
) -> int:
    application = application_service or create_application_service(
        provider=provider,
        session=session,
        registry=registry,
        tool_context=tool_context,
        session_archive=session_archive,
        memory_service=memory_service,
    )
    application.components.update({
        "provider": provider,
        "session": session,
        "registry": registry,
        "tool_context": tool_context,
        "session_archive": session_archive,
        "memory_service": memory_service,
    })
    if memory_service is not None and not application.owns_resource("memory"):
        application.register_cleanup(
            "memory",
            lambda: _close_memory_owner(memory_service, memory_cleanup_state),
            order=40,
        )

    context_resource_names: dict[int, str] = {}

    def own_context(manager: ContextManager) -> str:
        application.components["context_manager"] = manager
        key = context_resource_names.get(id(manager))
        if key is None:
            key = f"context:{id(manager)}"
            context_resource_names[id(manager)] = key
            application.register_cleanup(
                key, lambda manager=manager: _safe_context_cleanup(manager), order=50
            )
        return key

    def close_context(manager: ContextManager | None) -> None:
        if manager is not None:
            key = own_context(manager)
            application.close_resource(key)

    hook_actions: HookActionRunner | None = None
    hook_engine: HookEngine | None = None
    integration_barrier = IntegrationBarrier()
    subagent_manager: SubAgentManager | None = None
    subagent_scope: SessionScope | None = None
    subagent_task_ids: set[str] = set()
    worktree_hooks_temp: tempfile.TemporaryDirectory[str] | None = None
    worktree_setup_policy = WorktreeSetupPolicy()
    try:
        registry = registry or create_default_registry()
        tool_context = tool_context or ToolContext(workspace_root=Path.cwd())
        team_settings = load_team_config(tool_context.workspace_root, user_home=agent_user_home or Path.home()).config
        coordinator = CoordinatorPolicy.from_config(team_settings, dict(os.environ))
        team_attachment = team_attachment or TeamAttachment(store=None, config=team_settings, coordinator=coordinator)
        if team_attachment.coordinator.enabled != coordinator.enabled:
            raise TeamError("team_coordinator_unavailable")
        permission_manager = permission_manager or _build_permission_manager(
            mode=permission_mode,
            rules=permission_rules,
            confirmer=permission_confirmer
            or CliPermissionConfirmer(input_func=input_func, output=output),
        )
        base_permission_manager = permission_manager
        application.components["active_permission_manager"] = permission_manager
        if session_archive is not None:
            _safe_cleanup_stale(session_archive, session.session_id)
            if session.session_id is None:
                _safe_create_session(session_archive, session)
        context_manager = context_manager or ContextManager(
            session,
            tool_context.workspace_root,
            tool_context.sensitive_values,
        )
        own_context(context_manager)
        mode = AgentMode.DO
        loop: AgentLoop | None = None
        command_registry = create_builtin_registry(include_team=True)
        skill_state = ActiveSkillState()
        skill_discovery = SkillDiscovery()
        skill_catalog = skill_discovery.discover(tool_context.workspace_root)
        agent_catalog = AgentCatalog(())
        if subagent_provider_factory is not None and not coordinator.enabled:
            if session.session_id is None:
                session.session_id = f"runtime-{secrets.token_hex(12)}"
            discovery = AgentDiscovery()
            agent_catalog = discovery.discover(
                tool_context.workspace_root,
                user_home=agent_user_home or Path.home(),
                available_tools=registry.names(),
            )
            for diagnostic in agent_catalog.diagnostics:
                print(f"Agent 定义跳过：{diagnostic.code}", file=error_output)

            runner_holder: dict[str, SubAgentRunner] = {}
            subagent_manager = SubAgentManager(
                integration_barrier.wrap(lambda task: runner_holder["runner"](task)
                if "runner" in runner_holder
                else WorkerResult(error_code="subagent_provider_error"))
            )
            application.components["subagent_manager"] = subagent_manager
            application.register_cleanup(
                "subagents",
                lambda: _safe_subagent_shutdown(
                    subagent_manager, subagent_scope, subagent_task_ids, session
                ),
                order=10,
            )
            if worktree_manager is None:
                try:
                    worktree_hooks_temp = tempfile.TemporaryDirectory(prefix="newcode-manager-hooks-")
                    application.register_cleanup(
                        "worktree_hooks_temp",
                        lambda: worktree_hooks_temp.cleanup() if worktree_hooks_temp is not None else None,
                        order=20,
                    )
                    hooks_path = Path(worktree_hooks_temp.name).resolve(strict=True)
                    workspace_root = tool_context.workspace_root.resolve(strict=True)
                    try:
                        hooks_path.relative_to(workspace_root)
                    except ValueError:
                        pass
                    else:
                        raise ValueError("hooks_dir_inside_workspace")
                    try:
                        workspace_root.relative_to(hooks_path)
                    except ValueError:
                        pass
                    else:
                        raise ValueError("hooks_dir_contains_workspace")
                    worktree_manager = WorktreeManager(
                        empty_hooks_dir=hooks_path,
                        git=WorktreeGitAdapter(empty_hooks_dir=hooks_path, timeout_seconds=1.0),
                        lock_wait_seconds=0.25,
                    )
                except Exception:
                    if worktree_hooks_temp is not None:
                        application.close_resource("worktree_hooks_temp")
                        worktree_hooks_temp = None
                    worktree_manager = None
                    print("Worktree 初始化跳过：worktree_manager_unavailable", file=error_output)
            config_result = load_worktree_config(
                tool_context.workspace_root,
                user_home=agent_user_home or Path.home(),
            )
            worktree_setup_policy = config_result.policy
            for diagnostic in config_result.diagnostics:
                print(f"Worktree 配置跳过：{diagnostic.code}", file=error_output)
            if worktree_manager is not None:
                _safe_worktree_cleanup(
                    worktree_manager,
                    tool_context.workspace_root,
                    worktree_setup_policy,
                )
            subagent_scope = subagent_manager.open_session(session.session_id)
            subagent_runner = SubAgentRunner(
                manager=subagent_manager,
                provider_factory=subagent_provider_factory,
                default_model=getattr(subagent_provider_factory, "default_model", ""),
                registry=registry,
                tool_context=tool_context,
                parent_permission_manager=permission_manager,
                worktree_manager=worktree_manager,
                worktree_setup_policy=worktree_setup_policy,
            )
            runner_holder["runner"] = subagent_runner

        if team_settings.enabled and worktree_manager is None:
            # Coordinator 不创建普通 SubAgentManager，但团队仍复用同一受控 Worktree 能力。
            try:
                worktree_hooks_temp = tempfile.TemporaryDirectory(prefix="newcode-team-hooks-")
                if not application.owns_resource("worktree_hooks_temp"):
                    application.register_cleanup(
                        "worktree_hooks_temp",
                        lambda: worktree_hooks_temp.cleanup() if worktree_hooks_temp is not None else None,
                        order=20,
                    )
                hooks_path = Path(worktree_hooks_temp.name).resolve(strict=True)
                if hooks_path.is_relative_to(tool_context.workspace_root) or tool_context.workspace_root.is_relative_to(hooks_path):
                    raise TeamError("team_path_invalid")
                worktree_manager = WorktreeManager(empty_hooks_dir=hooks_path,
                    git=WorktreeGitAdapter(empty_hooks_dir=hooks_path, timeout_seconds=1), lock_wait_seconds=0.25)
            except Exception:
                worktree_manager = None
        if team_settings.enabled and not agent_catalog.definitions and subagent_provider_factory is not None:
            agent_catalog = AgentDiscovery().discover(tool_context.workspace_root,
                user_home=agent_user_home or Path.home(), available_tools=registry.names())
        if team_settings.enabled and team_attachment.runner_factory is None:
            from newcode.teams.member import MemberPermissions
            from newcode.permissions.types import PermissionDecisionValue
            team_attachment.runner_factory = TeamRunnerFactory(registry=registry, catalog=agent_catalog,
                provider_factory=subagent_provider_factory, worktree_manager=worktree_manager,
                default_model=getattr(subagent_provider_factory, "default_model", ""),
                permissions=MemberPermissions(mode=permission_manager.mode,
                    local_rules=permission_manager.local_project_rules.rules,
                    project_rules=permission_manager.project_rules.rules,
                    user_rules=permission_manager.user_global_rules.rules,
                    rule_load_errors=permission_manager.rule_load_errors,
                    session_denies=tuple(r for r in permission_manager.session_rules.rules
                                         if r.action is PermissionDecisionValue.DENY)))
            from newcode.teams.tools import TEAM_TOOLS
            if subagent_provider_factory is not None:
                team_attachment.runner_factory.catalog = AgentDiscovery().discover(tool_context.workspace_root,
                    user_home=agent_user_home or Path.home(), available_tools=[*registry.names(), *TEAM_TOOLS])

        if team_settings.enabled and team_attachment.store is None:
            try:
                from newcode.teams.paths import TeamPaths
                from newcode.teams.store import TeamStore
                # 启动阶段完成只读绑定；slash handler 绝不执行 Git。
                if worktree_manager is None:
                    raise TeamError("team_backend_unavailable")
                git = worktree_manager._git
                common = git.common_git_dir(tool_context.workspace_root)
                root = git.repository_root(tool_context.workspace_root)
                if root != tool_context.workspace_root:
                    raise TeamError("team_workspace_mismatch")
                team_attachment.store = TeamStore(TeamPaths(root, common_git_dir=common,
                    user_home=agent_user_home or Path.home()), sensitive_values=tool_context.sensitive_values)
            except Exception:
                print("Team 状态不可用：team_store_unavailable", file=error_output)

        if team_settings.enabled:
            team_attachment.integration_worktrees = worktree_manager
            team_attachment.lead_barrier = team_attachment.lead_barrier or integration_barrier.hold
            team_attachment.single_writer_confirm = (team_attachment.single_writer_confirm
                or (lambda bound: _confirm_team_integration(permission_manager, tool_context, bound)))

        def team_command(arguments):
            nonlocal registry, loop
            if not team_settings.enabled or team_attachment.store is None:
                raise TeamError("team_coordinator_unavailable")
            with flows.flow("team", recorder=trace_recorder, session=session):
                result = team_attachment.command(arguments)
            registry = registry_without_team_tools(registry)
            register_team_tools(registry, team_attachment)
            application.components["registry"] = registry
            loop = None
            return json.dumps(result, ensure_ascii=False)
        command_dispatcher = SkillCommandDispatcher(
            CommandDispatcher(command_registry),
            SkillCommandOverlay(command_registry, skill_state),
        )
        controller = ConversationController(command_dispatcher)
        application.components.update({
            "permission_manager": permission_manager,
            "context_manager": context_manager,
            "command_dispatcher": command_dispatcher,
            "conversation_controller": controller,
            "skill_state": skill_state,
            "hook_engine": hook_engine,
            "subagent_manager": subagent_manager,
        })
        command_ui = ui_control or CLIUIControl(output=output, error_output=error_output)
        application.components.setdefault("session_generation", 0)
        try:
            hook_config = None if coordinator.enabled else load_hook_rules(tool_context.workspace_root)
            for diagnostic in hook_config.diagnostics if hook_config is not None else ():
                print(f"Hook 配置跳过：{diagnostic.code}", file=error_output)
            if hook_config is not None and hook_config.rules:
                http_enabled = hook_config.network.enabled and bool(hook_config.network.allow_hosts)
                transport = PinnedHttpsTransport() if http_enabled else None
                integration_barrier.http_transport = transport
                gateway = HookToolGateway(permission_manager, registry, tool_context,
                    tool_visible=lambda name: name in visible_tool_names(mode, registry, skill_state),
                    permission_manager_provider=lambda: application.components.get("active_permission_manager", permission_manager))
                hook_actions = HookActionRunner(
                    network=hook_config.network,
                    resolver=BoundedHostResolver() if http_enabled else None,
                    http_transport=SimpleNamespace(request_pinned=integration_barrier.wrap(transport.request_pinned)) if transport else None,
                    shell_gateway=SimpleNamespace(run_shell=integration_barrier.wrap(gateway.run_shell)),
                    sensitive_values=tool_context.sensitive_values,
                )
                application.register_cleanup(
                    "hook_actions", lambda: _safe_hook_shutdown(hook_actions), order=30
                )
                hook_engine = HookEngine(
                    hook_config.rules,
                    action_sink=hook_actions.submit,
                    on_session_reset=hook_actions.reset_session,
                )
        except Exception:
            application.close_resource("hook_actions")
            hook_actions = None
            hook_engine = None
            print("Hook 配置跳过：hook_config_invalid", file=error_output)
        if not application.owns_resource("hook_actions"):
            application.register_cleanup(
                "hook_actions", lambda: _safe_hook_shutdown(hook_actions), order=30
            )
        application.components.update({
            "hook_engine": hook_engine,
            "hook_actions": hook_actions,
            "permission_manager": permission_manager,
            "context_manager": context_manager,
        })
    except BaseException:
        _safe_team_detach(team_attachment)
        application.close_through(order=50)
        if memory_cleanup_state is not None and application.is_closed("memory"):
            memory_cleanup_state["attempted"] = True
        raise

    local_trace = (trace_recorder is None and permission_manager_provider is None
                   and ui_control is None and agent_event_sink is None)
    if local_trace:
        with suppress(Exception):
            trace_recorder = application.local_trace(
                tool_context.original_workspace_root, expected_root=tool_context.workspace_root
            )
            if application.components.get("trace_error"):
                print("Trace 记录受限：unavailable", file=error_output)
    system_open = False
    session_open = False
    request_sequence = 0
    try:
      print("NewCode 已启动。输入问题开始对话，输入 /exit 退出。", file=output)
      _safe_emit_cli_hook(hook_engine, HookEvent.SYSTEM_START, session, mode, tool_context)
      system_open = True
      _safe_emit_cli_hook(hook_engine, HookEvent.SESSION_START, session, mode, tool_context)
      session_open = True
      while True:
        try:
            user_input = input_func("你> ")
        except EOFError:
            print("\n已结束对话。", file=output)
            return 0
        except KeyboardInterrupt:
            print("\n已中断对话。", file=output)
            return 0

        text = user_input.strip()
        # Webhook 等非交互入口可为当前请求提供独立 Permission 状态；
        # CLI 和普通网页请求仍使用共享会话的原始 manager。
        selected_permission_manager = permission_manager_provider() if permission_manager_provider is not None else None
        permission_manager = selected_permission_manager or base_permission_manager
        if permission_manager_provider is not None:
            trace_recorder = application.components.get("web_recorder") if selected_permission_manager is None else None
        application.components["active_permission_manager"] = permission_manager
        if not text:
            continue
        if text in EXIT_COMMANDS:
            print("已结束对话。", file=output)
            return 0
        submission = controller.submit(
            user_input,
            runtime=lambda: _command_runtime(
                command_registry,
                context_manager,
                session,
                mode,
                session_archive,
                memory_service,
                permission_manager,
                mcp_status_summary,
                provider,
                team_command,
                trace_recorder,
            ),
            ui=command_ui,
        )
        outcome = submission.outcome
        if outcome.kind is CommandOutcomeKind.HANDLED:
            continue
        if submission.parse_kind is CommandParseKind.COMMAND:
            if outcome.kind is CommandOutcomeKind.HANDLED:
                continue
            if outcome.kind is CommandOutcomeKind.MODE_CHANGE:
                mode = AgentMode(outcome.mode or AgentMode.DO.value)
                application.components["mode"] = mode
                if team_settings.enabled:
                    team_attachment.publish(visible_tool_names(mode, registry, skill_state), mode)
                command_ui.set_mode(mode.value)
                continue
            if outcome.kind is CommandOutcomeKind.CLEAR_SESSION:
                old_session = session
                old_context = context_manager
                try:
                    replacement, replacement_context = _clear_session(
                        old_session, old_context, session_archive, tool_context,
                    )
                except Exception:
                    command_ui.error("session_archive_failed", "当前会话无法安全切换；原会话保持不变。")
                    continue
                _safe_team_detach(team_attachment)
                registry = registry_without_team_tools(registry)
                _safe_emit_cli_hook(hook_engine, HookEvent.SESSION_END, old_session, mode, tool_context)
                session_open = False
                _remember_subagent_task_ids(old_session, subagent_task_ids)
                _close_subagent_scope(subagent_manager, subagent_scope, subagent_task_ids)
                close_context(old_context)
                session, context_manager = replacement, replacement_context
                own_context(context_manager)
                application.components.update({"session": session, "registry": registry})
                application.components["session_generation"] = int(application.components.get("session_generation", 0)) + 1
                _reset_web_permission_scope(application, permission_manager)
                subagent_scope = _open_subagent_scope(subagent_manager, session)
                subagent_task_ids = set()
                registry = _registry_without_agent_tool(registry)
                skill_state.reset_for_new_session()
                loop = None
                if hook_engine is not None:
                    hook_engine.reset_session()
                _safe_emit_cli_hook(hook_engine, HookEvent.SESSION_START, session, mode, tool_context)
                session_open = True
                skill_catalog = skill_discovery.discover(tool_context.workspace_root)
                agent_catalog = AgentDiscovery().discover(
                    tool_context.workspace_root,
                    user_home=agent_user_home or Path.home(),
                    available_tools=registry.names(),
                ) if subagent_provider_factory is not None else AgentCatalog(())
                command_ui.info("已开始新会话。")
                continue
            if outcome.kind is CommandOutcomeKind.RESUME_SESSION:
                restored = _resume_session(session_archive, f"/resume {outcome.session_id or ''}")
                if restored is None:
                    command_ui.error("session_restore_failed", "会话不可恢复。")
                    continue
                _safe_team_detach(team_attachment)
                registry = registry_without_team_tools(registry)
                _safe_emit_cli_hook(hook_engine, HookEvent.SESSION_END, session, mode, tool_context)
                session_open = False
                _remember_subagent_task_ids(session, subagent_task_ids)
                _close_subagent_scope(subagent_manager, subagent_scope, subagent_task_ids)
                _safe_checkpoint(session_archive, session)
                close_context(context_manager)
                session = restored.session
                subagent_scope = _open_subagent_scope(subagent_manager, session)
                subagent_task_ids = set()
                registry = _registry_without_agent_tool(registry)
                context_manager = ContextManager(
                    session,
                    tool_context.workspace_root,
                    tool_context.sensitive_values,
                )
                own_context(context_manager)
                application.components.update({"session": session, "registry": registry})
                application.components["session_generation"] = int(application.components.get("session_generation", 0)) + 1
                _reset_web_permission_scope(application, permission_manager)
                skill_state.reset_for_resume()
                loop = None
                if hook_engine is not None:
                    hook_engine.reset_session()
                _safe_emit_cli_hook(hook_engine, HookEvent.SESSION_START, session, mode, tool_context)
                session_open = True
                skill_catalog = skill_discovery.discover(tool_context.workspace_root)
                agent_catalog = AgentDiscovery().discover(
                    tool_context.workspace_root,
                    user_home=agent_user_home or Path.home(),
                    available_tools=registry.names(),
                ) if subagent_provider_factory is not None else AgentCatalog(())
                command_ui.info(f"已恢复会话：{session.session_id}")
                if restored.needs_time_span_reminder:
                    command_ui.info("该会话距离上次更新已超过 24 小时，请先确认当前状态。")
                continue
            if outcome.kind is CommandOutcomeKind.AI_INPUT:
                text = outcome.ai_input or ""
            elif outcome.kind is CommandOutcomeKind.SKILL_REQUEST:
                if coordinator.enabled:
                    command_ui.error("disallowed_tool", "Coordinator 不允许 Skill 执行。")
                    continue
                activation = next(
                    (item for item in skill_state.activations if item.loaded.metadata.frontmatter.name == outcome.skill_name),
                    None,
                )
                if activation is None:
                    command_ui.error("skill_not_found", "Skill 当前不可用。")
                    continue
                runner = SkillRunner(
                    provider=provider,
                    registry=registry,
                    tool_context=tool_context,
                    permission_manager=permission_manager,
                    parent_session=session,
                    parent_context=context_manager,
                    skill_catalog=skill_catalog,
                )
                if activation.loaded.metadata.frontmatter.mode.value == "isolated":
                    with flows.flow("skill", recorder=trace_recorder):
                        result = runner.run_isolated(activation, outcome.skill_parameters, mode=mode)
                    if result.ok:
                        command_ui.info(result.summary)
                        _safe_checkpoint(session_archive, session)
                    else:
                        command_ui.error(result.code or "skill_isolated_failed", "Skill 未完成。")
                    continue
                text = runner.shared_input(activation, outcome.skill_parameters)
            else:
                continue

        print("NewCode> ", end="", file=output, flush=True)
        if loop is None:
            loop = AgentLoop(
                provider=provider,
                session=session,
                registry=registry,
                tool_context=tool_context,
                permission_manager=permission_manager,
                context_manager=context_manager,
                memory_service=memory_service,
                skill_state=skill_state,
                skill_discovery=skill_discovery,
                hook_engine=hook_engine,
                hook_actions=hook_actions,
                subagent_manager=subagent_manager,
                subagent_scope=subagent_scope,
                agent_catalog=agent_catalog,
                team_runtime=team_attachment if team_settings.enabled else None,
                config=AgentLoopConfig(max_iterations=_main_max_iterations(application)),
            )
            application.components["agent_loop"] = loop
        else:
            # AgentLoop 可跨普通网页/CLI turn 复用，但 Permission 状态按请求选择。
            loop.permission_manager = permission_manager

        # 仅宿主按本机许可或测试注入开启，不从聊天或项目配置读取。
        trace = None
        input_kind = "plain"
        if trace_recorder is not None and selected_permission_manager is None:
            trace = safe_begin(trace_recorder, session)
            if submission.parse_kind is CommandParseKind.COMMAND:
                input_kind = "skill" if outcome.kind is CommandOutcomeKind.SKILL_REQUEST else "review"
        try:
            request_sequence += 1
            diagnostic_request_id = f"cli:{session.session_id or 'session'}:{request_sequence}"
            events = controller.run_agent_input(
                loop, text, mode=mode, trace=trace, input_kind=input_kind,
                cancel_flag=cancel_flag_provider() if cancel_flag_provider is not None else None,
            )
            _consume_agent_events(
                events,
                trace=trace,
                output=output,
                error_output=error_output,
                tracked_session=session,
                tracked_subagent_task_ids=subagent_task_ids,
                event_sink=agent_event_sink,
                diagnostic_request_id=diagnostic_request_id,
            )
            # AgentLoop 已同步返回，executor 不再运行；自然完成与停止都及时存档。
            _safe_checkpoint(session_archive, session, trace)
        except KeyboardInterrupt:
            print("\n已中断当前任务。", file=output)
            # 中断从同步执行栈返回后再保存，不与仍在执行的 executor 并发。
            _safe_checkpoint(session_archive, session, trace)
        finally:
            safe_close(trace)
            _remember_subagent_task_ids(session, subagent_task_ids)
        print("", file=output)
    finally:
        _safe_team_detach(team_attachment)
        try:
            skill_state.clear()
        except Exception:
            pass
        if session_open:
            _safe_emit_cli_hook(hook_engine, HookEvent.SESSION_END, session, mode, tool_context)
        _safe_checkpoint(session_archive, session)
        _safe_cleanup_stale(session_archive, session.session_id)
        if system_open:
            _safe_emit_cli_hook(hook_engine, HookEvent.SYSTEM_END, session, mode, tool_context)
        application.close_through(order=50)
        if local_trace and trace_recorder is not None:
            application.close_resource("trace")
            with suppress(Exception):
                health = application.components["trace_health"]()
                if health["code"] != "ok":
                    print("Trace 记录受限：" + health["code"], file=error_output)
        if memory_cleanup_state is not None and application.is_closed("memory"):
            memory_cleanup_state["attempted"] = True


def _reset_web_permission_scope(application: ApplicationService, permission_manager: PermissionManager) -> None:
    """Web 的 session allow 不跨 /clear 或 /resume；CLI 原有语义保持不变。"""

    if application.components.get("web_reset_permission_scope_on_switch") is True:
        permission_manager.reset_session_grants()


def _command_runtime(
    registry,
    context_manager: ContextManager,
    session: ChatSession,
    mode: AgentMode,
    archive: SessionArchive | None,
    memory_service: MemoryService | None,
    permission_manager: PermissionManager,
    mcp_status_summary: str,
    provider: ChatProvider,
    team_command=None,
    recorder=None,
) -> CommandRuntime:
    """仅把既有的受控本地查询与生命周期能力交给内置命令。"""

    def compact() -> str:
        generator = lambda prompt: _generate_summary(provider, prompt)
        with flows.flow("compact_manual", recorder=recorder, session=session) as turn:
            if turn is None or type(context_manager) is not ContextManager:
                return context_manager.manual_compact(generator)
            return context_manager.manual_compact(generator, trace=turn)

    def list_sessions() -> tuple[object, ...]:
        if archive is None:
            return ()
        try:
            return archive.list_recoverable()
        except Exception:
            return ()

    def list_memory(scope: str) -> tuple[object, ...]:
        store = getattr(memory_service, "store", None)
        if store is None:
            return ()
        try:
            notes = store.select_for_prompt()
        except Exception:
            return ()
        return tuple(note for note in notes if scope == "all" or note.scope.value == scope)

    def permission_summary() -> str:
        try:
            session_rule_count = len(permission_manager.session_rules.rules)
            diagnostics = len(permission_manager.rule_load_errors)
        except Exception:
            return "权限状态暂不可用。"
        return (
            f"权限模式：{permission_manager.mode.value}；"
            f"会话规则：{session_rule_count} 条；安全诊断：{diagnostics} 项。"
        )

    def status_summary() -> str:
        try:
            estimated = context_manager.estimator.estimate(session.messages, session.context_version)
            circuit = "已熔断" if context_manager.circuit_open else "正常"
        except Exception:
            estimated = 0
            circuit = "不可用"
        memory = "已启用" if memory_service is not None else "未启用"
        return (
            f"模式：{mode.value}；会话：{session.session_id or '未归档'}；"
            f"上下文近似：{estimated} tokens；压缩熔断：{circuit}；"
            f"自动记忆：{memory}；{mcp_status_summary}"
        )

    return CommandRuntime(
        registry=registry,
        manual_compact=compact,
        list_sessions=list_sessions,
        list_memory=list_memory,
        permission_summary=permission_summary,
        status_summary=status_summary,
        team_command=team_command,
    )


def _safe_team_detach(attachment):
    if attachment is not None:
        try:
            attachment.detach()
        except Exception:
            pass


def _clear_session(
    session: ChatSession,
    context_manager: ContextManager,
    archive: SessionArchive | None,
    tool_context: ToolContext,
) -> tuple[ChatSession, ContextManager]:
    """先完成旧归档 checkpoint 与新归档创建，成功后才可切换当前会话。"""

    if archive is not None:
        archive.checkpoint(session)
    replacement = ChatSession()
    replacement_context = ContextManager(
        replacement,
        tool_context.workspace_root,
        tool_context.sensitive_values,
    )
    if archive is not None:
        archive.create(replacement)
    return replacement, replacement_context


def _generate_summary(provider: ChatProvider, prompt: str) -> str:
    from newcode.session import ChatMessage

    parts: list[str] = []
    for event in provider.stream_chat(
        [
            ChatMessage(role="system", content="你是上下文摘要器。"),
            ChatMessage(role="user", content=prompt),
        ],
        tools=[],
        allow_tool_calls=False,
    ):
        if hasattr(event, "text"):
            parts.append(event.text)
    return "".join(parts)


def _generate_memory(provider: ChatProvider, request: MemoryGenerationRequest) -> str:
    """MemoryService 的唯一生成桥接：不注册工具，也不读取文件。"""

    parts: list[str] = []
    for event in provider.stream_chat(
        [
            ChatMessage(role="system", content="你是受控的本地记忆去重器。"),
            ChatMessage(role="user", content=request.prompt),
        ],
        tools=list(request.tools),
        allow_tool_calls=request.allow_tool_calls,
    ):
        if hasattr(event, "text"):
            parts.append(event.text)
    return "".join(parts)


def _consume_agent_events(events, *, trace: Turn | None = None, **options) -> bool:
    try:
        return _consume_stream(events, **options)
    except BaseException:
        # 输出或消费失败时先结束生成器，确保其 finally 在 checkpoint 和封口之前执行。
        if trace is not None:
            trace.consumer_failed = True
        try:
            close = getattr(events, "close", None)
            if callable(close):
                close()
        except Exception:
            # 已有消费者异常优先，不能用二次清理异常替换它。
            pass
        raise


def _consume_stream(
    events,
    *,
    output: TextIO,
    error_output: TextIO,
    tracked_session: ChatSession | None = None,
    tracked_subagent_task_ids: set[str] | None = None,
    event_sink: Callable[[object], None] | None = None,
    diagnostic_request_id: str | None = None,
) -> bool:
    printed_text = False
    natural = False
    tool_states: dict[str, tuple[str, str]] = {}
    for event in events:
        if event_sink is not None:
            event_sink(event)
        if (
            tracked_session is not None
            and tracked_subagent_task_ids is not None
            and isinstance(event, (AgentToolResult, AgentToolError))
        ):
            _remember_subagent_task_ids(tracked_session, tracked_subagent_task_ids)
        if isinstance(event, AgentTextDelta):
            if event_sink is not None:
                continue
            printed_text = True
            print(event.text, end="", file=output, flush=True)
            continue

        if isinstance(event, AgentToolCallStarted):
            tool_states[event.tool_call.id] = (event.tool_call.name, "未知：等待结果")
            if event_sink is not None:
                continue
            print(
                f"\n[工具][请求 {diagnostic_request_id or '未知'}]"
                f"[迭代 {event.iteration if event.iteration is not None else '?'}]"
                f"[调用 {_safe_diagnostic_id(event.tool_call.id)}] {_safe_diagnostic_name(event.tool_call.name)}",
                file=output,
                flush=True,
            )
            continue

        if isinstance(event, AgentToolResult):
            tool_states[event.tool_call.id] = (event.tool_call.name, "成功")
            continue

        if isinstance(event, AgentToolError):
            if event.tool_call is not None:
                tool_states[event.tool_call.id] = (event.tool_call.name, f"失败({event.code})")
            if event_sink is not None:
                continue
            matched_rule = event.details.get("matched_rule")
            rule_suffix = (
                f"，规则 {matched_rule}"
                if isinstance(matched_rule, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", matched_rule)
                else ""
            )
            print(
                f"\n[工具错误][请求 {diagnostic_request_id or '未知'}]"
                f"[迭代 {event.iteration if event.iteration is not None else '?'}]"
                f"[调用 {_safe_diagnostic_id(event.tool_call.id) if event.tool_call else '未知'}] "
                f"{_safe_diagnostic_code(event.code)}{rule_suffix}",
                file=output,
                flush=True,
            )
            continue

        if isinstance(event, AgentStopped):
            if event_sink is not None:
                continue
            if event.reason is StopReason.PROVIDER_ERROR:
                print(f"模型请求停止 [{_safe_stop_reason(event)}]。", file=error_output)
            else:
                iteration = event.iteration if event.iteration is not None else "?"
                maximum = event.max_iterations if event.max_iterations is not None else "?"
                suffix = "；本轮未完成，不会额外调用模型生成总结。" if event.reason is StopReason.MAX_ITERATIONS else "。"
                print(
                    f"\n已停止 [请求 {diagnostic_request_id or '未知'}] "
                    f"[迭代 {iteration}/{maximum}] [{_safe_stop_reason(event)}]{suffix}",
                    file=output,
                    flush=True,
                )
                _print_tool_execution_summary(tool_states, output)
            continue

        if isinstance(event, AgentFinalAnswer):
            natural = True
            if event_sink is not None:
                continue
            if event.content and not printed_text:
                print(event.content, end="", file=output, flush=True)
            continue

        if isinstance(event, AgentUsage):
            continue
    return natural


def _safe_create_session(archive: SessionArchive, session: ChatSession) -> None:
    try:
        archive.create(session)
    except Exception:
        return


def _safe_checkpoint(archive: SessionArchive | None, session: ChatSession, trace: Turn | None = None) -> None:
    if archive is None or session.session_id is None:
        emit(trace, "checkpoint", state="skipped")
        return
    try:
        archive.checkpoint(session)
    except Exception:
        emit(trace, "checkpoint", state="failed")
        import logging

        logging.getLogger(__name__).warning("session_checkpoint_failed")
        return
    emit(trace, "checkpoint", state="returned")


def _main_max_iterations(application: ApplicationService) -> int:
    """CLI 与 Web 共用 AppConfig；其他独立 Agent runner 保持各自预算。"""

    config = application.components.get("config")
    value = getattr(config, "max_iterations", DEFAULT_MAX_ITERATIONS)
    return AgentLoopConfig(max_iterations=value).max_iterations


def _safe_stop_reason(event: AgentStopped) -> str:
    reason = getattr(event.reason, "value", str(event.reason))
    return reason if re.fullmatch(r"[a-z0-9_]{1,64}", reason) else "unknown_stop_reason"


def _safe_diagnostic_id(value: str) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value) else "unknown_tool_call"


def _safe_diagnostic_name(value: str) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value) else "tool"


def _safe_diagnostic_code(value: str) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[a-z0-9_-]{1,64}", value) else "tool_error"


def _print_tool_execution_summary(states: dict[str, tuple[str, str]], output: TextIO) -> None:
    if not states:
        print("工具执行摘要：本轮没有已知工具调用。", file=output, flush=True)
        return
    rows = list(states.items())[-8:]
    summary = "; ".join(f"{_safe_diagnostic_name(name)}={status}" for _, (name, status) in rows)
    if len(states) > len(rows):
        summary = f"另有 {len(states) - len(rows)} 项更早结果未显示；" + summary
    print(f"工具执行摘要（最多 8 项）：{summary}", file=output, flush=True)


def _safe_cleanup_stale(archive: SessionArchive | None, active_session_id: str | None) -> None:
    if archive is None:
        return
    try:
        archive.cleanup_stale(active_session_id=active_session_id)
    except Exception:
        return


def _open_subagent_scope(
    manager: SubAgentManager | None,
    session: ChatSession,
) -> SessionScope | None:
    if manager is None:
        return None
    if session.session_id is None:
        session.session_id = f"runtime-{secrets.token_hex(12)}"
    try:
        return manager.open_session(session.session_id)
    except Exception:
        return None


def _remember_subagent_task_ids(session: ChatSession, task_ids: set[str]) -> None:
    """从本 session 已存在的 Agent Tool 交换中保存进程内 task ID。"""

    start_calls: set[str] = set()
    for message in session.messages:
        if message.role == "assistant":
            for call in message.tool_calls or ():
                if call.name == "agent" and call.arguments.get("operation") == "start":
                    start_calls.add(call.id)
        elif message.role == "tool" and message.tool_call_id in start_calls:
            try:
                payload = json.loads(message.content or "")
            except (TypeError, ValueError):
                continue
            data = payload.get("data") if isinstance(payload, dict) else None
            task_id = data.get("task_id") if isinstance(data, dict) else None
            if isinstance(task_id, str) and task_id:
                task_ids.add(task_id)
                start_calls.discard(message.tool_call_id or "")


def _registry_without_agent_tool(registry: ToolRegistry) -> ToolRegistry:
    """会话切换时复用受控工具，仅让新 AgentLoop 绑定新 scope 的 agent Tool。"""

    if registry.get("agent") is None:
        return registry
    replacement = ToolRegistry()
    for name in registry.names():
        if name == "agent":
            continue
        tool = registry.get(name)
        if tool is not None:
            replacement.register(
                tool,
                read_only=registry.is_read_only(name),
                do_visible=name in registry.do_visible_names(),
            )
    return replacement


def _close_subagent_scope(
    manager: SubAgentManager | None,
    scope: SessionScope | None,
    task_ids: set[str] | None = None,
    *,
    wait_budget_seconds: float = 0.1,
) -> None:
    if manager is None or scope is None:
        return
    deadline = time.monotonic() + max(0.0, min(wait_budget_seconds, 0.2))
    for task_id in tuple(task_ids or ()):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            # 有界等待已完成结果；结果只在本地领取，随后旧 scope 仍会整体撤销。
            manager.wait(scope, task_id, timeout_seconds=remaining)
        except Exception:
            continue
    try:
        # Manager 会在锁内撤销策略、清 pending，并设置所有旧 task 的取消标记。
        manager.close_session(scope)
    except Exception:
        return


def _safe_subagent_shutdown(
    manager: SubAgentManager | None,
    scope: SessionScope | None,
    task_ids: set[str] | None = None,
    session: ChatSession | None = None,
) -> None:
    if manager is None:
        return
    started = time.monotonic()
    if session is not None and task_ids is not None:
        _remember_subagent_task_ids(session, task_ids)
    _close_subagent_scope(manager, scope, task_ids, wait_budget_seconds=0.2)
    try:
        remaining = max(0.0, 1.0 - (time.monotonic() - started))
        manager.shutdown(wait_timeout=remaining)
    except Exception:
        return


def _safe_worktree_cleanup(
    manager: WorktreeManager | None,
    repository_root: Path | None,
    policy: WorktreeSetupPolicy,
) -> None:
    if manager is None or repository_root is None:
        return
    try:
        manager.cleanup_stale(
            repository_root,
            cleanup_after_days=policy.cleanup_after_days,
            max_candidates=1,
        )
    except Exception:
        # Worktree cleanup is best effort and must not block Hook/Memory/Context/MCP cleanup.
        return


def _safe_memory_shutdown(memory_service: MemoryService | None) -> None:
    if memory_service is None:
        return
    try:
        memory_service.shutdown()
    except Exception:
        return


def _close_memory_owner(
    memory_service: MemoryService | None,
    cleanup_state: dict[str, bool] | None,
) -> None:
    _safe_memory_shutdown(memory_service)
    if cleanup_state is not None:
        cleanup_state["attempted"] = True


def _safe_emit_cli_hook(
    engine: HookEngine | None,
    event: HookEvent,
    session: ChatSession,
    mode: AgentMode,
    tool_context: ToolContext,
) -> None:
    if engine is None:
        return
    try:
        engine.emit(
            event,
            HookContext(
                event,
                {
                    "session.id": session.session_id or f"in-memory-{id(session)}",
                    "mode": mode.value,
                },
                sensitive_values=tool_context.sensitive_values,
            ),
        )
    except Exception:
        return


def _safe_hook_shutdown(actions: HookActionRunner | None) -> None:
    if actions is None:
        return
    try:
        actions.shutdown(timeout_seconds=1.0)
    except Exception:
        return


def _safe_context_cleanup(context_manager: ContextManager) -> None:
    try:
        context_manager.cleanup()
    except Exception:
        return


def _print_sessions(archive: SessionArchive | None, output: TextIO) -> None:
    if archive is None:
        print("没有可恢复的会话。", file=output)
        return
    try:
        summaries = archive.list_recoverable()
    except Exception:
        summaries = ()
    if not summaries:
        print("没有可恢复的会话。", file=output)
        return
    for summary in summaries:
        print(
            f"{summary.session_id} | {summary.title} | {summary.updated_at.isoformat()} | {summary.message_count} 条消息",
            file=output,
        )


def _resume_session(archive: SessionArchive | None, text: str):
    if archive is None:
        return None
    parts = text.split()
    if len(parts) != 2 or parts[0] != RESUME_COMMAND:
        return None
    try:
        restored = archive.restore(parts[1])
    except Exception:
        return None
    return restored if restored.session is not None else None


def _build_permission_manager(
    *,
    mode: PermissionMode,
    rules: PermissionRulesLoadResult | None,
    confirmer: PermissionConfirmer,
) -> PermissionManager:
    if rules is None:
        return PermissionManager(mode=mode, confirmer=confirmer)
    return PermissionManager(
        mode=mode,
        local_project_rules=rules.local_project_rules,
        project_rules=rules.project_rules,
        user_global_rules=rules.user_global_rules,
        rule_load_errors=rules.errors,
        confirmer=confirmer,
    )
