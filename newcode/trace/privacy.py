"""只提取固定类别和有限数字，禁止任意文本、外部 ID 或嵌套对象。"""
import re
from functools import lru_cache
from types import MappingProxyType

_TOOLS = frozenset("read_file write_file replace_in_file run_command find_files search_code "
                   "load_skill agent get_weather deepseek_web_search".split())
_ERRORS = frozenset("timeout permission_denied command_failed not_unique_match invalid_arguments "
                    "execution_error unknown_tool hook_tool_denied disallowed_tool tool_cancelled "
                    "file_not_found path_outside_workspace".split())
_LAYERS = frozenset("hard_denylist workspace_sandbox session_rules local_project_rules project_rules "
                    "user_global_rules built_in_rules permission_mode hitl_confirmation other".split())
_REASONS = frozenset("final_answer max_iterations user_cancelled unknown_tool_limit disallowed_tool_call "
                     "provider_error tool_error_limit provider_output_truncated provider_content_filtered "
                     "provider_finish_reason_unsupported empty_response internal_error interrupted".split())
_FINISH = frozenset({"stop", "length", "content_filter", "tool_calls", "absent", "other"})
_CALL = {"iteration": int, "index": int}
_SCHEMA = {
    "trace.seal": {"expected": int, "lost": int},
    "input.accepted": {"size": {"empty", "short", "medium", "long"},
                       "kind_of_input": {"plain", "review", "skill"}},
    "iteration.begin": {"iteration": int},
    "agent.terminal": {"reason": _REASONS, "finish": _FINISH},
    "consumer.end": {"state": {"exhausted", "closed", "exception"}},
    "checkpoint": {"state": {"skipped", "returned", "failed"}},
    "tool.proposed": {**_CALL, "tool": _TOOLS | {"other", "parse_json", "parse_dsml"}, "argument_count": int,
                      "origin": {"model", "host"}},
    "tool.rewritten": _CALL,
    "permission.decision": {**_CALL, "layer": _LAYERS, "decision": {"allow", "deny", "require_confirmation"}},
    "confirmation.begin": {**_CALL, "layer": _LAYERS, "source": {"default", "cli", "other"}},
    "confirmation.end": {**_CALL, "state": {"allowed", "denied", "error"},
                         "cause": {"user_allowed", "user_denied", "noninteractive", "default_denied",
                                   "confirmation_interrupted", "timeout", "unknown"}},
    "hook.decision": {**_CALL, "denied": bool},
    "hook.error": _CALL,
    "tool.queued": _CALL,
    "worker.enter": _CALL,
    "tool.enter": _CALL,
    "tool.return": {**_CALL, "ok": bool, "code": _ERRORS | {"none", "other"}},
    "call.closed": {**_CALL, "state": {"returned", "permission", "hook", "mode", "batch_skipped",
                                      "mixed_search", "unknown_tool", "cancelled_before_run",
                                      "policy", "unknown", "provider_error", "provider_output_truncated",
                                      "provider_content_filtered", "provider_finish_reason_unsupported",
                                      "user_cancelled", "interrupted", "internal_error"}},
    "context.begin": {"version": int, "manual": bool},
    "artifact.externalized": {"count": int, "failures": int, "version": int},
    "history.compacted": {"replaced": bool, "version": int},
    "context.end": {"version": int, "state": {"unchanged", "replaced", "failed", "exception"}},
}


