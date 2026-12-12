import pytest

from newcode.agent.events import AgentFinalAnswer, AgentToolCallStarted, AgentToolError, AgentToolResult
from newcode.agent.loop import AgentLoop
from newcode.tools import weather
from test_web_app import _PlainAnswerProvider, _real_application


def fake_weather(host, path, params):
    if path == "/v1/search":
        return {"results": [{"latitude": 22.3, "longitude": 114.2}]}
    return {
        "timezone": "Asia/Hong_Kong",
        "current": {"time": "2026-12-12T09:00", "temperature_2m": 19},
        "daily": {
            "time": ["2026-12-12", "2026-12-13"],
            "temperature_2m_min": [17, 15], "temperature_2m_max": [23, 20],
            "precipitation_probability_max": [12, 80], "weather_code": [2, 61],
        },
    }


@pytest.mark.parametrize(("text", "location", "day"), [
    ("香港今天天气怎么样？", "香港", 0),
    ("今天香港的天气怎么样？", "香港", 0),
    ("明天上海会下雨吗？", "上海", 1),
    ("今天的天气怎么样？", "", 0),
])
def test_clear_weather_intent(text, location, day):
    assert weather.weather_request(text) == (location, day)


@pytest.mark.parametrize("outcome", ["success", "denied", "source_failed", "chat", "missing_location"])
def test_weather_through_agent_loop(tmp_path, monkeypatch, outcome):
    from newcode.permissions.manager import PermissionManager
    from newcode.permissions.types import PermissionDecisionValue, PermissionMode

    provider = _PlainAnswerProvider()
    components = _real_application(tmp_path, provider).components
    components["registry"].register(weather.WeatherTool(), read_only=True, do_visible=True)
    # 用真实默认权限策略记录需要确认的工具，并模拟用户拒绝或仅本次允许。
    from newcode.permissions.types import ConfirmationResult, ConfirmationScope

    class Confirmer:
        def confirm(self, request, decision):
            assert request.tool_name == "get_weather"
            assert decision.decision is PermissionDecisionValue.REQUIRE_CONFIRMATION
            return ConfirmationResult(allowed=outcome != "denied", scope=ConfirmationScope.ONCE)

    calls = []

    def source(host, path, params):
        calls.append((host, path, params))
        if outcome == "source_failed":
            raise OSError("private diagnostic")
        return fake_weather(host, path, params)

    monkeypatch.setattr(weather, "_get_json", source)
    manager = PermissionManager(mode=PermissionMode.DEFAULT, confirmer=Confirmer())
    loop = AgentLoop(provider=provider, session=components["session"], registry=components["registry"],
                     tool_context=components["tool_context"], permission_manager=manager)
    text = {
        "chat": "帮我写一个天气应用",
        "missing_location": "明天会下雨吗？",
    }.get(outcome, "香港今天天气怎么样？")
    events = list(loop.run(text))
    final = next(event.content for event in events if isinstance(event, AgentFinalAnswer))
    started = [event.tool_call.name for event in events if isinstance(event, AgentToolCallStarted)]
    if outcome == "chat":
        assert not started and not calls and provider.calls == 1
        return
    assert provider.calls == 0
    if outcome == "missing_location":
        assert final == weather.ASK_LOCATION and not started and not calls
        events = list(loop.run("上海"))
        assert next(event.tool_call.arguments for event in events if isinstance(event, AgentToolCallStarted)) == {
            "location": "上海", "day": 1,
        }
        assert "80%" in next(event.content for event in events if isinstance(event, AgentFinalAnswer))
        return
    assert started == ["get_weather"]
    if outcome == "success":
        assert len(calls) == 2
        assert any(isinstance(event, AgentToolResult) for event in events)
        assert all(marker in final for marker in ("19 °C", "2026-12-12 09:00", "Open-Meteo"))
    else:
        code = "permission_denied" if outcome == "denied" else "weather_source_failed"
        assert [event.code for event in events if isinstance(event, AgentToolError)] == [code]
        assert len(calls) == (0 if outcome == "denied" else 1)
        assert "19 °C" not in final and "private diagnostic" not in final
