from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
import json
import logging
import re
from pathlib import Path
import platform
from typing import Any

from newcode.agent.collector import AgentTurnResult, StreamingTurnCollector
from newcode.agent.config import AgentLoopConfig, StopReason
from newcode.agent.events import (
    AgentEvent,
    AgentFinalAnswer,
    AgentIterationStarted,
    AgentStopped,
    AgentToolCallStarted,
    AgentToolError,
    AgentToolResult,
)
from newcode.agent.mode import AgentMode, allowed_tool_names, is_tool_allowed
from newcode.agent.scheduler import ToolExecutionRecord, ToolScheduler
from newcode.context.manager import ContextManager
from newcode.memory.service import MemoryService
from newcode.hooks.actions import HookActionRunner
from newcode.hooks.engine import HookEngine
from newcode.hooks.types import HookContext, HookEvent
from newcode.permissions.manager import PermissionManager
from newcode.permissions.normalizer import build_permission_request
from newcode.permissions.types import (
    PermissionDecision,
    PermissionDecisionValue,
    PermissionRule,
)
from newcode.prompt import PromptBuildContext, PromptBuilder, PromptEnvironment
from newcode.prompt.modules import DynamicPromptBackground
from newcode.providers.base import ChatProvider, ProviderError
from newcode.session import ChatMessage, ChatSession
from newcode.tools.executor import execute_tool_call, make_failure_result
from newcode.tools.registry import ToolRegistry, create_default_registry
from newcode.tools.types import ToolCall, ToolContext, ToolResult
from newcode.tools.web_search import (
    SEARCH_TOOL, DeepSeekSearchTool, contextual_search_question, make_search_call,
    prior_public_search, public_search_input, search_question, search_reply,
)
from newcode.tools.weather import ASK_LOCATION, WEATHER_TOOL, make_weather_call, weather_reply, weather_request
from newcode.skills.discovery import SkillDiscovery
from newcode.skills.policy import visible_tool_names
from newcode.skills.state import ActiveSkillState
from newcode.skills.tool import LoadSkillTool
from newcode.skills.types import SkillCatalog


_CATALOG_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(api[_-]?key|token|secret|password|credential|authorization|cookie)\b(\s*[:=]\s*)[^\s,;]+"
)
_CATALOG_ABSOLUTE_PATH = re.compile(r"(?:(?:[A-Za-z]:[\\/]|/)[^\s,;\"']+|\\\\[^\\\s]+\\[^\s,;\"']+)")