@lru_cache(maxsize=16)
def _extra(kind):
    from .usage import MODELS, PURPOSES, TOKENS
    purposes = PURPOSES | {"hook", "webhook"}
    if kind == "trace.open":
        # 兼容早期没有角色的开流记录。
        return {}, {"role": {"foreground", "auxiliary"}}
    if kind == "snapshot":
        return ({**_CALL, "baseline":{"tracked","dirty","untracked","non_git","unknown"},
                 "change":{"create","modify","delete","unknown"}, "snapshot":"id",
                 "attribution":{"pre_existing","external","mixed","unknown","command_isolated"}}, {})
    if kind == "file.write":
        return ({**_CALL, "operation":{"write","replace"}, "state":{"attempt","possible_partial","direct_tool"}},
                {"target":"id","before":"id","after":"id","before_lines":int,"after_lines":int,
                 "size":{"empty","small","medium","large"},"replacements":int,
                 "representation":{"logical_utf8"},"digest":{"run_hmac_sha256_128"},
                 "before_missing":{"blind_write","restricted","oversize"},
                 "after_missing":{"restricted","oversize"},"omission":{"restricted"}})
    if kind == "command":
        return ({**_CALL, "family":{"pytest","unittest","other"},
                 "state":{"not_started","attempt","timeout","launch_failed","returned"}},
                {"exit_code":"signed","source":{"external_output"},"parser":int,
                 "verification":{"unknown","reported_pass","reported_fail","skipped_only"},
                 "reason":{"ambiguous","summary","truncated","lossy","unrecognized","empty_suite","collection_error"},
                 **dict.fromkeys(("passed","failed","errors","skipped","xfailed","xpassed","ran"), int)})
    if kind == "flow.begin":
        return {"purpose": purposes}, {}
    if kind == "flow.end":
        return {"state": {"returned", "failed", "interrupted"}}, {}
    if kind == "relation":
        return {"purpose": purposes, "parent": "id", "link": "id", "queued_ns": int}, {}
    if kind == "dispatch":
        return {"purpose": purposes, "link": "id"}, _CALL
    if kind == "boundary":
        return {"state": {"isolated_skill","cache","guard","denied","outside","shared","idle",
                "mcp_attempt","mcp_return","hook_submit","hook_attempt","hook_return","accepted",
                "rejected","delivered","timeout","cancel","unbound","inner_enter","inner_return","collected","mixed","error"}}, {**_CALL,"link":"id"}
    models = MODELS | {"other"}
    if kind == "request.begin":
        return {"request": "id", "purpose": PURPOSES, "provider": {"deepseek"}, "model": models}, {}
    if kind == "request.end":
        return ({"request": "id", "state": {"ok","failed","interrupted"}, "duration_ns": int,
                 "returned": models | {"absent"}, "quality": {"actual","partial","missing","conflict"}},
                {**dict.fromkeys(TOKENS, int), "first_ns": int, "output_ns": int,
                 "estimated_cost": "decimal", "currency": {"CNY","USD","EUR"}, "price_version": int})
    raise ValueError


def validate(kind, values):
    if type(kind) is not str or type(values) is not dict:
        raise ValueError
    schema = _SCHEMA.get(kind)
    if kind == "trace.seal" and "capture_ns" in values:
        schema = {**schema, "capture_ns": int}
    if schema is None:
        schema, optional = _extra(kind)
        if not schema.keys() <= values.keys():
            raise ValueError
        schema = {**schema, **optional}
    elif len(values) != len(schema):
        raise ValueError
    for key, value in values.items():
        if type(key) is not str or key not in schema:
            raise ValueError
        rule = schema[key]
        if rule is int:
            if type(value) is not int or not 0 <= value < 2**63:
                raise ValueError
        elif rule is bool:
            if type(value) is not bool:
                raise ValueError
        elif rule == "signed":
            if type(value) is not int or not -(2**63) <= value < 2**63:
                raise ValueError
        elif rule in ("id", "decimal"):
            pattern = r"[0-9a-f]{32}" if rule == "id" else r"[0-9]{1,40}(?:\.[0-9]{1,16})?"
            if type(value) is not str or not re.fullmatch(pattern, value):
                raise ValueError
        elif type(value) is not str or len(value) > 64 or value not in rule:
            raise ValueError
    return MappingProxyType(dict(values))


def category(value, allowed):
    return value if type(value) is str and len(value) <= 64 and value in allowed else "other"


def constraints(values):
    if type(values) is not tuple:
        return ()
    allowed = {"read_only", "no_network", "limited_scope", "verify"}
    return tuple(v for v in values[:8] if category(v, allowed) != "other")


def input_shape(text, input_kind):
    length = len(text)
    size = "empty" if not length else "short" if length <= 128 else "medium" if length <= 2048 else "long"
    return {"size": size, "kind_of_input": input_kind}


def terminal(reason, finish):
    return {"reason": reason, "finish": "absent" if finish is None else category(finish, _FINISH)}


def proposal(call):
    tool = category(call.name, _TOOLS)
    if type(call.name) is str and call.name == "__tool_call_parse_error__":
        tool = ("parse_dsml" if type(call.id) is str and call.id == "dsml_tool_call_parse_error"
                else "parse_json")
    return {"tool": tool, "argument_count": min(32, len(call.arguments))}


def decision_fields(decision):
    return {"layer": category(decision.layer.value, _LAYERS), "decision": decision.decision.value}


def result_fields(result):
    return {"ok": result.ok, "code": category(result.error.code, _ERRORS) if result.error else "none"}
