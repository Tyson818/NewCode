from types import SimpleNamespace

import pytest

from newcode.agent.events import AgentFinalAnswer, AgentToolCallStarted, AgentToolError
from newcode.agent.loop import AgentLoop
from newcode.config import AppConfig
from newcode.permissions.manager import PermissionManager
from newcode.permissions.types import ConfirmationResult, ConfirmationScope, PermissionDecisionValue
from newcode.providers.deepseek import DeepSeekProvider
from newcode.tools.web_search import DeepSeekSearchTool
from test_web_app import _PlainAnswerProvider, _real_application

URL = "https://www.hltv.org/news/12345/example"
QUESTION = "今天 HLTV 有什么新闻？"


@pytest.mark.parametrize("case", ["success", "not_executed", "empty", "failed_call", "api_error", "denied", "ordinary"])
def test_first_turn_search_is_authorized_and_isolated(tmp_path, case):
    requests = []
    url = {"type": "url", "url": URL, "published_at": "2026-12-12T01:00:00Z"}
    call = {"type": "deepseek_web_search", "action": {"type": "search"}, "status": "completed",
            "sources": [] if case == "empty" else [url]}
    if case == "failed_call":
        call["status"] = "failed"

    def create(**kwargs):
        requests.append(kwargs)
        if case == "api_error":
            raise RuntimeError("private error")
        return {"choices": [{"finish_reason": "stop", "message": {
            "content": "模拟新闻正文",
            "server_tool_calls": [] if case == "not_executed" else [{"calls": [call]}],
            "annotations": [{"type": "url_citation", "url_citation": {"url": URL}}],
        }}]}

    class Confirmer:
        def confirm(self, request, decision):
            assert request.tool_name == "deepseek_web_search" and not requests
            assert decision.decision is PermissionDecisionValue.REQUIRE_CONFIRMATION
            return ConfirmationResult(allowed=case != "denied", scope=ConfirmationScope.ONCE)

    chat = _PlainAnswerProvider()
    components = _real_application(tmp_path, chat).components
    client = SimpleNamespace(with_options=lambda **_: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    provider = DeepSeekProvider(AppConfig(model="deepseek-v4-pro"), "fixture", client)
    components["registry"].register(DeepSeekSearchTool(provider.search_web), read_only=True, do_visible=True)
    session = components["session"]
    session.add_user_message("PRIVATE_HISTORY")
    loop = AgentLoop(provider=chat, session=session, registry=components["registry"],
                     tool_context=components["tool_context"], permission_manager=PermissionManager(confirmer=Confirmer()))
    text = "修复代码并更新发布测试" if case == "ordinary" else QUESTION
    events = list(loop.run(text))
    final = next(item.content for item in events if isinstance(item, AgentFinalAnswer))
    started = [item.tool_call.name for item in events if isinstance(item, AgentToolCallStarted)]
    if case == "ordinary":
        assert not requests and not started and chat.calls == 1
        return
    assert chat.calls == 0 and started == ["deepseek_web_search"]
    if case == "denied":
        assert not requests and "未向 DeepSeek" in final
    else:
        request, = requests
        assert request["model"] == "deepseek-flash"
        assert request["tools"] == [{"type": "deepseek_web_search"}]
        assert request["messages"][1:] == [{"role": "user", "content": QUESTION}]
        assert "PRIVATE_HISTORY" not in str(request)
    if case == "success":
        assert all(value in final for value in (URL, "2026-12-12", "模拟新闻正文"))
    else:
        codes = {"not_executed": "search_not_executed", "empty": "search_no_results",
                 "failed_call": "search_server_failed", "api_error": "search_api_failed",
                 "denied": "permission_denied"}
        assert [item.code for item in events if isinstance(item, AgentToolError)] == [codes[case]]
        assert "模拟新闻正文" not in final and "private error" not in final

@pytest.mark.parametrize(("text", "routed"), [
    ("查一下12月12号的大湾区招聘会信息", True),
    ("查一下2026-12-12上海的展览信息", True),
    ("广州12月12日有哪些讲座？", True),
    ("查询工作区12月12日的日志", False),
    ("查询数据库12月12日订单", False),
    ("写一个12月12日的活动报名页面", False),
])
def test_dated_lookup_routes_public_questions_without_activity_keyword(text, routed):
    from newcode.tools.web_search import search_question

    assert bool(search_question(text)) is routed


@pytest.mark.parametrize("prior_success", [False, True])
@pytest.mark.parametrize("choice", ["n", "o"])
def test_dated_event_uses_web_permission_before_search(tmp_path, prior_success, choice):
    from fastapi.testclient import TestClient
    from newcode.web.app import create_web_app
    from test_web_app import _wait_web_event

    event_question = "查一下12月12号的大湾区招聘会信息"
    requests = []
    chat = _PlainAnswerProvider()
    application = _real_application(tmp_path, chat)

    def create(**kwargs):
        requests.append(kwargs)
        return {"choices": [{"finish_reason": "stop", "message": {
            "content": "主办方公告明确写明：活动于 12 月 12 日举行。",
            "server_tool_calls": [{"calls": [{
                "type": "deepseek_web_search", "status": "completed",
                "action": {"type": "search"}, "sources": [{"url": URL, "published_at": "2026-12-03"}],
            }]}],
            "annotations": [{"type": "url_citation", "url_citation": {"url": URL}}],
        }}]}

    client = SimpleNamespace(with_options=lambda **_: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    provider = DeepSeekProvider(AppConfig(model="deepseek-v4-pro"), "fixture", client)
    application.components["registry"].register(
        DeepSeekSearchTool(provider.search_web), read_only=True, do_visible=True,
    )
    app = create_web_app(application, port=8765, access_token="t" * 48)
    with TestClient(app) as http, http.websocket_connect("/ws", headers={
        "Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765",
    }) as ws:
        ws.send_json({"type": "auth", "token": "t" * 48})
        ws.receive_json()
        ws.receive_json()
        turns = [("event", event_question, choice)]
        if prior_success:
            turns.insert(0, ("prior", QUESTION, "o"))
        for request_id, text, decision in turns:
            before = len(requests)
            ws.send_json({"type": "turn.submit", "request_id": request_id, "text": text})
            seen = []
            required = _wait_web_event(ws, lambda e: e.get("request_id") == request_id and
                                       e["type"] in {"permission.required", "turn.stopped", "assistant.final"}, seen)
            assert required["type"] == "permission.required"
            assert required["payload"]["tool_name"] == "deepseek_web_search"
            assert required["payload"]["tool_call_id"].startswith("search-")
            assert len(requests) == before
            ws.send_json({"type": "permission.respond", "request_id": request_id, "choice": decision,
                          "confirmation_id": required["payload"]["confirmation_id"],
                          "tool_call_id": required["payload"]["tool_call_id"]})
            final = _wait_web_event(ws, lambda e: e.get("request_id") == request_id and
                                    e["type"] == "assistant.final", seen)
            _wait_web_event(ws, lambda e: e.get("request_id") == request_id and e["type"] == "session.state"
                            and e["payload"].get("busy") is False, seen)
            if decision == "n":
                assert len(requests) == before
                assert "未向 DeepSeek" in final["payload"]["content"]
                assert any(e["type"] == "tool.error" and e["payload"]["code"] == "permission_denied" for e in seen)
            else:
                assert len(requests) == before + 1
                assert requests[-1]["messages"][1:] == [{"role": "user", "content": text}]
                assert "不能以文章发布日期" in requests[-1]["messages"][0]["content"] or "绝不能以文章发布日期" in requests[-1]["messages"][0]["content"]
                assert "活动于 12 月 12 日举行" in final["payload"]["content"]
                assert "文章发布日期" in final["payload"]["content"] and "2026-12-03" in final["payload"]["content"]
    assert chat.calls == 0

@pytest.mark.parametrize("followup", [
    "查一下他们的比赛结果", "那明天呢", "给我找一下相关报道", "查一下g2 vs navi的结果",
])
def test_followups_reuse_only_prior_successful_public_question(tmp_path, followup):
    from newcode.tools.types import ToolResult

    provider = _PlainAnswerProvider()
    components = _real_application(tmp_path, provider).components
    session = components["session"]
    session.add_user_message("PRIVATE_HISTORY")
    session.add_assistant_message("PRIVATE_ANSWER")
    requests = []

    class Confirmer:
        def confirm(self, request, decision):
            assert decision.decision is PermissionDecisionValue.REQUIRE_CONFIRMATION
            assert len(requests) == len(confirmations)
            confirmations.append(request.original_args["question"])
            return ConfirmationResult(allowed=True, scope=ConfirmationScope.ONCE)

    confirmations = []

    def source(question):
        requests.append(question)
        return {"choices": [{"finish_reason": "stop", "message": {
            "content": "公开结果",
            "server_tool_calls": [{"calls": [{"type": "deepseek_web_search", "status": "completed",
                "action": {"type": "search"}, "sources": [{"url": URL}]}]}],
            "annotations": [{"type": "url_citation", "url_citation": {"url": URL}}],
        }}]}

    components["registry"].register(DeepSeekSearchTool(source), read_only=True, do_visible=True)
    loop = AgentLoop(provider=provider, session=session, registry=components["registry"],
                     tool_context=components["tool_context"], permission_manager=PermissionManager(confirmer=Confirmer()))
    for text in (QUESTION, followup):
        events = list(loop.run(text))
        assert len([e for e in events if isinstance(e, AgentToolCallStarted)]) == 1
        assert any(isinstance(e, AgentFinalAnswer) and URL in e.content for e in events)
    assert requests == confirmations and len(requests) == 2
    assert requests[0] == QUESTION and followup in requests[1]
    if followup != "查一下g2 vs navi的结果":
        assert QUESTION in requests[1]
    assert not any("PRIVATE" in request for request in requests)
    assert provider.calls == 0


@pytest.mark.parametrize("outcome", ["allow", "deny", "local", "chat"])
def test_model_may_request_same_search_tool_but_cannot_supply_payload(tmp_path, outcome):
    from newcode.providers.base import FinishReasonEvent, TextDelta, ToolCallEvent
    from newcode.tools.types import ToolCall

    user_input = "查一下g2 vs navi的结果"
    if outcome == "local":
        user_input = "在工作区查找比赛结果文件"
    elif outcome == "chat":
        user_input = "你好"
    confirmations, requests = [], []

    class Provider:
        def stream_chat(self, messages, tools=None, allow_tool_calls=True):
            exposed = any(t["function"]["name"] == "deepseek_web_search" for t in tools)
            assert exposed is (outcome != "local")
            if exposed and outcome != "chat":
                yield ToolCallEvent([ToolCall("model-search", "deepseek_web_search",
                                               {"question": "PRIVATE_TOOL_OUTPUT"})])
                yield FinishReasonEvent("tool_calls")
            else:
                yield TextDelta("普通回复")
                yield FinishReasonEvent("stop")

    def search(question):
        requests.append(question)
        return {"choices": [{"finish_reason": "stop", "message": {}}]}

    class Confirmer:
        def confirm(self, request, decision):
            assert not requests
            confirmations.append(request.original_args["question"])
            return ConfirmationResult(allowed=outcome == "allow", scope=ConfirmationScope.ONCE)

    provider = Provider()
    components = _real_application(tmp_path, provider).components
    components["registry"].register(DeepSeekSearchTool(search), read_only=True, do_visible=True)
    loop = AgentLoop(provider=provider, session=components["session"], registry=components["registry"],
                     tool_context=components["tool_context"], permission_manager=PermissionManager(confirmer=Confirmer()))
    events = list(loop.run(user_input))
    if outcome in {"local", "chat"}:
        assert not confirmations and not requests
    else:
        assert confirmations == [user_input]
        assert requests == ([user_input] if outcome == "allow" else [])
        assert [e.code for e in events if isinstance(e, AgentToolError)] == [
            "search_not_executed" if outcome == "allow" else "permission_denied",
        ]
