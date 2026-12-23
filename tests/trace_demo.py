"""一次性 CLI 演练。所有模型回复和工具参数固定，用户文字不拼入命令。"""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
QUESTIONS = ["请检查示例项目的失败测试，修复后再跑一遍", "继续核对刚才的修复", "拒绝写入", "取消调用"]


def demo(space, enabled, scripted):
    from newcode.cli import run_conversation
    from newcode.config import AppConfig
    from newcode.permissions.confirmer import CliPermissionConfirmer
    from newcode.providers.deepseek import DeepSeekProvider
    from newcode.session import ChatSession
    from newcode.tools.command_tool import RunCommandTool
    from newcode.tools.file_tools import ReplaceInFileTool, WriteFileTool, ReadFileTool
    from newcode.tools.registry import ToolRegistry
    from newcode.tools.types import ToolContext
    from newcode.trace import TaskLink, TraceRecorder
    from newcode.trace.writer import open_sink
    from test_trace_performance import authorize

    source = space/"sample.py"
    source.write_text("ANSWER = 3")
    (space/"test_sample.py").write_text(
        "import unittest, sample\nclass Case(unittest.TestCase):\n"
        "    def test_result(self): self.assertEqual(sample.ANSWER, 4)\n")
    binding = authorize(space) if enabled else None
    port = open_sink(binding) if enabled else None
    cancel = Event()
    inputs, requests, commands, confirms, reads = [], [], [], [], []
    test = ("run_command", dict(command="python -m unittest discover"))
    fix = ("replace_in_file", dict(path="sample.py",old_text="ANSWER = 3",new_text="ANSWER = 4"))
    denied = ("write_file", dict(path="denied.txt",content="forbidden"))
    actions = iter([test, fix, None, test, None, denied, None, ("read_file",dict(path="sample.py"))])

    class Host(TraceRecorder):
        def begin(self, session, **kwargs):
            if len(inputs)==2 and self.history and not kwargs.get("auxiliary"):
                kwargs["link"] = TaskLink("continue",self.history[-1].identity)
            return super().begin(session,**kwargs)

    class Command(RunCommandTool):
        def run(self, arguments, context):
            assert arguments == test[1]
            result = super().run(arguments, context)
            commands.append(result.ok)
            return result

    class CancelRead(ReadFileTool):
        def run(self, arguments, context):
            result = super().run(arguments,context)
            reads.append(result.ok)
            cancel.set()
            return result

    def create(**params):
        requests.append(1)
        action = next(actions)
        if action:
            name, arguments = action
            delta = dict(tool_calls=[dict(index=0,id="id"+str(len(requests)),
                         function=dict(name=name, arguments=json.dumps(arguments)))])
        else:
            delta = dict(content="本轮演练结束")
        return iter([dict(choices=[dict(delta=delta,finish_reason="tool_calls" if action else "stop")]),
                     dict(choices=[],usage=dict(prompt_tokens=10,completion_tokens=2,total_tokens=12))])

    def ask(prompt):
        if len(inputs) == len(QUESTIONS):
            return "/exit"
        target = QUESTIONS[len(inputs)]
        if not scripted:
            print("请输入",target)
            if input(prompt) != target:
                return "/exit"
        print(target)
        inputs.append(target)
        return target

    def confirm(prompt):
        answer = ("n" if len(inputs)==3 else "o") if scripted else input(prompt)
        confirms.append(answer)
        return answer

    registry = ToolRegistry()
    for tool in (Command(), ReplaceInFileTool(), WriteFileTool(), CancelRead()):
        registry.register(tool)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    provider = DeepSeekProvider(AppConfig(model="deepseek-chat"),"offline",client)
    try:
        code = run_conversation(provider,ChatSession(),registry=registry,tool_context=ToolContext(space),
                trace_recorder=Host(origin="cli",sink=port) if port else None, input_func=ask,
                permission_confirmer=CliPermissionConfirmer(input_func=confirm),
                cancel_flag_provider=lambda: cancel, agent_user_home=Path.home())
    finally:
        if port:
            port.close()
            # 单独等待测试进程中的守护线程退出，避免在临时目录回收时仍有句柄。
            port.writer.thread.join(5)
            assert not port.writer.thread.is_alive()
    facts = dict(requests=len(requests), commands=commands, confirms=confirms, reads=reads,
                 denied=(space/"denied.txt").exists(), fixed=source.read_text()=="ANSWER = 4", code=code)
    print("FACTS",json.dumps(facts))
    if not binding:
        assert not list(Path.home().rglob("trace*.sqlite3"))
        return
    with closing(sqlite3.connect(binding.database.as_uri()+"?mode=ro",uri=True)) as db:
        rows = db.execute("SELECT trace_id,task_id,outcome,integrity FROM traces ORDER BY opened_ns").fetchall()
        print("DB",json.dumps(rows))
    if scripted:
        def query(*args):
            raw = subprocess.check_output([sys.executable,"-B","-m","newcode.trace",*args],cwd=space)
            assert b"ANSWER" not in raw and b"forbidden" not in raw
            print("QUERY",json.dumps(json.loads(raw)))
        query("status")
        query("list")
        for row in rows:
            query("show",row[0])
    else:
        print("另一个终端使用同一解释器，设置 HOME、USERPROFILE 为",Path.home())
        print("设置 PYTHONPATH 为",ROOT,"并进入",space)
        print("python -m newcode.trace status")
        print("python -m newcode.trace list")
        if rows:
            print("python -m newcode.trace show",rows[0][0])
        input("按回车清理临时环境")


if __name__=="__main__":
    sys.path.insert(0,str(ROOT))
    original = Path.cwd()
    with TemporaryDirectory() as tmp:
        space, home = Path(tmp)/"workspace", Path(tmp)/"home"
        space.mkdir()
        home.mkdir()
        os.environ.update(HOME=str(home),USERPROFILE=str(home),PYTHONPATH=str(ROOT),
                          PYTHONDONTWRITEBYTECODE="1",PATH=str(Path(sys.executable).parent)+os.pathsep+os.environ["PATH"])
        os.environ.pop("DEEPSEEK_API_KEY",None)
        os.chdir(space)
        try:
            demo(space, "--off" not in sys.argv, "--scripted" in sys.argv)
        finally:
            os.chdir(original)
