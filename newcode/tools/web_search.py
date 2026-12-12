"""仅为明确联网问题启用 DeepSeek 内置搜索。"""
from datetime import date, datetime
import json
import re
from urllib.parse import urlsplit
from uuid import uuid4

from newcode.tools.types import ToolCall, ToolResult, ToolSpec

SEARCH_TOOL = "deepseek_web_search"
_EXPLICIT = re.compile(r"^(?:请)?(?:帮我)?(?:上网|联网)(?:查(?:询|找)?|搜索|搜一下)\s*[:：]?\s*(.+)$")
_TIMELY = re.compile(r"(?:今天|今日|现在|目前|最新|近期|本周|刚刚|实时)")
_DATED = re.compile(r"(?:(?:\d{4}年)?(?:1[0-2]|0?[1-9])月(?:3[01]|[12]\d|0?[1-9])(?:日|号)?|(?<!\d)\d{4}-\d{2}-\d{2}(?!\d))")
_LOOKUP = re.compile(r"^(?:请(?:帮我)?|帮我)?(?:查一下|查一查|查询|搜索|搜一下|找一下)|(?:有哪些|有什么|在哪里|在哪儿|几点|什么时候|如何报名)|吗[？?。]?$")
_PUBLIC = re.compile(r"(?:新闻|消息|动态|赛况|比分|赛事结果|股价|汇率|公告|更新|发布|价格)")
_LOCAL = re.compile(r"(?:本地|工作区|仓库|文件|日志|代码|命令|项目|写一个|实现|编写|重构|修复|运行|示例|测试|模拟|数据库|SQL|读取|筛选)")


_FOLLOW_UP = re.compile(r"^(?:那|然后|还有|以及).+(?:呢|吗|么)[？?。]?$|(?:他们|她们|它们|这场|那场|相关|上述)\S+")


def public_search_input(text: str) -> str | None:
    question = text.strip()
    if (not 0 < len(question) <= 500 or not question.isprintable()
            or question.startswith("/") or _LOCAL.search(question)):
        return None
    return question


def search_question(text: str, prior_question: str | None = None) -> str | None:
    question = public_search_input(text)
    if question is None:
        return None
    explicit = _EXPLICIT.fullmatch(question)
    lookup = _LOOKUP.search(question)
    if explicit or (_TIMELY.search(question) and _PUBLIC.search(question)) or (_DATED.search(question) and lookup):
        return question
    if prior_question and (_FOLLOW_UP.search(question) or _LOOKUP.match(question)):
        return question
    return None


def prior_public_search(messages) -> str | None:
    """仅沿用紧邻上一轮已成功搜索的公开用户问题。"""
    successful_ids = set()
    search_ids = set()
    for message in reversed(messages):
        if message.role == "user":
            return public_search_input(message.content or "") if successful_ids & search_ids else None
        if message.role == "tool":
            try:
                result = json.loads(message.content or "")
            except ValueError:
                continue
            if isinstance(result, dict) and result.get("tool_name") == SEARCH_TOOL and result.get("ok") is True:
                successful_ids.add(message.tool_call_id)
        for call in message.tool_calls or ():
            if call.name == SEARCH_TOOL:
                search_ids.add(call.id)
    return None


def contextual_search_question(question: str, prior_question: str | None) -> str:
    if prior_question and _FOLLOW_UP.search(question):
        combined = f"上一轮公开查询：{prior_question}；本轮问题：{question}"
        if len(combined) <= 500:
            return combined
    return question


def make_search_call(question: str) -> ToolCall:
    args = {"question": question}
    return ToolCall("search-" + uuid4().hex, SEARCH_TOOL, args, json.dumps(args, ensure_ascii=False))


