from __future__ import annotations

from io import StringIO
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from newcode import cli
from newcode.application import create_application_service
from newcode.agent.mode import AgentMode
from newcode.hooks.types import HookLoadResult, HookNetworkPolicy
from newcode.providers.base import TextDelta, ToolCallEvent
from newcode.persistence import SessionArchive
from newcode.session import ChatSession
from newcode.tools.registry import ToolRegistry, create_default_registry
from newcode.tools.types import ToolCall, ToolContext, ToolResult, ToolSpec


@pytest.fixture(autouse=True)
def _isolated_hook_config(monkeypatch):
    """原有 AgentLoop CLI 测试不读取本机用户级 Hook 配置。"""

    monkeypatch.setattr(cli, "load_hook_rules", lambda _root: HookLoadResult((), HookNetworkPolicy()))


class FakeProvider:
    def __init__(self, event_batches):
        self.event_batches = event_batches
        self.calls = []

    def stream_chat(self, messages, tools=None, allow_tool_calls=True):
        self.calls.append(
            {
                "messages": list(messages),
                "tools": tools,
                "allow_tool_calls": allow_tool_calls,
            }
        )
        yield from self.event_batches[min(len(self.calls) - 1, len(self.event_batches) - 1)]


class PromptRecorder:
    def __init__(self, values):
        self.values = list(values)

    def __call__(self, prompt):
        if not self.values:
            raise EOFError
        value = self.values.pop(0)
        if isinstance(value, BaseException):
            raise value
        return value


def run_cli(provider, tmp_path, inputs, session=None, *, registry=None, session_archive=None,
            application_service=None, cancel_flag_provider=None):
    output = StringIO()
    error = StringIO()
    session = session or ChatSession()
    code = cli.run_conversation(
        provider,
        session,
        registry=registry or create_default_registry(),
        tool_context=ToolContext(workspace_root=tmp_path),
        input_func=PromptRecorder(inputs),
        output=output,
        error_output=error,
        session_archive=session_archive,
        application_service=application_service,
        cancel_flag_provider=cancel_flag_provider,
    )
    return code, output.getvalue(), error.getvalue(), session


def tool_schema_names(tools):
    return {tool["function"]["name"] for tool in tools}


def tool_messages(messages):
    return [message for message in messages if message.role == "tool"]


class CountingReadTool:
    spec = ToolSpec(name="read_file", description="测试只读工具", parameters={"type": "object"})

    def __init__(self, started=None, release=None):
        self.calls = 0
        self.started = started
        self.release = release

    def run(self, arguments, context):
        self.calls += 1
        if self.started is not None:
            self.started.set()
            assert self.release.wait(5)
        return ToolResult.success("read_file", {"count": self.calls})


class RepeatingToolProvider:
    def __init__(self):
        self.calls = []

    def stream_chat(self, messages, tools=None, allow_tool_calls=True):
        self.calls.append(list(messages))
        call_id = f"count-{len(self.calls)}"
        yield ToolCallEvent([ToolCall(call_id, "read_file", {"path": "sample.txt"})])


def test_cli_plain_chat_uses_agent_loop(tmp_path):
    provider = FakeProvider([[TextDelta("你好")]])

    code, output, error, session = run_cli(provider, tmp_path, ["你好", "/exit"])

    assert code == 0
    assert error == ""
    assert "NewCode> 你好" in output
    assert [message.role for message in session.messages] == ["user", "assistant"]
    assert len(provider.calls) == 1


def test_cli_single_tool_call_feeds_result_to_next_provider_request(tmp_path):
    (tmp_path / "a.txt").write_text("file-content", encoding="utf-8")
    provider = FakeProvider(
        [
            [
                ToolCallEvent(
                    [
                        ToolCall(
                            id="call_1",
                            name="read_file",
                            arguments={"path": "a.txt"},
                            raw_arguments='{"path": "a.txt"}',
                        )
                    ]
                )
            ],
            [TextDelta("读取完成")],
        ]
    )

    code, output, error, session = run_cli(provider, tmp_path, ["读文件", "/exit"])

    assert code == 0
    assert error == ""
    assert "read_file" in output and "[迭代 1]" in output
    assert "读取完成" in output
    assert len(provider.calls) == 2
    tool_message = tool_messages(provider.calls[1]["messages"])[0]
    assert tool_message.role == "tool"
    assert "file-content" in tool_message.content
    assert [message.role for message in session.messages] == [
        "user",
        "assistant",
        "tool",
        "assistant",
    ]


