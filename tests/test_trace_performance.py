"""离线基准。传入 --archive 新目录可保留各轮计时、事件延迟及环境。"""
from contextlib import closing
import hashlib
from io import BytesIO
import json
import math
import os
from pathlib import Path
import platform
import sqlite3
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
MODES = ("base", "off", "on")
CASES = ("direct", "serial", "parallel")


def percentiles(samples):
    values = sorted(samples)
    return [round(values[math.ceil(len(values)*q)-1], 4) for q in (0.50, 0.95, 1)]


def test_nearest_rank():
    assert percentiles(range(1,201)) == [100,190,200]


def authorize(space):
    from newcode.teams.paths import _mkdir_private
    from newcode.trace.policy import load_binding, workspace_key
    # 测试策略只在空的一次性 HOME 中创建，禁止接管已有目录。
    root = Path.home()/".newcode"/"self-improvement"
    if Path.home().name != "home" or root.parent.exists() or space.name != "workspace":
        raise RuntimeError("isolated fixture required")
    for folder in (root.parent,root):
        _mkdir_private(folder)
    entry = dict(key=workspace_key(space), instance=uuid4().hex, epoch=1, origins=["cli"],
                 read_origins=["cli"], days=14, budget=100 << 20)
    path = root / "policy.json"
    with path.open("x") as file:
        json.dump(dict(version=1, trace_enabled=True, bindings=[entry]),file)
    path.chmod(0o600)
    return load_binding(space)


def fixture(space, case):
    from newcode.agent import AgentLoop
    from newcode.config import AppConfig
    from newcode.providers.deepseek import DeepSeekProvider
    from newcode.session import ChatSession
    from newcode.tools.registry import ToolRegistry
    from newcode.tools.types import ToolSpec, ToolResult, ToolContext
    requests, calls = [], []
    batches = iter({"direct":[0], "serial":[1,1,0], "parallel":[2,0]}[case])

    class Read:
        spec = ToolSpec("read_file","offline",{"type":"object"})

        def run(self, arguments, context):
            calls.append(arguments["path"])
            time.sleep(0.001)
            return ToolResult.success("read_file", {"text":"fixed"})

    def create(**params):
        requests.append(params)
        n = next(batches)
        tools = [dict(index=j, id=f"call-{len(requests)}-{j}",
                      function=dict(name="read_file",arguments=json.dumps({"path":f"{j}.txt"})))
                 for j in range(n)]
        delta = {"tool_calls":tools} if n else {"content":"done"}
        return iter([dict(choices=[dict(delta=delta,finish_reason="tool_calls" if n else "stop")]),
                     dict(choices=[],usage=dict(prompt_tokens=10,completion_tokens=2,total_tokens=12))])

    registry = ToolRegistry()
    registry.register(Read(), read_only=True)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    loop = AgentLoop(provider=DeepSeekProvider(AppConfig(model="deepseek-chat"),"offline",client),
                     registry=registry,session=ChatSession(),tool_context=ToolContext(space))
    return loop, requests, calls


def replay(space, case, recorder):
    loop, requests, calls = fixture(space, case)
    start = time.monotonic_ns()
    if recorder:
        with recorder.capture(loop.session) as turn:
            events = list(loop.run("offline", trace=turn))
    else:
        events = list(loop.run("offline"))
    elapsed = (time.monotonic_ns()-start)/1e6
    assert events[-1].content == "done" and len(calls) == (0 if case=="direct" else 2)
    assert len(requests) == {"direct":1,"serial":3,"parallel":2}[case]
    # Windows 的 repr 对反斜杠做转义，独立临时根也应得到可比较的业务摘要。
    normalized = repr((requests, events, loop.session.messages, sorted(calls))).replace(repr(str(space))[1:-1], "ROOT")
    return elapsed, hashlib.sha256(normalized.encode()).hexdigest()


class Visibility:
    """每轮结束即查询。计入轮询间隔，不把后续整个批次的业务耗时计入等待。"""

    def __init__(self, path):
        self.path = path
        self.db = None
        self.watermark = 0
        self.pending = set()

    def check(self, report, wait, delays):
        self.pending.update(e.event_id.hex for e in report.events)
        deadline = time.monotonic()+10
        while self.pending:
            if time.monotonic() >= deadline:
                raise RuntimeError("commit timeout")
            if self.path.exists():
                try:
                    if self.db is None:
                        self.db = sqlite3.connect(self.path.as_uri()+"?mode=ro", uri=True,timeout=0.02)
                    rows = self.db.execute("""SELECT rowid,event_id,monotonic_ns FROM events
                            WHERE rowid>? ORDER BY rowid LIMIT 256""",(self.watermark,)).fetchall()
                    now = time.monotonic_ns()
                    for self.watermark, key, created in rows:
                        self.pending.remove(key)
                        delays.append((now-created)/1e6)
                except sqlite3.OperationalError as exc:
                    if "locked" not in str(exc) and "no such table" not in str(exc):
                        raise
            if not wait:
                return
            if self.pending:
                time.sleep(0.005)


