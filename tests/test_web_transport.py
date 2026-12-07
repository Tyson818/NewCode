import asyncio

from newcode.web.transport import BoundedEventBridge


def test_event_bridge_preserves_order_and_enforces_count_bound():
    async def scenario():
        overflow = []
        bridge = BoundedEventBridge(lambda: overflow.append(True))
        queue = asyncio.Queue(maxsize=2)
        bridge.attach(asyncio.get_running_loop(), queue)
        bridge.publish("connection.pong", {})
        bridge.publish("connection.pong", {})
        bridge.publish("connection.pong", {})
        await asyncio.sleep(0)
        first = queue.get_nowait()
        second = queue.get_nowait()
        assert first["seq"] == 1 and second["seq"] == 2
        assert overflow == [True]
    asyncio.run(scenario())


def test_event_projection_masks_secrets_and_limits_payload():
    from newcode.agent.events import AgentTextDelta
    from newcode.web.serialization import safe_agent_event

    event = safe_agent_event(AgentTextDelta("api_key=abc supersecret " + "x" * 10_000), ("supersecret",))
    assert event is not None and event[0] == "assistant.delta"
    assert "supersecret" not in event[1]["text"]
    assert "api_key=abc" not in event[1]["text"]
    assert len(event[1]["text"]) <= 8_000
    from newcode.web.serialization import safe_text
    masked = safe_text('{"access_token":"abc123","Authorization":"Bearer secret-bearer"}')
    assert "abc123" not in masked and "secret-bearer" not in masked


def test_stop_reasons_remain_distinct_from_tool_errors():
    from newcode.agent.config import StopReason
    from newcode.agent.events import AgentStopped, AgentToolError
    from newcode.web.serialization import safe_agent_event

    cancelled = safe_agent_event(AgentStopped(StopReason.USER_CANCELLED, "cancelled", finish_reason="stop"))
    provider = safe_agent_event(AgentStopped(StopReason.PROVIDER_ERROR, "provider failed"))
    tool = safe_agent_event(AgentToolError(None, "tool failed", code="execution_error"))

    assert cancelled == ("turn.stopped", {"code": "turn_cancelled", "reason": "user_cancelled", "finish_reason": "stop"})
    assert provider is not None and provider[0] == "turn.stopped" and provider[1]["code"] == "provider_error"
    assert tool is not None and tool[0] == "tool.error" and tool[1]["code"] == "execution_error"


def test_stop_and_tool_error_projection_include_bounded_execution_diagnostics():
    from newcode.agent.config import StopReason
    from newcode.agent.events import AgentStopped, AgentToolError
    from newcode.tools.types import ToolCall
    from newcode.web.serialization import safe_agent_event

    stopped = safe_agent_event(AgentStopped(
        StopReason.MAX_ITERATIONS, "safe", iteration=24, max_iterations=24,
    ))
    denied = safe_agent_event(AgentToolError(
        ToolCall("call-1", "write_file", {}), "拒绝", code="permission_denied",
        iteration=8, details={"matched_rule": "workspace.write"},
    ))

    assert stopped == ("turn.stopped", {
        "code": "max_iterations", "reason": "max_iterations", "iteration": 24, "max_iterations": 24,
    })
    assert denied is not None and denied[1]["code"] == "permission_denied"
    assert denied[1]["iteration"] == 8 and denied[1]["rule_id"] == "workspace.write"

    unsafe_id = safe_agent_event(AgentToolError(
        ToolCall("credential=private-value", "bad tool name", {}), "credential=private-value",
        code="not a code", details={"matched_rule": "not a stable rule id"},
    ))
    assert unsafe_id is not None
    assert unsafe_id[1]["tool_call_id"] == "unknown_tool_call"
    assert unsafe_id[1]["code"] == "tool_error"
    assert "private-value" not in str(unsafe_id)
    assert "rule_id" not in unsafe_id[1]


def test_event_bridge_byte_budget_and_single_event_limit_are_enforced():
    async def scenario():
        overflow = []
        bridge = BoundedEventBridge(lambda: overflow.append(True))
        queue = asyncio.Queue(maxsize=1_024)
        bridge.attach(asyncio.get_running_loop(), queue)
        for index in range(900):
            bridge.publish("assistant.delta", {"text": "x" * 1_200, "stream_id": "r:1", "chunk_index": index}, request_id="r")
        assert queue.qsize() < 900
        assert overflow
        assert bridge.current_sequence == 900

        too_large = []
        bounded = BoundedEventBridge(lambda: too_large.append(True))
        bounded.attach(asyncio.get_running_loop(), asyncio.Queue(maxsize=4))
        bounded.publish("assistant.delta", {"text": "x" * 1_201, "stream_id": "r:1", "chunk_index": 0}, request_id="r")
        assert too_large
        assert bounded.current_sequence == 0
    asyncio.run(scenario())