class DeepSeekSearchTool:
    spec = ToolSpec(
        SEARCH_TOOL,
        "仅当用户需要外部公开信息时单独调用。应用使用当前用户问题和必要的公开追问背景；"
        "普通聊天、本地文件搜索、代码、项目内容或命令结果不得使用此工具。无需传参数。",
        {"type": "object", "properties": {}, "additionalProperties": False},
    )

    def __init__(self, search):
        self.search = search

    def run(self, arguments, context):
        question = arguments.get("question")
        if not isinstance(question, str) or not question.strip() or len(question) > 500 or not question.isprintable():
            return ToolResult.failure(SEARCH_TOOL, "search_input_invalid", "搜索问题无效。")
        if (any(value and value in question for value in context.sensitive_values)
                or re.search(r"(?i)\b(?:bearer\s+\S+|(?:api[_ -]?key|token|password|secret)\s*[:=]\s*\S+)", question)):
            return ToolResult.failure(SEARCH_TOOL, "search_input_sensitive", "问题含有敏感信息，未发出搜索请求。")
        try:
            response = self.search(question)
            return parse_search_response(response)
        except Exception:
            return ToolResult.failure(SEARCH_TOOL, "search_api_failed", "DeepSeek 搜索接口请求失败。")


def _publication_date(value):
    if not isinstance(value, str) or not re.match(r"^\d{4}-\d{2}-\d{2}(?:$|T)", value):
        return None
    try:
        return date.fromisoformat(value).isoformat() if len(value) == 10 else datetime.fromisoformat(
            value.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return None


def _source_url(value):
    if (not isinstance(value, str) or len(value) > 500
            or re.search(r"[\s<>()\\\[\]]", value)):
        return None
    try:
        url = urlsplit(value)
        if (url.scheme in {"http", "https"} and url.hostname and not url.username and not url.password
                and "@" not in url.netloc and not url.query and not url.fragment):
            return value
    except ValueError:
        pass
    return None


def parse_search_response(response):
    if response.get("error"):
        return ToolResult.failure(SEARCH_TOOL, "search_api_failed", "DeepSeek 搜索接口返回错误。")
    choice = response["choices"][0]
    if choice.get("finish_reason") != "stop":
        return ToolResult.failure(SEARCH_TOOL, "search_api_failed", "DeepSeek 搜索响应未正常完成。")
    message = choice["message"]
    calls = [call for step in message.get("server_tool_calls") or [] for call in step.get("calls") or []
             if call.get("type") == SEARCH_TOOL and (call.get("action") or {}).get("type") == "search"]
    if not calls:
        return ToolResult.failure(SEARCH_TOOL, "search_not_executed", "DeepSeek 未执行搜索，无法核实最新信息。")
    completed = [call for call in calls if call.get("status") == "completed" and not call.get("error")]
    if not completed:
        return ToolResult.failure(SEARCH_TOOL, "search_server_failed", "DeepSeek 执行搜索失败。")

    sources = {}
    for call in completed:
        for item in call.get("sources") or []:
            url = _source_url(item.get("url"))
            if not url or url in sources:
                continue
            sources[url] = {"url": url, "published_at": _publication_date(item.get("published_at"))}
            if len(sources) >= 24:
                break
        if len(sources) >= 24:
            break
    if not sources:
        return ToolResult.failure(SEARCH_TOOL, "search_no_results", "DeepSeek 已执行搜索，但没有可引用的结果。")

    cited = []
    for annotation in message.get("annotations") or []:
        url = (annotation.get("url_citation") or {}).get("url")
        if annotation.get("type") == "url_citation" and isinstance(url, str) and url in sources and url not in cited:
            cited.append(url)
    answer = message.get("content")
    if not cited or not isinstance(answer, str) or not answer.strip() or len(answer) > 6000:
        return ToolResult.failure(SEARCH_TOOL, "search_unverified_answer", "DeepSeek 已返回搜索结果，但未提供可对应来源的完整答复。")
    return ToolResult.success(SEARCH_TOOL, {"answer": answer.strip(), "sources": [sources[url] for url in cited[:8]]})


def search_reply(result: ToolResult) -> str:
    if not result.ok:
        if result.error and result.error.code == "permission_denied":
            return "联网查询未获授权，未向 DeepSeek 发出搜索请求。"
        return result.error.message if result.error else "联网查询未完成。"
    data = result.data
    sources = "\n".join(
        f"- {source['url']} · {source['published_at'] or '来源未提供发布日期'}"
        for source in data["sources"]
    )
    return f"{data['answer']}\n\n来源与文章发布日期（DeepSeek 返回，不能作为活动举办日期）\n{sources}"