def measure(mode, count, *, raw=None):
    space = Path.cwd()
    rec = None
    if mode == "on":
        from newcode.trace import TraceRecorder
        from newcode.trace.writer import open_sink
        binding = authorize(space)
        port = open_sink(binding)
        rec = TraceRecorder(origin="cli", sink=port)
        observer = Visibility(binding.database)
    result = {}
    for case in CASES:
        samples, delays, fingerprints = [], [], set()
        warm_ms, warm_delays = [], []
        for i in range(-20, count):
            elapsed, signature = replay(space,case,rec)
            if i >= 0:
                fingerprints.add(signature)
                samples.append(elapsed)
            else:
                warm_ms.append(elapsed)
            if rec:
                report = rec.history[-1]
                observer.check(report, (i+1)%8==0 or i==count-1, delays if i>=0 else warm_delays)
        assert len(fingerprints)==1, (case,len(fingerprints))
        if raw is not None:
            raw[case] = dict(warm_ms=warm_ms, ms=samples, warm_delays=warm_delays, delays=delays)
        result[case] = dict(ms=percentiles(samples),signature=fingerprints.pop(), n=count,
                            delay=percentiles(delays) if delays else None,events=len(delays))
    if rec:
        observer.db.close()
        start = time.monotonic_ns()
        port.close()
        result["close_ms"] = (time.monotonic_ns()-start)/1e6
        result["health"] = rec.health()
        result["bytes"] = binding.database.stat().st_size
        with closing(sqlite3.connect(binding.database.as_uri()+"?mode=ro",uri=True)) as db:
            assert db.execute("SELECT count(*) FROM events").fetchone()[0]==result["health"]["committed"]==observer.watermark
            assert db.execute("SELECT count(*) FROM traces WHERE integrity='complete'").fetchone()[0]==3*(20+count)
            assert not db.execute("""SELECT 1 FROM traces t WHERE expected<>(
                                  SELECT count(*) FROM events e WHERE e.scope_id=t.scope_id
                                  AND e.trace_id=t.trace_id)""").fetchone()
    return result


def benchmark(count=200, *, archive_dir=None):
    if archive_dir is not None:
        archive_dir = Path(archive_dir).resolve()
        archive_dir.mkdir(parents=True, exist_ok=False)
        environment = dict(python=sys.version, platform=platform.platform(), cpu=os.cpu_count(),
                           sqlite=sqlite3.sqlite_version, clock=vars(time.get_clock_info("monotonic")),
                           hash_seed=0, base="0b4bc5a", warmup=20, count=count, cases=CASES,
                           script_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
        (archive_dir/"environment.json").write_text(json.dumps(environment), encoding="utf-8")
    with TemporaryDirectory() as tmp:
        base = Path(tmp)/"base"
        raw = subprocess.check_output(["git","-c","safe.directory="+ROOT.as_posix(),
                                       "archive","--format=zip","0b4bc5a","newcode"],cwd=ROOT)
        with ZipFile(BytesIO(raw)) as archive:
            archive.extractall(base)
        runs = {mode:[] for mode in MODES}
        for group in range(3):
            for mode in MODES[group:]+MODES[:group]:
                path = Path(tmp)/str(group)/mode
                space, home = Path(tmp)/"workspace", path/"home"
                space.mkdir(exist_ok=True)
                home.mkdir(parents=True)
                env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), PYTHONHASHSEED="0",
                           PYTHONPATH=str(base if mode=="base" else ROOT), PYTHONDONTWRITEBYTECODE="1")
                env.pop("DEEPSEEK_API_KEY", None)
                args = [sys.executable, "-B", str(Path(__file__).resolve()), mode, str(count)]
                if archive_dir is not None:
                    args.append(str(archive_dir / f"{group+1}-{mode}.json"))
                data = subprocess.check_output(args, cwd=space, env=env)
                report = json.loads(data)
                runs[mode].append(report)
                print(group,mode,json.dumps(report),flush=True)
        for case in CASES:
            assert len({item[case]["signature"] for group in runs.values() for item in group})==1
            base95,off,on = [median(item[case]["ms"][1] for item in runs[m]) for m in MODES]
            print(case,base95,off,on,off-base95,on-off,
                  off-base95<=max(1,0.02*base95),on-off<=max(5,0.05*off))
        return runs


if __name__=="__main__":
    if len(sys.argv) in (3, 4) and sys.argv[1] in MODES:
        raw = {} if len(sys.argv) == 4 else None
        report = measure(sys.argv[1], int(sys.argv[2]), raw=raw)
        if raw is not None:
            with open(sys.argv[3], "x", encoding="utf-8") as out:
                json.dump(dict(report=report, raw=raw), out)
        print(json.dumps(report))
    elif len(sys.argv)==3 and sys.argv[1]=="--archive":
        benchmark(archive_dir=sys.argv[2])
    else:
        benchmark()


def test_shared_shutdown_budget(tmp_path, monkeypatch):
    from threading import Event
    import tracemalloc
    from newcode.application import ApplicationService
    from newcode.session import ChatSession
    from newcode.trace.writer import Writer
    from test_trace_loop import capture_reply
    from test_trace_scope import authorize as grant

    b, = grant(tmp_path,monkeypatch,origins=["cli","web","webhook"])
    app = ApplicationService()
    started, resume = Event(),Event()
    original = Writer._write
    def blocked(self, port, batch):
        started.set()
        assert resume.wait(10)
        original(self,port,batch)
    monkeypatch.setattr(Writer,"_write",blocked)
    web = app.local_trace(b.workspace,domain="web")
    hook = app.local_trace(b.workspace,domain="webhook")
    from newcode.trace.flows import flow
    worker = web.sink.writer
    tracemalloc.start()
    try:
        capture_reply(b.workspace,web,ChatSession())
        assert started.wait(3)
        with flow("webhook",recorder=hook):
            pass
        start = time.monotonic_ns()
        app.close()
        ms = (time.monotonic_ns()-start)/1e6
        print("shared shutdown",ms,"ms, Python peak",tracemalloc.get_traced_memory()[1])
        assert ms <= 300
        assert web.health()["loss_unknown"] and hook.health()["loss_unknown"]
    finally:
        tracemalloc.stop()
        resume.set()
        worker.thread.join(5)
    assert not worker.thread.is_alive()