@pytest.mark.parametrize("maximum", [8, 24])
def test_cli_budget_uses_shared_app_config_and_checkpoints_max_stop(tmp_path, maximum):
    provider = RepeatingToolProvider()
    registry = ToolRegistry()
    tool = CountingReadTool()
    registry.register(tool, read_only=True, do_visible=True)
    archive = SessionArchive(tmp_path, sessions_root=tmp_path / "sessions")
    app = create_application_service(config=SimpleNamespace(max_iterations=maximum))

    code, output, error, session = run_cli(
        provider, tmp_path, ["执行到上限", "/exit"], registry=registry,
        session_archive=archive, application_service=app,
    )

    restored = archive.restore(session.session_id)
    assert code == 0 and error == ""
    assert len(provider.calls) == maximum
    assert tool.calls == maximum
    assert f"迭代 {maximum}/{maximum}" in output
    assert "max_iterations" in output and "本轮未完成" in output
    assert "不会额外调用模型生成总结" in output
    assert restored.session is not None
    assert len(tool_messages(restored.session.messages)) == maximum


def test_checkpoint_failure_does_not_replace_stop_reason_or_log_exception_text(tmp_path, caplog):
    provider = RepeatingToolProvider()
    registry = ToolRegistry()
    registry.register(CountingReadTool(), read_only=True, do_visible=True)
    archive = SessionArchive(tmp_path, sessions_root=tmp_path / "sessions")
    original_checkpoint = archive.checkpoint

    def fail_checkpoint(session):
        raise OSError("private-path-and-secret-marker")

    archive.checkpoint = fail_checkpoint
    app = create_application_service(config=SimpleNamespace(max_iterations=1))
    code, output, error, _session = run_cli(
        provider, tmp_path, ["触发上限", "/exit"], registry=registry,
        session_archive=archive, application_service=app,
    )

    assert code == 0 and error == ""
    assert "max_iterations" in output
    assert "private-path-and-secret-marker" not in output
    assert "private-path-and-secret-marker" not in caplog.text
    assert "session_checkpoint_failed" in caplog.text
    archive.checkpoint = original_checkpoint


def test_cli_safe_diagnostics_do_not_print_freeform_tool_error_or_untrusted_ids():
    from newcode.agent.events import AgentToolError

    output = StringIO()
    cli._consume_agent_events(
        [AgentToolError(
            ToolCall("credential=private-value", "unsafe tool name", {}),
            "command and prompt must stay private", code="unsafe code",
            iteration=2, details={"matched_rule": "untrusted rule text"},
        )],
        output=output, error_output=StringIO(), diagnostic_request_id="cli:test:1",
    )
    rendered = output.getvalue()
    assert "cli:test:1" in rendered and "迭代 2" in rendered
    assert "tool_error" in rendered and "unknown_tool_call" in rendered
    assert "private-value" not in rendered
    assert "command and prompt" not in rendered
    assert "untrusted rule text" not in rendered


def test_unexpected_agent_exception_is_safe_stop_and_is_checkpointed(tmp_path):
    class BrokenProvider:
        def stream_chat(self, messages, tools=None, allow_tool_calls=True):
            raise RuntimeError("private exception secret-marker")

    archive = SessionArchive(tmp_path, sessions_root=tmp_path / "sessions")
    code, output, error, session = run_cli(
        BrokenProvider(), tmp_path, ["触发内部异常", "/exit"], session_archive=archive,
    )

    restored = archive.restore(session.session_id)
    assert code == 0 and error == ""
    assert "internal_error" in output
    assert "private exception" not in output and "secret-marker" not in output
    assert restored.session is not None
    assert [message.content for message in restored.session.messages if message.role == "user"] == ["触发内部异常"]


