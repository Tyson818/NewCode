"""只使用已授权操作的内存参数，不打开文件，不探测 Git。"""
import hmac
import re
import secrets

from .usage import current
from .recorder import emit_call, observe


def _summary(ref, path, root, before, after):
    owner = ref.turn._owner
    with owner._lock:
        if not hasattr(owner, "_alias_key"):
            owner._alias_key = secrets.token_bytes(32)
        key = hmac.digest(owner._alias_key, ref.turn.identity.run_id.bytes, "sha256")
    relative = path.relative_to(root).as_posix()
    if (len(relative) > 512 or re.search(r"(?i)secret|passwd|password|token|credential|private|key|(?:^|/)\.", relative)
            or path.suffix.lower() not in {".py",".js",".ts",".md",".txt",".css",".html",".go",".rs"}):
        return {"omission":"restricted"}

    def digest(text):
        return hmac.digest(key, text.encode("utf8"), "sha256")[:16].hex()
    result = dict(target=digest(relative), representation="logical_utf8", digest="run_hmac_sha256_128",
                  size="empty" if not after else "small" if len(after)<=1024 else
                  "medium" if len(after)<=32768 else "large")
    if before is None:
        result["before_missing"] = "blind_write"
    else:
        result["replacements"] = 1
    for name, value in (("before", before), ("after", after)):
        if value is None:
            continue
        if len(value)>32768:
            result[name+"_missing"] = "oversize"
        elif re.search(r"(?i)authorization|private key|password|token|secret|api[_ -]?key|sk-",value):
            result[name+"_missing"] = "restricted"
        else:
            result[name] = digest(value)
            result[name + "_lines"] = value.count("\n") + int(bool(value) and not value.endswith("\n"))
    return result


def write(path, root, after, before=None):
    turn, _, ref = current()
    if not ref:
        return path.write_text(after, encoding="utf-8")
    info = observe(turn, _summary, ref, path, root, before, after) or {}
    values = dict(operation="replace" if before is not None else "write", **info)
    emit_call(ref, "file.write", state="attempt", **values)
    try:
        result = path.write_text(after, encoding="utf-8")
    except BaseException:
        emit_call(ref, "file.write", state="possible_partial", **values)
        raise
    emit_call(ref, "file.write", state="direct_tool", **values)
    return result


def snapshot(turn, iteration, index, *, baseline, change, source, reference, exclusive=False,
             complete=False):
    """宿主已有的受控快照，不能由工具参数、输出或模型自行登记。"""
    from .recorder import emit
    def extract():
        from uuid import UUID
        if type(reference) is not UUID:
            raise ValueError
        attribution = source
        if source == "command_isolated" and (exclusive is not True or complete is not True):
            attribution = "unknown"
        return dict(iteration=iteration, index=index, baseline=baseline, change=change,
                    attribution=attribution, snapshot=reference.hex)
    emit(turn, "snapshot", extract)


def family(command):
    if type(command) is str and len(command) <= 256:
        if re.fullmatch(r"(?:python -m )?pytest(?: (?:-q|-v|--quiet|--verbose))*", command):
            return "pytest"
        if re.fullmatch(r"python -m unittest(?: discover)?(?: -[qv])?", command):
            return "unittest"
    return "other"


def summary(command, code, stdout, stderr, lossy=False):
    kind = family(command)
    result = {"family": kind, "verification": "unknown", "source": "external_output", "parser": 1}
    if kind == "other" or lossy or len(stdout)>4096 or len(stderr)>4096:
        return dict(result, reason="unrecognized" if kind=="other" else "lossy" if lossy else "truncated")
    result["reason"] = "ambiguous"
    if kind == "pytest":
        text = stdout.strip()
        if stderr.strip() or not text:
            return result
        if re.search(r"(?im)^=*[ ]*(?:no tests ran|collected 0 items)", text):
            return dict(result, reason="empty_suite")
        if "ERROR collecting" in text:
            return dict(result, reason="collection_error")
        lines = [line.strip("= ") for line in text.splitlines()]
        pat = r"(\d{1,9} (?:passed|failed|skipped|errors?|xfailed|xpassed)(?:, \d{1,9} (?:passed|failed|skipped|errors?|xfailed|xpassed)){0,5}) in \d+(?:\.\d+)?s"
        match = re.fullmatch(pat, lines[-1])
        if not match or any(re.fullmatch(pat, x) for x in lines[:-1]):
            return result
        for count, name in re.findall(r"(\d+) ([a-z]+)", match[1]):
            name = "errors" if name == "error" else name
            if name in result:
                return {"family":kind,"verification":"unknown","source":"external_output","parser":1,"reason":"ambiguous"}
            result[name] = int(count)
    else:
        if stdout.strip() and stderr.strip():
            return result
        text = (stdout or stderr).strip()
        match = re.search(r"(?m)^Ran (\d{1,9}) tests? in [\d.]+s\s+(OK|FAILED)(?: \(([^()\n]+)\))?\Z", text)
        if not match or text.count("Ran ") != 1:
            return result
        result["ran"] = int(match[1])
        if not result["ran"]:
            return dict(result, reason="empty_suite")
        for pair in match[3].split(", ") if match[3] else ():
            if not re.fullmatch(r"(?:failures|errors|skipped)=\d{1,9}", pair):
                return result
            key, count = pair.split("=")
            key = "failed" if key == "failures" else key
            if key in result:
                return result
            result[key] = int(count)
        if sum(result.get(k, 0) for k in ("failed", "errors", "skipped")) > result["ran"]:
            return result
        if match[2] == "FAILED" and not (result.get("failed") or result.get("errors")):
            return result
        if match[2] == "OK":
            if result.get("failed") or result.get("errors") or result.get("skipped",0)>result["ran"]:
                return result
            result["passed"] = result["ran"] - result.get("skipped",0)
    failed = result.get("failed") or result.get("errors")
    if failed and code == 1:
        result.update(verification="reported_fail", reason="summary")
    elif not failed and code == 0:
        if result.get("passed"):
            result.update(verification="reported_pass", reason="summary")
        elif result.get("skipped") and not result.get("xfailed") and not result.get("xpassed"):
            result.update(verification="skipped_only", reason="summary")
    return result


def command(state, cmd=None, completed=None, stdout="", stderr="", lossy=False):
    _, _, ref = current()
    if ref:
        def extract():
            if completed is None:
                return {"family": family(cmd)}
            return dict(exit_code=completed.returncode,
                        **summary(cmd, completed.returncode, stdout, stderr, lossy))
        emit_call(ref, "command", extract, state=state)