class AgentLoop:
    def __init__(
        self,
        *,
        provider: ChatProvider,
        session: ChatSession,
        registry: ToolRegistry | None = None,
        tool_context: ToolContext | None = None,
        config: AgentLoopConfig | None = None,
        prompt_builder: PromptBuilder | None = None,
        permission_manager: PermissionManager | None = None,
        context_manager: ContextManager | None = None,
        memory_service: MemoryService | None = None,
        skill_state: ActiveSkillState | None = None,
        skill_catalog: SkillCatalog | None = None,
        skill_discovery: SkillDiscovery | None = None,
        hook_engine: HookEngine | None = None,
        hook_actions: HookActionRunner | None = None,
        subagent_manager: Any | None = None,
        subagent_scope: Any | None = None,
        agent_catalog: Any | None = None,
        agent_tool: Any | None = None,
        team_runtime: Any | None = None,
    ) -> None:
        self.provider = provider
        self.session = session
        self.registry = registry or create_default_registry()
        self.tool_context = tool_context or ToolContext(workspace_root=Path.cwd())
        self.config = config or AgentLoopConfig()
        self.prompt_builder = prompt_builder or PromptBuilder()
        self.scheduler = ToolScheduler(self.registry)
        self.permission_manager = permission_manager or PermissionManager()
        self.context_manager = context_manager
        self.memory_service = memory_service
        self.hook_engine = hook_engine
        self.hook_actions = hook_actions
        self.subagent_manager = subagent_manager
        self.subagent_scope = subagent_scope
        self.agent_catalog = agent_catalog
        self.team_runtime = team_runtime
        self._team_admissions = {}
        if (team_runtime is not None and getattr(getattr(team_runtime, "coordinator", None), "enabled", False)
                and (hook_engine is not None or hook_actions is not None or subagent_manager is not None)):
            from newcode.teams.types import TeamError
            raise TeamError("team_coordinator_unavailable")
        self._turn_index = 0
        self._active_mode = AgentMode.DO
        self.skill_state = skill_state or ActiveSkillState()
        self._skill_discovery = skill_discovery or SkillDiscovery()
        self._fixed_skill_catalog = skill_catalog is not None
        self._skill_catalog = skill_catalog or self._skill_discovery.discover(self.tool_context.workspace_root)
        if self.registry.get("load_skill") is None:
            self.registry.register(
                LoadSkillTool(
                    catalog=lambda: self._skill_catalog,
                    state=self.skill_state,
                    registry=self.registry,
                ),
                read_only=False,
                do_visible=True,
            )
        if agent_tool is None and self.subagent_manager is not None and self.subagent_scope is not None:
            from newcode.subagents.tool import AgentTool
            from newcode.subagents.types import AgentCatalog

            agent_tool = AgentTool(
                manager=self.subagent_manager,
                scope=self.subagent_scope,
                catalog=self.agent_catalog or AgentCatalog(()),
                snapshot_provider=lambda: tuple(self.session.messages),
                mode_provider=lambda: self._active_mode,
            )
        if agent_tool is not None and self.registry.get("agent") is None:
            self.registry.register(agent_tool, read_only=False, do_visible=True)

    def run(
        self,
        user_input: str,
        *,
        mode: AgentMode = AgentMode.DO,
        cancel_flag: Any | None = None,
    ) -> Iterator[AgentEvent]:
        """在原有事件流外发射内部 Hook，不改变 AgentEvent 顺序。"""

        self._turn_index += 1
        self._active_mode = mode
        if not _is_cancelled(cancel_flag):
            self._emit_hook(HookEvent.TURN_START, mode)
        ended = False
        last_iteration: int | None = None
        try:
            for event in self._run_core(user_input, mode=mode, cancel_flag=cancel_flag):
                if isinstance(event, AgentIterationStarted):
                    last_iteration = event.iteration
                if isinstance(event, AgentFinalAnswer):
                    self._emit_hook(HookEvent.TURN_END, mode, {"stop.reason": "final_answer"})
                    ended = True
                elif isinstance(event, AgentStopped):
                    if event.max_iterations is None:
                        event = replace(event, max_iterations=self.config.max_iterations)
                    if event.reason is StopReason.USER_CANCELLED:
                        self._emit_hook(HookEvent.TURN_CANCELLED, mode, {"stop.reason": "user_cancelled"})
                    elif event.reason is StopReason.PROVIDER_ERROR:
                        self._emit_hook(HookEvent.TURN_EXCEPTION, mode, {"exception.kind": "provider_error"})
                    self._emit_hook(HookEvent.TURN_END, mode, {"stop.reason": event.reason.value})
                    ended = True
                yield event
        except GeneratorExit:
            if not ended:
                self._emit_hook(HookEvent.TURN_CANCELLED, mode, {"stop.reason": "generator_closed"})
                self._emit_hook(HookEvent.TURN_END, mode, {"stop.reason": "user_cancelled"})
            raise
        except Exception:
            if not ended:
                self._emit_hook(HookEvent.TURN_EXCEPTION, mode, {"exception.kind": "agent_exception"})
                stopped = AgentStopped(
                    StopReason.INTERNAL_ERROR,
                    "本轮因内部执行错误停止；请检查安全诊断后重试。",
                    iteration=last_iteration,
                    max_iterations=self.config.max_iterations,
                )
                self._emit_hook(HookEvent.TURN_END, mode, {"stop.reason": StopReason.INTERNAL_ERROR.value})
                yield stopped

    def _run_core(
        self,
        user_input: str,
        *,
        mode: AgentMode,
        cancel_flag: Any | None,
    ) -> Iterator[AgentEvent]:
        if _is_cancelled(cancel_flag):
            yield AgentStopped(
                StopReason.USER_CANCELLED,
                "用户已取消，本轮不会发起模型请求。",
                iteration=0,
            )
            return

        previous_count = len(self.session.messages)
        previous = self.session.messages[-2:]
        weather = None
        if self.registry.get(WEATHER_TOOL) is not None:
            followup = len(previous) == 2 and [message.role for message in previous] == ["user", "assistant"]
            weather = weather_request(
                user_input,
                previous[0].content if followup else None,
                previous[1].content if followup else None,
            )
        search_available = isinstance(self.registry.get(SEARCH_TOOL), DeepSeekSearchTool)
        search_input = public_search_input(user_input) if search_available else None
        search_history = prior_public_search(self.session.messages) if search_input is not None else None
        search = search_question(search_input, search_history) if search_input is not None else None
        application_tool = weather is not None or search is not None
        self.session.add_user_message(user_input)
        if len(self.session.messages) > previous_count:
            self._emit_hook(HookEvent.USER_MESSAGE_RECEIVED, mode, {
                "message.id": f"{self._hook_session_id()}:{self._turn_index}:{len(self.session.messages)}",
                "message.summary": user_input,
            })
        consecutive_unknown_tools = 0
        tool_error_count = 0

        for iteration in range(1, self.config.max_iterations + 1):
            if _is_cancelled(cancel_flag):
                yield AgentStopped(
                    StopReason.USER_CANCELLED,
                    "用户已取消，本轮不会继续发起模型请求或工具执行。",
                    iteration=iteration,
                )
                return

            yield AgentIterationStarted(
                iteration=iteration,
                max_iterations=self.config.max_iterations,
            )
            self._refresh_skills()
            if self.team_runtime is not None:
                self.team_runtime.publish(visible_tool_names(mode, self.registry, self.skill_state), mode)
                publish_permissions = getattr(self.team_runtime, "publish_permissions", None)
                if publish_permissions is not None:
                    publish_permissions(self.permission_manager)
                checkpoint = getattr(self.team_runtime, "checkpoint_observations", None)
                if checkpoint is not None:
                    try:
                        checkpoint(self.session)
                    except Exception:
                        # 归档失败保留旧数据且不授予 ack，不阻断普通对话。
                        pass
            # 只在 AgentLoop 所在线程投递；必须早于 Context 估算和最终 prompt 构造。
            self._publish_subagent_policy(mode)
            self._deliver_subagent_notifications()

            if weather is not None:
                location, day = weather
                if not location:
                    self.session.add_assistant_message(ASK_LOCATION)
                    yield AgentFinalAnswer(ASK_LOCATION)
                    return
                turn_result = AgentTurnResult(tool_calls=[make_weather_call(location, day)])
                finish_reason = None
            elif search is not None:
                turn_result = AgentTurnResult(tool_calls=[make_search_call(contextual_search_question(search, search_history))])
                finish_reason = None
            else:
                collector = StreamingTurnCollector()
                try:
                    if self.context_manager is not None:
                        self.context_manager.prepare(self._generate_summary)
                    self._emit_hook(HookEvent.BEFORE_MODEL_REQUEST, mode)
                    injections = self.hook_actions.consume_prompt_injections() if self.hook_actions is not None else ()
                    if _is_cancelled(cancel_flag):
                        yield AgentStopped(StopReason.USER_CANCELLED, "用户已取消模型请求。", iteration=iteration)
                        return
                    provider_events = self.provider.stream_chat(
                        self._provider_messages(mode, iteration, injections),
                        tools=self.registry.to_openai_tools(self._visible_tool_names(mode) - (
                                {WEATHER_TOOL} if search_input is not None and iteration == 1
                                else {WEATHER_TOOL, SEARCH_TOOL}
                            )),
                        allow_tool_calls=True,
                    )
                except ProviderError as exc:
                    yield AgentStopped(
                        StopReason.PROVIDER_ERROR,
                        str(exc),
                        iteration=iteration,
                    )
                    return

                def active_provider_events():
                    events = iter(provider_events)
                    while not _is_cancelled(cancel_flag):
                        event = next(events, None)
                        if event is None or _is_cancelled(cancel_flag):
                            return
                        yield event

                collected = collector.consume(active_provider_events())
                try:
                    while not _is_cancelled(cancel_flag):
                        event = next(collected, None)
                        if event is None or _is_cancelled(cancel_flag):
                            break
                        yield event
                finally:
                    collected.close()
                    close = getattr(provider_events, "close", None)
                    if callable(close):
                        close()

                if _is_cancelled(cancel_flag):
                    yield AgentStopped(StopReason.USER_CANCELLED, "用户已取消模型回复。", iteration=iteration)
                    return
                turn_result = collector.result

                if turn_result.provider_error is not None:
                    yield AgentStopped(
                        StopReason.PROVIDER_ERROR,
                        str(turn_result.provider_error),
                        iteration=iteration,
                    )
                    return

                finish_reason = turn_result.finish_reason
                if finish_reason == "length":
                    yield AgentStopped(
                        StopReason.PROVIDER_OUTPUT_TRUNCATED,
                        "模型输出达到长度限制，当前内容不视为完整回复。",
                        iteration=iteration,
                        finish_reason=finish_reason,
                    )
                    return
                if finish_reason == "content_filter":
                    yield AgentStopped(
                        StopReason.PROVIDER_CONTENT_FILTERED,
                        "模型服务因内容策略结束了本次响应。",
                        iteration=iteration,
                        finish_reason=finish_reason,
                    )
                    return
                if finish_reason not in {None, "stop", "tool_calls"}:
                    yield AgentStopped(
                        StopReason.PROVIDER_FINISH_REASON_UNSUPPORTED,
                        "模型服务返回了当前客户端不能安全处理的结束原因。",
                        iteration=iteration,
                        finish_reason=finish_reason[:64],
                    )
                    return
                self._emit_hook(HookEvent.AFTER_MODEL_RESPONSE, mode)
                if _is_cancelled(cancel_flag):
                    yield AgentStopped(StopReason.USER_CANCELLED, "用户已取消模型回复。", iteration=iteration)
                    return

                if self.context_manager is not None:
                    self.context_manager.record_usage(turn_result.usage)

            if not turn_result.tool_calls:
                if finish_reason == "tool_calls":
                    yield AgentStopped(
                        StopReason.PROVIDER_FINISH_REASON_UNSUPPORTED,
                        "模型服务报告工具调用结束，但没有提供可验证的工具调用。",
                        iteration=iteration,
                        finish_reason=finish_reason,
                    )
                    return
                if not turn_result.assistant_content.strip():
                    yield AgentStopped(
                        StopReason.EMPTY_RESPONSE,
                        "模型服务结束了请求，但没有返回可显示的回复。",
                        iteration=iteration,
                        finish_reason=finish_reason,
                    )
                    return
                if turn_result.assistant_content.strip():
                    self.session.add_assistant_message(turn_result.assistant_content)
                yield AgentFinalAnswer(
                    turn_result.assistant_content,
                    finish_reason=finish_reason,
                )
                if self.memory_service is not None:
                    try:
                        if not self.memory_service.submit(self.session.messages):
                            logging.getLogger(__name__).warning("memory_submit_rejected")
                    except Exception:
                        logging.getLogger(__name__).warning("memory_submit_failed")
                return

            model_search = not application_tool and any(
                call.name == SEARCH_TOOL for call in turn_result.tool_calls
            )
            if model_search and search_input is not None and iteration == 1:
                if len(turn_result.tool_calls) != 1:
                    reply = "联网查询需要单独执行。请把公开查询和其他操作分开提出。"
                    self.session.add_assistant_message(reply)
                    yield AgentFinalAnswer(reply)
                    return
                # 不采用模型提供的参数，避免把本地内容带入外部请求。
                prepared = make_search_call(contextual_search_question(search_input, search_history))
                turn_result.tool_calls = [replace(prepared, id=turn_result.tool_calls[0].id)]
                application_tool = True

            for tool_call in turn_result.tool_calls:
                yield AgentToolCallStarted(tool_call, iteration=iteration)

            disallowed_tool_call = self._find_disallowed_tool_call(
                turn_result.tool_calls,
                mode,
            )
            if not application_tool:
                disallowed_tool_call = disallowed_tool_call or next(
                    (call for call in turn_result.tool_calls if call.name in {WEATHER_TOOL, SEARCH_TOOL} and self.registry.get(call.name) is not None),
                    None,
                )
            if disallowed_tool_call is not None:
                result = self._make_disallowed_tool_result(
                    disallowed_tool_call,
                    mode,
                )
                self.session.add_assistant_tool_call(disallowed_tool_call)
                self.session.add_tool_result(disallowed_tool_call.id, result)
                yield AgentToolError(
                    tool_call=disallowed_tool_call,
                    message=result.error.message if result.error else "工具不可用",
                    code=result.error.code if result.error else "disallowed_tool",
                    iteration=iteration,
                    details=result.error.details if result.error else {},
                )
                if application_tool:
                    reply = ("当前模式或工具策略不允许查询天气。" if weather is not None
                             else "当前模式或工具策略不允许联网搜索。")
                    self.session.add_assistant_message(reply)
                    yield AgentFinalAnswer(reply)
                    return
                yield AgentStopped(
                    StopReason.DISALLOWED_TOOL_CALL,
                    "当前模式不允许执行该工具。",
                    iteration=iteration,
                )
                return

            if _is_cancelled(cancel_flag):
                yield AgentStopped(
                    StopReason.USER_CANCELLED,
                    "用户已取消，本轮不会继续执行工具。",
                    iteration=iteration,
                )
                return

            permission_records, allowed_tool_calls, allowed_indexes = self._precheck_permissions(
                turn_result.tool_calls, cancel_flag=cancel_flag,
            )

            if _is_cancelled(cancel_flag):
                yield AgentStopped(StopReason.USER_CANCELLED, "用户已取消，本轮不会继续执行工具。", iteration=iteration)
                return

            hook_records, allowed_tool_calls, allowed_indexes = self._precheck_hooks(
                allowed_tool_calls, allowed_indexes, mode,
            )

            def execute_if_active(call: ToolCall) -> ToolResult:
                if _is_cancelled(cancel_flag):
                    return ToolResult.failure(call.name, "tool_cancelled", "取消后未执行此工具。")
                return self._execute_tool_call(call)

            scheduled_records = self.scheduler.execute(
                allowed_tool_calls,
                execute_if_active,
                self._make_unknown_tool_result,
            )
            execution_records = [
                ToolExecutionRecord(
                    index=allowed_indexes[record.index],
                    tool_call=record.tool_call,
                    result=record.result,
                )
                for record in scheduled_records
            ]
            execution_records = sorted(
                [*permission_records, *hook_records, *execution_records],
                key=lambda record: record.index,
            )
            executed_indexes = {
                allowed_indexes[record.index]
                for record in scheduled_records
                if self.registry.get(record.tool_call.name) is not None
                and not (record.result.error and record.result.error.code == "tool_cancelled")
            }

            # 工具交换完整写入后才发送 UI 事件。取消不会丢掉已执行工具的真实结果。
            self.session.add_assistant_tool_calls(turn_result.tool_calls)
            for record in execution_records:
                self.session.add_tool_result(record.tool_call.id, record.result)

            for record in execution_records:
                tool_call = record.tool_call
                result = record.result
                if record.index in executed_indexes:
                    self._emit_hook(HookEvent.AFTER_TOOL, mode, {
                        **self._hook_tool_fields(tool_call),
                        "tool.result.ok": result.ok,
                        "tool.error_code": self._safe_tool_error_code(result),
                    })

                if result.ok:
                    consecutive_unknown_tools = 0
                    yield AgentToolResult(tool_call, result, iteration=iteration)
                    continue

                yield AgentToolError(
                    tool_call=tool_call,
                    message=result.error.message if result.error else "工具执行失败",
                    code=result.error.code if result.error else "tool_error",
                    iteration=iteration,
                    details=result.error.details if result.error else {},
                )

                if _is_cancelled(cancel_flag):
                    continue

                if application_tool:
                    continue

                if result.error and result.error.code == "unknown_tool":
                    consecutive_unknown_tools += 1
                    if (
                        consecutive_unknown_tools
                        >= self.config.unknown_tool_threshold
                    ):
                        yield AgentStopped(
                            StopReason.UNKNOWN_TOOL_LIMIT,
                            "连续请求未知工具达到上限。",
                            iteration=iteration,
                        )
                        return
                    continue

                consecutive_unknown_tools = 0
                tool_error_count += 1
                if tool_error_count >= self.config.tool_error_threshold:
                    yield AgentStopped(
                        StopReason.TOOL_ERROR_LIMIT,
                        "工具执行错误次数达到上限。",
                        iteration=iteration,
                    )
                    return

            if _is_cancelled(cancel_flag):
                yield AgentStopped(StopReason.USER_CANCELLED, "用户已取消，本轮不会继续执行工具。", iteration=iteration)
                return
            if application_tool:
                result = execution_records[0].result
                reply = weather_reply(weather[0], result) if weather is not None else search_reply(result)
                self.session.add_assistant_message(reply)
                yield AgentFinalAnswer(reply)
                return

        yield AgentStopped(
            StopReason.MAX_ITERATIONS,
            "已达到最大迭代次数。",
            iteration=self.config.max_iterations,
        )

    def _execute_tool_call(self, tool_call: ToolCall) -> ToolResult:
        if self.team_runtime is not None:
            from newcode.teams.types import TeamError
            try:
                if tool_call.name not in self._visible_tool_names(self._active_mode):
                    return ToolResult.failure(tool_call.name, "disallowed_tool", "当前工具策略已收窄。")
                previous = self._team_admissions.get(tool_call.id)
                if previous != self._permission_stamp():
                    return ToolResult.failure(tool_call.name, "permission_denied", "工具权限已改变。")
                with self.team_runtime.admission(tool_call.name, tool_call.arguments):
                    result = execute_tool_call(tool_call, self.registry, self.tool_context)
                    if tool_call.name == "load_skill" and result.ok:
                        self.team_runtime.publish(visible_tool_names(self._active_mode, self.registry, self.skill_state), self._active_mode)
                    return result
            except TeamError as exc:
                return ToolResult.failure(tool_call.name, exc.code, "团队策略未允许该操作。")
        return execute_tool_call(tool_call, self.registry, self.tool_context)

    def _permission_stamp(self):
        manager = self.permission_manager
        return repr((manager.mode, manager.session_rules, manager.local_project_rules,
                     manager.project_rules, manager.user_global_rules, manager.rule_load_errors))

    def _refresh_skills(self) -> None:
        if not self._fixed_skill_catalog:
            self._skill_catalog = self._skill_discovery.discover(self.tool_context.workspace_root)
        self.skill_state.refresh(self._skill_catalog)

    def _visible_tool_names(self, mode: AgentMode) -> frozenset[str]:
        names = set(visible_tool_names(mode, self.registry, self.skill_state))
        if mode is AgentMode.PLAN and self.registry.get("agent") is not None:
            if all("agent" in activation.loaded.metadata.frontmatter.tools for activation in self.skill_state.activations):
                names.add("agent")
        if self.team_runtime is not None:
            names = self.team_runtime.filter_tools(names)
        return frozenset(names)

    def _provider_messages(
        self,
        mode: AgentMode,
        iteration: int,
        hook_injections: tuple[str, ...] = (),
    ) -> list[ChatMessage]:
        context = PromptBuildContext(
            mode=mode,
            iteration=iteration,
            max_iterations=self.config.max_iterations,
            environment=PromptEnvironment(
                workspace_root=str(self.tool_context.workspace_root),
                platform=platform.system() or platform.platform(),
            ),
            permission_mode=self.permission_manager.mode.value,
        )
        active_skills = self.skill_state.prompt_background()
        agent_catalog = self._agent_catalog_prompt()
        if not active_skills and not hook_injections and not agent_catalog:
            return self.prompt_builder.build_messages(self.session.messages, context)
        return self.prompt_builder.build_messages(
            self.session.messages,
            context,
            dynamic_background=DynamicPromptBackground(
                active_skills=active_skills,
                agent_catalog=agent_catalog,
                hook_injections="\n\n".join(hook_injections),
            ),
        )

    def _agent_catalog_prompt(self) -> str:
        if self.agent_catalog is None:
            return ""
        entries = self.agent_catalog.startup_directory()
        if not entries:
            return ""
        from newcode.context.redaction import redact_text

        def safe_description(description: str) -> str:
            safe = redact_text(description, self.tool_context.sensitive_values)
            safe = _CATALOG_SECRET_ASSIGNMENT.sub(r"\1\2[REDACTED]", safe)
            return _CATALOG_ABSOLUTE_PATH.sub("[PATH]", safe)

        return json.dumps(
            [
                {
                    "name": item.name,
                    "description": safe_description(item.description),
                }
                for item in entries
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def _publish_subagent_policy(self, mode: AgentMode) -> None:
        if self.subagent_manager is None or self.subagent_scope is None:
            return
        from newcode.permissions.types import PermissionDecisionValue
        from newcode.subagents.manager import SubAgentManagerError
        from newcode.subagents.types import ParentPolicySnapshot

        visible = self._visible_tool_names(mode) - {"agent", "load_skill"}
        denied: list[PermissionRule] = []
        for rule_set in (
            self.permission_manager.session_rules,
            self.permission_manager.local_project_rules,
            self.permission_manager.project_rules,
            self.permission_manager.user_global_rules,
        ):
            denied.extend(rule for rule in rule_set.rules if rule.action is PermissionDecisionValue.DENY)
        snapshot = ParentPolicySnapshot(
            self.subagent_scope,
            frozenset(visible),
            self.permission_manager.mode,
            permission_deny_rules=tuple(denied),
        )
        try:
            self.subagent_manager.publish_policy_snapshot(self.subagent_scope, snapshot)
        except SubAgentManagerError:
            # 扩权更新不得扩大已有 child 上限，也不能中断父对话。
            return

    def _deliver_subagent_notifications(self) -> None:
        if self.subagent_manager is None or self.subagent_scope is None:
            return
        from newcode.context.redaction import redact_text
        from newcode.subagents.manager import SubAgentManagerError
        from newcode.subagents.types import MAX_TASK_SUMMARY_CHARS

        if self.session.session_id != self.subagent_scope.session_id:
            return
        try:
            results = self.subagent_manager.drain_notifications(self.subagent_scope)
        except SubAgentManagerError:
            return
        for result in results:
            prefix = (
                "【子 Agent 后台任务通知】\n"
                f"task_id：{result.task_id}\n"
                f"state：{result.state.value}\n"
                f"error_code：{result.error_code or 'none'}\n"
                "摘要："
            )
            safe_summary = redact_text(result.summary, self.tool_context.sensitive_values)
            remaining = max(0, MAX_TASK_SUMMARY_CHARS - len(prefix))
            self.session.add_assistant_message(prefix + safe_summary[:remaining])

    def _hook_session_id(self) -> str:
        return self.session.session_id or f"in-memory-{id(self.session)}"

    def _emit_hook(
        self, event: HookEvent, mode: AgentMode,
        extra: dict[str, Any] | None = None, *, hook_origin: bool = False,
    ) -> bool:
        if self.hook_engine is None:
            return False
        fields: dict[str, Any] = {
            "session.id": self._hook_session_id(),
            "turn.index": self._turn_index,
            "mode": mode.value,
        }
        fields.update(extra or {})
        try:
            context = HookContext(
                event, fields,
                sensitive_values=self.tool_context.sensitive_values,
            )
            return self.hook_engine.emit(event, context, hook_origin=hook_origin).denied
        except Exception:
            # Hook 内部失败不会改变主 Agent 流程，也不是合法 deny。
            return False

    def _hook_tool_fields(self, tool_call: ToolCall) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "tool.name": tool_call.name,
            "tool.call_id": tool_call.id,
            "tool.read_only": self.registry.is_read_only(tool_call.name),
        }
        try:
            tool = self.registry.get(tool_call.name)
            request = build_permission_request(tool_call, self.tool_context, self.permission_manager.mode, tool)
            fields["tool.normalized_args"] = request.normalized_args
        except Exception:
            pass
        return fields

    def _precheck_hooks(
        self, allowed_calls: list[ToolCall], allowed_indexes: list[int], mode: AgentMode,
    ) -> tuple[list[ToolExecutionRecord], list[ToolCall], list[int]]:
        if self.hook_engine is None:
            return [], allowed_calls, allowed_indexes
        denied: list[ToolExecutionRecord] = []
        remaining_calls: list[ToolCall] = []
        remaining_indexes: list[int] = []
        for tool_call, index in zip(allowed_calls, allowed_indexes, strict=True):
            if self.registry.get(tool_call.name) is None:
                remaining_calls.append(tool_call)
                remaining_indexes.append(index)
                continue
            if self._emit_hook(HookEvent.BEFORE_TOOL, mode, self._hook_tool_fields(tool_call)):
                denied.append(ToolExecutionRecord(
                    index=index, tool_call=tool_call,
                    result=make_failure_result(
                        tool_call.name, "hook_tool_denied", "Hook 拒绝该工具调用。",
                        context=self.tool_context,
                    ),
                ))
                continue
            remaining_calls.append(tool_call)
            remaining_indexes.append(index)
        return denied, remaining_calls, remaining_indexes

    @staticmethod
    def _safe_tool_error_code(result: ToolResult) -> str:
        if result.error is None:
            return ""
        code = result.error.code
        return code if isinstance(code, str) and re.fullmatch(r"[a-z0-9_-]{1,64}", code) else "tool_error"

    def _generate_summary(self, prompt: str) -> str:
        messages = [
            ChatMessage(role="system", content="你是上下文摘要器。"),
            ChatMessage(role="user", content=prompt),
        ]
        parts: list[str] = []
        for event in self.provider.stream_chat(messages, tools=[], allow_tool_calls=False):
            if hasattr(event, "text"):
                parts.append(event.text)
        return "".join(parts)

    def _make_unknown_tool_result(self, tool_call: ToolCall) -> ToolResult:
        return make_failure_result(
            tool_call.name,
            "unknown_tool",
            "模型请求了未注册的工具。",
            {"tool_name": tool_call.name},
            context=self.tool_context,
        )

    def _find_disallowed_tool_call(
        self,
        tool_calls: list[ToolCall],
        mode: AgentMode,
    ) -> ToolCall | None:
        for tool_call in tool_calls:
            if self.registry.get(tool_call.name) is None:
                continue
            if tool_call.name not in self._visible_tool_names(mode):
                return tool_call
        return None

    def _make_disallowed_tool_result(
        self,
        tool_call: ToolCall,
        mode: AgentMode,
    ) -> ToolResult:
        return make_failure_result(
            tool_call.name,
            "disallowed_tool",
            "当前模式不允许执行该工具。",
            {"tool_name": tool_call.name, "mode": mode.value},
            context=self.tool_context,
        )

    def _precheck_permissions(
        self,
        tool_calls: list[ToolCall],
        *,
        cancel_flag: Any | None = None,
    ) -> tuple[list[ToolExecutionRecord], list[ToolCall], list[int]]:
        denied_records: list[ToolExecutionRecord] = []
        allowed_tool_calls: list[ToolCall] = []
        allowed_indexes: list[int] = []

        if self.team_runtime is not None:
            self._team_admissions.clear()
            self.team_runtime.publish(visible_tool_names(self._active_mode, self.registry, self.skill_state), self._active_mode)
            publish_permissions = getattr(self.team_runtime, "publish_permissions", None)
            if publish_permissions is not None:
                publish_permissions(self.permission_manager)

        for index, tool_call in enumerate(tool_calls):
            if _is_cancelled(cancel_flag):
                break
            if self.team_runtime is not None:
                from newcode.teams.tools import TEAM_TOOLS, validate_arguments
                from newcode.teams.types import TeamError
                try:
                    if tool_call.name in TEAM_TOOLS:
                        validate_arguments(tool_call.name, tool_call.arguments, self.team_runtime.role)
                except TeamError as exc:
                    denied_records.append(ToolExecutionRecord(index, tool_call,
                        ToolResult.failure(tool_call.name, exc.code, "团队参数或角色无效。")))
                    continue
            if self.registry.get(tool_call.name) is None:
                allowed_tool_calls.append(tool_call)
                allowed_indexes.append(index)
                continue

            decision = self.permission_manager.check(tool_call, self.tool_context, self.registry.get(tool_call.name))
            if decision.decision is PermissionDecisionValue.ALLOW:
                if self.team_runtime is not None:
                    self._team_admissions[tool_call.id] = self._permission_stamp()
                allowed_tool_calls.append(tool_call)
                allowed_indexes.append(index)
                continue

            denied_records.append(
                ToolExecutionRecord(
                    index=index,
                    tool_call=tool_call,
                    result=self._make_permission_denied_result(tool_call, decision),
                )
            )

        return denied_records, allowed_tool_calls, allowed_indexes

    def _make_permission_denied_result(
        self,
        tool_call: ToolCall,
        decision: PermissionDecision,
    ) -> ToolResult:
        return make_failure_result(
            tool_call.name,
            "permission_denied",
            decision.reason,
            {
                "permission_layer": decision.layer.value,
                "risk_level": decision.risk_level.value,
                "matched_rule": decision.matched_rule,
                "decision_reason": decision.reason,
            },
            context=self.tool_context,
        )


def _is_cancelled(cancel_flag: Any | None) -> bool:
    if cancel_flag is None:
        return False
    if isinstance(cancel_flag, bool):
        return cancel_flag
    is_set = getattr(cancel_flag, "is_set", None)
    if callable(is_set):
        return bool(is_set())
    if hasattr(cancel_flag, "cancelled"):
        return bool(getattr(cancel_flag, "cancelled"))
    if hasattr(cancel_flag, "value"):
        return bool(getattr(cancel_flag, "value"))
    return False