def test_cancelled_unexecuted_tool_exchange_is_checkpointed_without_fabricated_result(tmp_path):
    from threading import Event

    cancelled = Event()

    class CancellingProvider:
        def stream_chat(self, messages, tools=None, allow_tool_calls=True):
            cancelled.set()
            yield ToolCallEvent([ToolCall("cancelled-call", "write_file", {"path": "never.txt", "content": "x"})])

    archive = SessionArchive(tmp_path, sessions_root=tmp_path / "sessions")
    code, output, error, session = run_cli(
        CancellingProvider(), tmp_path, ["取消中的请求", "/exit"], session_archive=archive,
        cancel_flag_provider=lambda: cancelled,
    )
    restored = archive.restore(session.session_id)

    assert code == 0 and error == ""
    assert "user_cancelled" in output
    assert not (tmp_path / "never.txt").exists()
    assert restored.session is not None
    assert [message.role for message in restored.session.messages] == ["user"]
    assert tool_messages(restored.session.messages) == []


def test_non_natural_checkpoint_waits_until_tool_executor_has_returned(tmp_path):
    started, release = Event(), Event()
    provider = FakeProvider([[ToolCallEvent([ToolCall("blocked-call", "read_file", {"path": "sample.txt"})])], [TextDelta("完成")]])
    registry = ToolRegistry()
    tool = CountingReadTool(started, release)
    registry.register(tool, read_only=True, do_visible=True)
    archive = SessionArchive(tmp_path, sessions_root=tmp_path / "sessions")
    checkpoints = []
    original_checkpoint = archive.checkpoint

    def observe_checkpoint(session):
        checkpoints.append(tuple(session.messages))
        original_checkpoint(session)

    archive.checkpoint = observe_checkpoint
    failures = []

    def run():
        try:
            cli.run_conversation(
                provider, ChatSession(), registry=registry,
                tool_context=ToolContext(workspace_root=tmp_path),
                input_func=PromptRecorder(["执行慢工具", "/exit"]),
                output=StringIO(), error_output=StringIO(), session_archive=archive,
            )
        except BaseException as exc:  # surfaced after the worker is released
            failures.append(exc)

    worker = Thread(target=run)
    worker.start()
    try:
        assert started.wait(3)
        assert checkpoints == []
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert failures == []
    assert checkpoints
    assert len(tool_messages(checkpoints[0])) == 1


def test_cli_plan_and_do_switch_modes_without_session_messages(tmp_path):
    provider = FakeProvider([[TextDelta("计划")], [TextDelta("执行")]])
    session = ChatSession()

    code, output, error, session = run_cli(
        provider,
        tmp_path,
        ["/plan", "先计划", "/do", "再执行", "/exit"],
        session,
    )

    assert code == 0
    assert error == ""
    assert "Plan Mode" in output
    assert "Do Mode" in output
    assert tool_schema_names(provider.calls[0]["tools"]) == {
        "read_file",
        "find_files",
        "search_code",
        "load_skill",
    }
    assert tool_schema_names(provider.calls[1]["tools"]) == {
        "read_file",
        "write_file",
        "replace_in_file",
        "run_command",
        "find_files",
        "search_code",
        "load_skill",
    }
    assert [message.content for message in session.messages if message.role == "user"] == [
        "先计划",
        "再执行",
    ]


def test_cli_keyboard_interrupt_before_input_does_not_call_provider(tmp_path):
    provider = FakeProvider([[TextDelta("不应调用")]])

    code, output, error, _ = run_cli(provider, tmp_path, [KeyboardInterrupt()])

    assert code == 0
    assert error == ""
    assert provider.calls == []
    assert "已中断对话" in output


def test_cli_keyboard_interrupt_during_agent_run_stops_current_task(tmp_path):
    class InterruptingProvider(FakeProvider):
        def stream_chat(self, messages, tools=None, allow_tool_calls=True):
            self.calls.append(
                {
                    "messages": list(messages),
                    "tools": tools,
                    "allow_tool_calls": allow_tool_calls,
                }
            )
            raise KeyboardInterrupt

    provider = InterruptingProvider([])

    code, output, error, _ = run_cli(provider, tmp_path, ["开始", "/exit"])

    assert code == 0
    assert error == ""
    assert len(provider.calls) == 1
    assert "已中断当前任务" in output
