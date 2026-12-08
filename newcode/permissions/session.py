from __future__ import annotations

from dataclasses import dataclass, field

from newcode.permissions.rules import PermissionRuleSet
from newcode.permissions.types import (
    PermissionDecisionValue,
    PermissionLayer,
    PermissionMatch,
    PermissionRequest,
    PermissionRule,
    RiskLevel,
)


@dataclass
class SessionPermissionRules:
    rules: list[PermissionRule] = field(default_factory=list)

    def add_rule(self, rule: PermissionRule) -> None:
        if rule.source is not PermissionLayer.SESSION_RULES:
            raise ValueError("session rule 的 source 必须是 session_rules")
        self.rules.append(rule)

    def add_allow_for_request(
        self,
        request: PermissionRequest,
        *,
        reason: str = "本会话允许同类操作",
    ) -> PermissionRule:
        rule = PermissionRule(
            id=f"session_allow_{len(self.rules) + 1}",
            tool=request.tool_name,
            match=_match_for_request(request),
            action=PermissionDecisionValue.ALLOW,
            reason=reason,
            risk_level=RiskLevel.MEDIUM,
            source=PermissionLayer.SESSION_RULES,
        )
        self.add_rule(rule)
        return rule

    def as_rule_set(self) -> PermissionRuleSet:
        return PermissionRuleSet(
            source=PermissionLayer.SESSION_RULES,
            rules=tuple(self.rules),
        )


def _match_for_request(request: PermissionRequest) -> PermissionMatch:
    mcp_server = request.normalized_args.get("mcp_server")
    mcp_tool = request.normalized_args.get("mcp_tool")
    if isinstance(mcp_server, str) and isinstance(mcp_tool, str):
        return PermissionMatch(mcp_server=mcp_server, mcp_tool=mcp_tool)
    command = request.normalized_args.get("command")
    if isinstance(command, str):
        return PermissionMatch(command=command)

    relative_path = request.normalized_args.get("relative_path")
    if isinstance(relative_path, str):
        return PermissionMatch(path=relative_path)

    raise ValueError("当前请求无法生成 session allow rule")


def session_allow_scope_description(request: PermissionRequest) -> str:
    """说明当前 session grant 的真实匹配维度；不把它描述成任务或目录授权。"""

    precedence = (
        "硬拒绝列表与 workspace sandbox 仍先检查；本规则命中后会先于其余项目/用户规则、"
        "内置策略与模式判定生效。"
    )
    try:
        match = _match_for_request(request)
    except ValueError:
        return "本会话允许无法为该请求建立复用规则；请使用仅本次允许或拒绝。"
    if match.command is not None:
        if request.tool_name == "run_command":
            scope = "同一 run_command 工具且命令文本完全相同；工作目录和任务不参与匹配。"
        else:
            scope = f"同一 {request.tool_name} 工具且操作标识完全相同；其他未列参数不参与匹配。"
        return f"本会话允许范围：{scope}{precedence}"
    if match.path is not None:
        scope = (
            f"同一 {request.tool_name} 工具且 workspace 相对路径完全相同；"
            "文件内容、替换内容等其他参数不参与匹配；不是目录或任务级授权。"
        )
        return f"本会话允许范围：{scope}{precedence}"
    if match.mcp_server is not None and match.mcp_tool is not None:
        scope = (
            f"同一 MCP server（{match.mcp_server}）和 tool（{match.mcp_tool}）；"
            "调用参数不参与匹配。"
        )
        return f"本会话允许范围：{scope}{precedence}"
    return "本会话允许无法为该请求建立复用规则；请使用仅本次允许或拒绝。"
