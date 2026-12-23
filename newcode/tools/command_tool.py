from __future__ import annotations

import locale
import os
import subprocess
from newcode.trace import evidence

from newcode.worktrees.command_sandbox import reject_unisolated_command

from .types import (
    JsonObject,
    ToolContext,
    ToolFailure,
    ToolResult,
    ToolSpec,
    optional_positive_number,
    require_string,
)


def _shell_label(*, platform_name: str | None = None, comspec: str | None = None) -> str:
    """报告 subprocess 的默认 shell 来源，不把父终端误当成子进程 shell。"""

    platform_name = os.name if platform_name is None else platform_name
    comspec = os.environ.get("COMSPEC") if comspec is None else comspec
    if platform_name == "nt":
        executable = (comspec or "cmd.exe").replace("\\", "/").rsplit("/", 1)[-1]
        return f"Windows shell=True 使用 COMSPEC（当前为 {executable}），并非继承启动 NewCode 的交互终端。"
    return "shell=True 使用当前平台的默认非交互 shell。"


def _output_encodings() -> tuple[str, ...]:
    """列出子进程输出的保守解码候选，优先 UTF-8，再尝试当前系统代码页。"""
    candidates = ["utf-8"]
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            for code_page in (kernel32.GetConsoleOutputCP(), kernel32.GetOEMCP()):
                if code_page:
                    candidates.append(f"cp{code_page}")
        except (AttributeError, OSError):
            pass
        # 一旦取得 Windows 输出代码页，不再用可能不同的 Python locale 覆盖它。
        if len(candidates) > 1:
            return tuple(dict.fromkeys(candidates))
    preferred = locale.getpreferredencoding(False)
    if preferred:
        candidates.append(preferred)
    return tuple(dict.fromkeys(candidates))


def _decode_output(value: bytes | str | None) -> tuple[str, bool]:
    """返回解码文本及是否使用了有损替换。"""
    if value is None:
        return "", False
    if isinstance(value, str):
        return value, False
    encodings = _output_encodings()
    for encoding in encodings:
        try:
            return value.decode(encoding, errors="strict"), False
        except (UnicodeDecodeError, LookupError):
            continue
    # 编码无法可靠判定时保留可读输出，并显式标记损失；不静默吞掉乱码事实。
    fallback = next(
        (encoding for encoding in encodings if encoding.lower().replace("_", "-") not in {"utf-8", "utf8"}),
        "utf-8",
    )
    try:
        return value.decode(fallback, errors="replace"), True
    except LookupError:
        return value.decode("utf-8", errors="replace"), True


class RunCommandTool:
    @property
    def spec(self) -> ToolSpec:
        shell_label = _shell_label()
        shell_instructions = (
            "Windows 下 cmd.exe 原生命令可直接使用 dir；PowerShell 专属语法不得直接交给 cmd.exe。"
            "确需 PowerShell 时显式调用 powershell.exe -NoLogo -NoProfile -NonInteractive -Command \"...\"。"
            if os.name == "nt"
            else "不要假设 shell 语法可跨平台；需要 PowerShell 时必须显式调用 powershell.exe。"
        )
        return ToolSpec(
            name="run_command",
            description=(
                "在工作区根目录执行非交互式本地命令，返回退出码、标准输出和标准错误。"
                f"{shell_label} {shell_instructions}"
                "不要默认使用 ls；Unix/Linux 命令语法不保证适用。"
                "不要把该命令解释为权限预先批准；它仍经过相同 Permission 检查。"
                "如果只是列文件或查找文件，优先使用 find_files 工具，而不是 shell 命令。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": (
                            f"要执行的命令。{shell_label}"
                            f"{shell_instructions}"
                        ),
                    },
                    "timeout_seconds": {"type": "number", "description": "命令超时时间，单位秒"},
                },
                "required": ["command"],
                "additionalProperties": False,
            },
        )

    def run(self, arguments: JsonObject, context: ToolContext) -> ToolResult:
        try:
            command = require_string(arguments, "command")
            timeout = optional_positive_number(
                arguments,
                "timeout_seconds",
                context.command_timeout_seconds,
            )
        except ToolFailure as exc:
            evidence.command("not_started")
            return ToolResult.failure(self.spec.name, exc.code, exc.message, exc.details)
        if context.worktree_task_id is not None:
            # cwd/参数过滤不构成进程级文件系统隔离；没有已验证 backend 就绝不启动。
            evidence.command("not_started", command)
            return reject_unisolated_command(self.spec.name)
        try:
            evidence.command("attempt", command)
            completed = subprocess.run(
                command,
                cwd=context.cwd,
                capture_output=True,
                shell=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            evidence.command("timeout", command)
            stdout, stdout_lossy = _decode_output(exc.stdout)
            stderr, stderr_lossy = _decode_output(exc.stderr)
            details = {
                "command": command,
                "timeout_seconds": timeout,
                "stdout": stdout,
                "stderr": stderr,
            }
            if stdout_lossy or stderr_lossy:
                details["decode_warning"] = "部分命令输出无法按已知编码解码，已使用替换字符显示"
            return ToolResult.failure(
                self.spec.name,
                "timeout",
                "命令执行超时",
                details,
            )

        except OSError:
            evidence.command("launch_failed", command)
            raise
        stdout, stdout_lossy = _decode_output(completed.stdout)
        stderr, stderr_lossy = _decode_output(completed.stderr)

        evidence.command("returned", command, completed, stdout, stderr, stdout_lossy or stderr_lossy)
        data = {
            "command": command,
            "exit_code": completed.returncode,
            "stdout": stdout,
            "stderr": stderr,
        }
        if stdout_lossy or stderr_lossy:
            data["decode_warning"] = "部分命令输出无法按已知编码解码，已使用替换字符显示"
        if completed.returncode != 0:
            return ToolResult.failure(
                self.spec.name,
                "command_failed",
                "命令返回非零退出码",
                data,
            )
        return ToolResult.success(self.spec.name, data)
