import json
import os
from pathlib import Path
import subprocess
import sys

from test_evaluation_reader import seed


def invoke(b, code, *args):
    home = str(b.root.parent.parent)
    env = dict(os.environ, HOME=home, USERPROFILE=home, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    env.pop("DEEPSEEK_API_KEY", None)
    p = subprocess.run([sys.executable, "-B", "-m", "newcode.evaluation", *args],
                       cwd=b.workspace, env=env, capture_output=True, timeout=10)
    assert p.returncode == code and not p.stderr and b"SECRET" not in p.stdout, p.stderr
    return json.loads(p.stdout)


def test_offline(tmp_path, monkeypatch):
    b, key = seed(tmp_path, monkeypatch)
    before = {p:p.read_bytes() for p in b.database.parent.iterdir()}
    assert invoke(b, 0, "status", "--origin", "cli")["visible"] == {"complete":1}
    a = invoke(b, 0, "show", key, "--origin", "cli")
    assert a["task"]["verdict"] == "unknown"
    assert a == invoke(b, 0, "show", key, "--origin", "cli")
    assert invoke(b, 0, "compare", key, "--origin", "cli", "--left", "v1", "--right", "v2")["left"] == a["report_id"]
    assert invoke(b, 2, "SECRET")["state"] == "invalid_request"
    assert invoke(b, 3, "show", "SECRET")["state"] == "not_visible"
    assert before == {p:p.read_bytes() for p in b.database.parent.iterdir()}
    b.database.write_bytes(b"broken")
    assert invoke(b, 4, "show", key, "--origin", "cli")["state"] == "corrupt"


def test_no_replay_and_fixed_diagnostic(tmp_path, monkeypatch, capsys):
    import socket
    from newcode.agent import AgentLoop
    from newcode.providers.deepseek import DeepSeekProvider
    from newcode.permissions.manager import PermissionManager
    from newcode.tools.file_tools import WriteFileTool
    from newcode.trace.store import Store
    from newcode.persistence import SessionArchive
    from newcode.memory.service import MemoryService
    from newcode.evaluation import __main__ as cli
    b, key = seed(tmp_path, monkeypatch)
    count = []
    def forbidden(*args, **kwargs):
        count.append(1)
        raise AssertionError
    monkeypatch.chdir(b.workspace)
    for owner, method in ((socket, "create_connection"), (AgentLoop, "run"), (Store, "write"),
                          (DeepSeekProvider, "stream_chat"), (PermissionManager, "check"), (WriteFileTool,"run"),
                          (SessionArchive, "checkpoint"), (MemoryService, "submit")):
        monkeypatch.setattr(owner, method, forbidden)
    monkeypatch.setattr(sys, "argv", ["evaluation", "show", key, "--origin", "cli"])
    assert cli.main() == 0
    assert not count
    capsys.readouterr()
    def fail(*args):
        raise RuntimeError("SECRET")
    monkeypatch.setattr(cli, "evaluate", fail)
    assert cli.main() == 5
    assert capsys.readouterr().out.strip() == '{"state":"evaluation_error"}'
    assert not count
