import sys
import os
import subprocess

import pytest

from newcode.tools.command_tool import RunCommandTool
from newcode.tools.types import ToolContext


def context(tmp_path):
    return ToolContext(workspace_root=tmp_path, command_timeout_seconds=1)


def test_run_command_success(tmp_path):
    result = RunCommandTool().run(
        {"command": f'"{sys.executable}" -c "print(123)"'},
        context(tmp_path),
    )

    assert result.ok is True
    assert result.data["exit_code"] == 0
    assert "123" in result.data["stdout"]


def test_run_command_failure_keeps_output(tmp_path):
    command = (
        f'"{sys.executable}" -c "import sys; print(\'out\'); '
        f'print(\'err\', file=sys.stderr); sys.exit(2)"'
    )

    result = RunCommandTool().run({"command": command}, context(tmp_path))

    assert result.ok is False
    assert result.error.code == "command_failed"
    assert result.error.details["exit_code"] == 2
    assert "out" in result.error.details["stdout"]
    assert "err" in result.error.details["stderr"]


def test_run_command_timeout(tmp_path):
    result = RunCommandTool().run(
        {
            "command": f'"{sys.executable}" -c "import time; time.sleep(2)"',
            "timeout_seconds": 0.1,
        },
        context(tmp_path),
    )

    assert result.ok is False
    assert result.error.code == "timeout"


def test_run_command_rejects_empty_command(tmp_path):
    result = RunCommandTool().run({"command": ""}, context(tmp_path))

    assert result.ok is False
    assert result.error.code == "invalid_arguments"


def test_run_command_decodes_legacy_code_page_bytes_and_reports_loss(monkeypatch, tmp_path):
    import newcode.tools.command_tool as command_module

    monkeypatch.setattr(command_module, "_output_encodings", lambda: ("utf-8", "cp936"))
    monkeypatch.setattr(
        command_module.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args="fake", returncode=0, stdout="目录中文".encode("cp936"), stderr="错误中文".encode("cp936")
        ),
    )
    result = RunCommandTool().run({"command": "fake"}, context(tmp_path))
    assert result.ok is True
    assert result.data["stdout"] == "目录中文"
    assert result.data["stderr"] == "错误中文"
    assert "decode_warning" not in result.data

    monkeypatch.setattr(command_module, "_output_encodings", lambda: ("ascii",))
    monkeypatch.setattr(
        command_module.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args="fake", returncode=0, stdout=b"\xff", stderr=b""
        ),
    )
    lossy = RunCommandTool().run({"command": "fake"}, context(tmp_path))
    assert lossy.data["stdout"] == "\ufffd"
    assert "decode_warning" in lossy.data


@pytest.mark.skipif(os.name != "nt", reason="需要 Windows cmd.exe 的本机代码页行为")
def test_run_command_decodes_chinese_cmd_stdout_and_stderr(tmp_path):
    result = RunCommandTool().run(
        {"command": 'cmd /d /c "echo 目录输出 & echo 错误输出 1>&2 & exit /b 2"'},
        context(tmp_path),
    )
    assert result.ok is False
    assert result.error.code == "command_failed"
    assert "目录输出" in result.error.details["stdout"]
    assert "错误输出" in result.error.details["stderr"]
    assert "\ufffd" not in result.error.details["stdout"] + result.error.details["stderr"]
