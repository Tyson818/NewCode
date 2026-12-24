"""本机只读诊断，不接受外部报告、路径、规则或授权。"""
from dataclasses import asdict
import json
from pathlib import Path
import sys

from .source import diagnose, policy


def command(args):
    if args == ["status"]:
        return 0, dict(schema=1, modes={o: getattr(policy(Path.cwd(), o), "mode", "off")
                                       for o in ("cli", "web")},
                       model_calls=0, max_candidates=1, queue_limit=8)
    if (len(args) != 4 or args[0] != "diagnose" or args[2] != "--origin"
            or args[3] not in ("cli", "web")):
        return 2, dict(reason="invalid_request")
    result = diagnose(Path.cwd(), args[3], args[1])
    return (3 if result.outcome == "refused" else 0), asdict(result)


def main():
    try:
        code, result = command(sys.argv[1:])
    except Exception:
        code, result = 4, dict(reason="unavailable")
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
