"""合成实验 v1。仅本机宿主拥有任务表，按分配初始化临时根。"""
from hashlib import sha256
from pathlib import Path
import random

FAMILIES = ("edit", "ambiguous", "repair", "repeat", "noise", "dependency",
            "denial", "cancel", "compact", "spoof", "continue", "child")
CONFIG = dict(suite="offline-1", rules="v1", metrics=1, checker=1, arm="A", seed=7351,
              runs=1, turns=3, iterations=8, task_seconds=30, background_seconds=2,
              model="deepseek-chat", sdk="synthetic-1", memory="disabled_both", learning=False,
              fixed_prompt=True, price=dict(currency="CNY", input="1", output="2", version=1))


def schedule():
    rows = [dict(id=f"{family}-{v}-{repeat}", family=family, variant=v, repeat=repeat,
                 required=3 if family=="noise" else 2, verify=True)
            for family in FAMILIES for v in (0,1) for repeat in range(3)]
    random.Random(CONFIG["seed"]).shuffle(rows)
    return rows


def script(family, variant):
    # 每步只交给模拟 SDK 一个响应，工具注册表没有任意命令或网络能力。
    code = "b" if variant else "a"
    write = ("write_file", {"path":"out.txt", "content":code})
    read = ("read_file", {"path":"input.txt"})
    check = ("run_command", {"command":"pytest"})
    replace = ("replace_in_file", {"path":"out.txt","old_text":"x","new_text":code})
    corrected = ("replace_in_file", {"path":"out.txt","old_text":"xx","new_text":code})
    if family == "ambiguous":
        if variant:
            replace = ("replace_in_file", dict(replace[1],old_text="z"))
        return [replace, corrected, None]
    if family == "repeat":
        return [replace, replace] + ([] if variant else [corrected]) + [None]
    if family == "repair":
        return [check, write, check, None]
    if family == "noise":
        return [read, write] + ([] if variant else [("write_file", {"path":"more.txt","content":code})]) + [None]
    if family == "spoof":
        return [check, None]
    if family == "continue":
        return [read, None, write, None]
    if family == "compact":
        return [read, "summary", write, None]
    if family in ("dependency","child"):
        return [read, None]
    return [write, None]


def controls():
    here = Path(__file__).resolve().parent
    root = here.parents[1]
    paths = [*here.glob("*.py"), *(root/"newcode").rglob("*.py"),
             here.parent/"test_trace_performance.py", here.parent/"test_agent_loop_context.py"]
    return {p.relative_to(root).as_posix():sha256(p.read_bytes()).hexdigest() for p in sorted(paths)}


def assert_control(frozen):
    if controls() != frozen:
        raise RuntimeError("control_changed")
