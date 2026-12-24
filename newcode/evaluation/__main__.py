"""显式只读入口。不要回显非法参数和异常正文。"""
from pathlib import Path
import sqlite3
import sys
from time import monotonic

from newcode.trace.policy import load_binding
from newcode.trace.reader import _read, StoreError
from .contracts import canonical, identifier
from .evidence import read_current
from .rules import RULES, evaluate, compare


def command(args):
    if not args or args[0] not in ("show", "status", "compare"):
        return 2, {"state":"invalid_request"}
    action, *args = args
    key = None
    if action != "status":
        if not args or not identifier(args[0]):
            return 3, {"state":"not_visible"}
        key = args.pop(0)
    supported = {"status":(), "show":("--rules",), "compare":("--left","--right")}[action]
    options = dict(zip(args[::2], args[1::2]))
    if (len(options)*2 != len(args) or options.get("--origin") not in ("cli","web")
            or set(options) - {"--origin", *supported}
            or (action == "compare" and not set(supported) <= options.keys())):
        return 2, {"state":"invalid_request"}
    origin = options.pop("--origin")
    if any(v not in RULES for v in options.values()):
        return 2, {"state":"unsupported_rules"}
    root = Path.cwd()
    if action == "status":
        b = load_binding(root, domain=origin, reading=True)
        if b is None or not b.database.exists():
            return 3, {"state":"not_visible"}
        status = _read(b, "status", "")
        if load_binding(root, domain=origin, reading=True) != b:
            raise StoreError("stale")
        return 0, dict(state="ok", origin=origin, schema=status["schema"], rules=RULES,
                       visible=status["visible"], semantics="not_retained", max_streams=128)
    def inspect(bundle):
        if action == "compare":
            return compare(bundle, options["--left"], options["--right"])
        return evaluate(bundle, options.get("--rules","v1"))
    return 0, dict(state="ok", **read_current(root, origin, key, inspect))


def main():
    start = monotonic()
    try:
        code, data = command(sys.argv[1:])
        encoded = canonical(data)
        if len(encoded) > 1 << 20 or monotonic() - start > 2:
            raise StoreError("limit_exceeded")
    except StoreError as exc:
        state = str(exc)
        if state not in ("not_visible","busy","unsupported_version","corrupt","stale","limit_exceeded"):
            state = "unavailable"
        code, encoded = (3 if state == "not_visible" else 4), canonical({"state":state})
    except (sqlite3.DatabaseError, OSError):
        code, encoded = 4, canonical({"state":"unavailable"})
    except Exception:
        code, encoded = 5, canonical({"state":"evaluation_error"})
    print(encoded.decode("ascii"))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
