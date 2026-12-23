"""仅允许本机固定查询，不初始化应用。"""
import json
from pathlib import Path
import sys


def main(args):
    if args not in (["status"], ["list"]) and not (len(args) == 2 and args[0] == "show"):
        print("python -m newcode.trace status | list | show <trace_id>")
        return 2
    try:
        from .reader import inspect
        result = inspect(Path.cwd(), *args)
        print(json.dumps(result, ensure_ascii=True, indent=2))
    except Exception:
        print('{"state":"unavailable"}')
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
