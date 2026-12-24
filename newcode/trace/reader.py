"""本机只读投影。数据库内容仍视作不可信输入。"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from time import monotonic
import json
import os
from pathlib import Path
import re
import sqlite3
from time import time_ns
from uuid import UUID

from . import usage
from .policy import load_binding, _unique
from .privacy import validate, constraints
from .store import DAY, StoreError, _check_schema
from .types import TraceEvent, Identity
from .validation import valid_execution

_ID = re.compile("[a-f0-9]{32}")
_VISIBLE = " FROM traces t WHERE t.opened_ns>? AND t.expires_ns>? "
_ORDER = " ORDER BY t.opened_ns DESC,t.trace_id DESC LIMIT 20"
# 只在同一读事务的可见窗口内解析必需关系。写入后的逻辑到期无需等待下一笔清理。
_WINDOW = """WITH visible AS (
    SELECT t.*, CASE WHEN t.integrity='complete' AND EXISTS (
        SELECT 1 FROM links l WHERE l.scope_id=t.scope_id AND l.trace_id=t.trace_id
        AND NOT EXISTS (SELECT 1 FROM traces c WHERE c.scope_id=l.scope_id AND c.trace_id=l.child
            AND c.integrity='complete' AND c.opened_ns>?1 AND c.expires_ns>?2)
    ) THEN 'partial' ELSE t.integrity END AS effective
    FROM traces t WHERE t.opened_ns>?1 AND t.expires_ns>?2
) """
# 旧流无角色时，只有完整且没有子流关系的 Agent 输入可以回溯认定为前台。
_FOREGROUND = """AND EXISTS (SELECT 1 FROM events e WHERE e.trace_id=t.trace_id
    AND e.scope_id=t.scope_id AND e.seq=1 AND e.kind='trace.open'
    AND (json_extract(e.payload,'$.role')='foreground' OR (e.payload='{}' AND t.integrity='complete')))
    AND EXISTS (SELECT 1 FROM events e WHERE e.trace_id=t.trace_id
    AND e.scope_id=t.scope_id AND e.kind='input.accepted')
    AND NOT EXISTS (SELECT 1 FROM events e WHERE e.trace_id=t.trace_id
    AND e.scope_id=t.scope_id AND e.kind='relation')"""


def _id(value):
    if not _ID.fullmatch(value):
        raise ValueError
    return value


def _number(value):
    if type(value) is not int or value < 0:
        raise ValueError
    return value


def _events(db, key):
    events = []
    for row in db.execute("""SELECT * FROM events WHERE scope_id=? AND trace_id=?
                             ORDER BY seq LIMIT 4096""", key):
        fields = validate(row["kind"], json.loads(row["payload"], object_pairs_hook=_unique))
        events.append(TraceEvent(UUID(hex=_id(row["event_id"])), UUID(hex=key[1]),
                                 _number(row["seq"]), row["kind"], _number(row["monotonic_ns"]),
                                 _number(row["utc_ns"]), fields))
    return events


def _task_times(db, scope, task, bounds):
    # scope_id 在进程内创建，显式续接不会跨 scope。这里只算可见前台窗口。
    turns = db.execute(_WINDOW + """SELECT t.trace_id, t.effective, e.kind, e.monotonic_ns
            FROM visible t JOIN events e USING(scope_id,trace_id)
            WHERE t.scope_id=? AND t.task_id=? """ + _FOREGROUND + """
            AND e.kind IN ('input.accepted','agent.terminal')
            ORDER BY t.trace_id,e.seq LIMIT 257""", (*bounds, scope, task)).fetchall()
    if not turns or len(turns)>256 or len(turns)%2:
        return None
    spans = []
    for left, right in zip(turns[::2],turns[1::2]):
        if (left[0]!=right[0] or left[1]!="complete" or left[2]!="input.accepted"
                or right[2]!="agent.terminal" or _number(right[3])<_number(left[3])):
            return None
        spans.append((left[3],right[3]))
    active = usage.durations(spans)
    window = max(end for _,end in spans)-min(start for start,_ in spans)
    return dict(observed_ns=window, between_ns=window-active["union_ns"], **active)


def _integrity(row, events):
    integrity = row["integrity"]
    if integrity not in ("complete", "open", "partial", "damaged"):
        raise ValueError
    terminals = [e.fields["reason"] for e in events if e.kind == "agent.terminal"]
    outcome = terminals[0] if len(terminals) == 1 else None
    if (len(events) != row["received"] or len(terminals) > 1 or
            (integrity == "complete" and (
                len(events) < 4 or events[0].kind != "trace.open"
                or events[1].kind not in ("input.accepted", "flow.begin")
                or events[-1].kind != "trace.seal" or row["outcome"] != outcome
                or row["expected"] != len(events) or row["lost"] != 0 or row["missing"] != 0
                or row["capture"] != "complete"
                or events[-1].fields["expected"] != len(events) or events[-1].fields["lost"] != 0
                or any(e.seq != n for n, e in enumerate(events, 1))
                or not valid_execution(events[2:-1], events[1].kind == "flow.begin")))):
        integrity = "damaged"
    if integrity == "complete":
        integrity = row["effective"]
    return integrity, outcome


def _entry(db, row, domain, bounds, detail):
    key = _id(row["scope_id"]), _id(row["trace_id"])
    events = _events(db, key)
    integrity, outcome = _integrity(row, events)
    result = dict(trace_id=key[1], origin=domain, opened_ns=_number(row["opened_ns"]),
                  integrity=integrity, outcome=outcome, usage=usage.totals(events),
                  conflicts=sum(e.fields.get("quality") == "conflict" for e in events))
    result["duration_ns"] = next((v["union_ns"] for k,v in usage.intervals(events).items()
                                  if k in ("agent.terminal","flow.end")), None)
    result["sdk_coverage"] = "observed" if result["usage"]["requests"] else "no_observed_request"
    if not detail:
        return result
    related = db.execute("SELECT trace_id" + _VISIBLE +
                         " AND scope_id=? AND task_id=? " + _ORDER,
                         (*bounds, key[0], row["task_id"]))
    turns = [_id(v[0]) for v in related]
    # 不解引用域外或到期的父流。只把同域双向匹配的分派票据当作关联。
    links = {e.fields["link"] for e in events if e.kind == "dispatch"}
    children, resolved = [], set()
    if links:
        for trace, payload, state in db.execute(_WINDOW + """SELECT t.trace_id,e.payload,t.effective
                FROM events e JOIN visible t USING(scope_id,trace_id)
                WHERE e.kind='relation'
                ORDER BY t.opened_ns DESC,t.trace_id DESC""", bounds):
            rel = validate("relation", json.loads(payload, object_pairs_hook=_unique))
            if rel["parent"] == key[1] and rel["link"] in links:
                if len(children) < 20:
                    children.append(_id(trace))
                if state == "complete":
                    resolved.add(rel["link"])
    timeline = []
    for e in events[:128]:
        values = dict(e.fields)
        if e.kind == "relation":
            parent = values.pop("parent")
            if db.execute("SELECT 1" + _VISIBLE + " AND t.trace_id=?", (*bounds, parent)).fetchone():
                values["parent"] = parent
        timeline.append(dict(seq=e.seq, kind=e.kind, utc_ns=e.utc_ns, **values))
    result["task_times"] = _task_times(db, key[0], row["task_id"], bounds)
    result["capture_before_seal_ns"] = next((e.fields.get("capture_ns") for e in events
                                             if e.kind=="trace.seal"), None)
    result["unresolved_dispatches"] = len(links-resolved)
    result["flow_outcome"] = next((e.fields["state"] for e in events if e.kind=="flow.end"), None)
    result["coverage"] = dict(input_semantics="not_retained", independent_verification="unknown")
    result["permissions"] = {
        "policy_deny":sum(e.kind=="permission.decision" and e.fields["decision"]=="deny"
                          and e.fields["layer"] != "hitl_confirmation" for e in events),
        "user_deny":sum(e.kind=="confirmation.end" and e.fields["cause"]=="user_denied" for e in events),
        "confirmations":sum(e.kind=="confirmation.begin" for e in events),
    }
    result.update(task_id=_id(row["task_id"]), run_id=_id(row["run_id"]),
                  turn_id=_id(row["turn_id"]), goal_rev=_number(row["goal_rev"]),
                  related_latest=turns, children_latest=children, task_quality="not_evaluated",
                  task_coverage="unknown", times=usage.intervals(events),
                  observed_tool_entries=sum(e.kind == "tool.enter" for e in events),
                  events=timeline, truncated=len(events) > len(timeline))
    for name in ("lost","expected","missing"):
        result[name] = None if row[name] is None else _number(row[name])
    return result


@dataclass(frozen=True)
class TraceSlice:
    identity: Identity
    events: tuple[TraceEvent, ...]
    integrity: str
    required: tuple[str, ...]
    foreground: bool


@dataclass(frozen=True)
class TaskSnapshot:
    instance: str
    epoch: int
    streams: tuple[TraceSlice, ...]
    file_id: tuple[int, int]


def _task_snapshot(db, binding, trace_id, bounds):
    # 不经展示层。按同一可见窗口读取根任务及直接的辅助执行。
    sql = _WINDOW + "SELECT t.* FROM visible t WHERE "
    anchors = db.execute(sql + "t.trace_id=? LIMIT 2", (*bounds, trace_id)).fetchall()
    if len(anchors) != 1:
        raise StoreError("not_visible")
    anchor = anchors[0]
    streams = []
    remaining = 8 << 20
    count = 0

    def read(row, foreground, *, dependency=False):
        nonlocal remaining, count
        if len(streams) >= 128:
            raise StoreError("limit_exceeded")
        key = _id(row["scope_id"]), _id(row["trace_id"])
        names = ("session_ref", "task_id", "run_id", "turn_id")
        session, task, run, turn = (UUID(hex=_id(row[n])) for n in names)
        raw = json.loads(row["constraints_json"])
        if (type(raw) is not list or constraints(tuple(raw)) != tuple(raw)
                or row["constraint_coverage"] not in ("host_supplied", "omitted", "unavailable")
                or row["boundary"] not in ("new", "unlinked", "continue", "retry", "amend")
                or row["temporary"] not in (0, 1) or not _number(row["generation"])
                or not _number(row["goal_rev"])):
            raise ValueError
        identity = Identity(UUID(hex=key[0]), binding.domain, session, row["generation"],
                            task, run, row["goal_rev"], turn, UUID(hex=key[1]),
                            row["boundary"], tuple(raw), row["constraint_coverage"], bool(row["temporary"]))
        events = []
        required = ()
        for e in db.execute("SELECT * FROM events WHERE scope_id=? AND trace_id=? ORDER BY seq", key):
            count += 1
            remaining -= len(e["payload"].encode()) + len(e["required"]) + 160
            if count > 16384 or remaining < 0 or len(events) >= 4096:
                raise StoreError("limit_exceeded")
            if e["event_version"] != 1 or e["policy_version"] != 1:
                raise StoreError("unsupported_version")
            fields = validate(e["kind"], json.loads(e["payload"], object_pairs_hook=_unique))
            if e["kind"] == "trace.seal":
                req = json.loads(e["required"])
                if (type(req) is not list or len(req) > 16 or len(set(req)) != len(req)
                        or row["capture"] != e["capture"]):
                    raise ValueError
                required = tuple(sorted(_id(x) for x in req))
            elif e["required"] != "[]" or e["capture"] is not None:
                raise ValueError
            events.append(TraceEvent(UUID(hex=_id(e["event_id"])), identity.trace_id,
                                     _number(e["seq"]), e["kind"], _number(e["monotonic_ns"]),
                                     _number(e["utc_ns"]), fields))
        links = tuple(v[0] for v in db.execute(
            "SELECT child FROM links WHERE scope_id=? AND trace_id=? ORDER BY child LIMIT 17", key))
        state, _ = _integrity(row, events)
        if links != required or state == "damaged" or (state == "complete" and row["local_state"] != state):
            raise StoreError("corrupt")
        if dependency:
            if state != "complete" or required:
                raise StoreError("corrupt")
            return
        if (not events or events[0].kind != "trace.open" or len(events) < 2
                or events[0].seq != 1 or events[1].seq != 2):
            raise StoreError("not_visible")
        role = events[0].fields.get("role")
        related = any(e.kind == "relation" for e in events)
        if foreground:
            if (related or events[1].kind != "input.accepted" or role == "auxiliary"
                    or (not role and state != "complete")):
                raise StoreError("not_visible")
        elif role == "foreground":
            raise ValueError
        streams.append(TraceSlice(identity, tuple(events), state, required, foreground))

    for row in db.execute(sql + """t.scope_id=? AND t.task_id=?
                            ORDER BY t.opened_ns,t.trace_id LIMIT 129""",
                          (*bounds, anchor["scope_id"], anchor["task_id"])):
        if any(row[k] != anchor[k] for k in ("session_ref", "generation", "temporary")):
            raise StoreError("corrupt")
        read(row, True)
    parents = {s.identity.trace_id.hex for s in streams}
    # links 与跨 scope 的分派不同。即使表中的状态未变，也重验必需叶子的事件。
    checked = set()
    for stream in streams:
        if stream.integrity != "complete":
            continue
        for child in stream.required:
            key = stream.identity.scope_id.hex, child
            if key in checked:
                continue
            checked.add(key)
            if len(checked) + len(streams) > 128:
                raise StoreError("limit_exceeded")
            leaf = db.execute(sql + "t.scope_id=? AND t.trace_id=?", (*bounds, *key)).fetchone()
            if leaf is None:
                raise StoreError("stale")
            read(leaf, False, dependency=True)
    # 只有票据和父标识匹配才能关联。缺失或失效的必需链接只降低完整性。
    if any(e.kind == "dispatch" for s in streams for e in s.events):
        for row in db.execute(sql + """EXISTS (SELECT 1 FROM events e WHERE e.scope_id=t.scope_id
                AND e.trace_id=t.trace_id AND e.kind='relation'
                AND json_extract(e.payload,'$.parent') IN (""" + ",".join("?" for _ in parents)
                              + ")) ORDER BY t.trace_id LIMIT 129", (*bounds, *sorted(parents))):
            read(row, False)
    if len({s.identity.trace_id for s in streams}) != len(streams):
        raise StoreError("corrupt")
    return tuple(streams)


def read_task(workspace: Path, origin: str, trace_id: str) -> TaskSnapshot:
    if origin not in ("cli", "web") or not _ID.fullmatch(trace_id):
        raise StoreError("not_visible")
    try:
        binding = load_binding(workspace, domain=origin, reading=True)
        if binding is None or not binding.database.exists():
            raise StoreError("not_visible")
        streams, file_id = _read(binding, "task", trace_id)
        if binding != load_binding(workspace, domain=origin, reading=True):
            raise StoreError("stale")
        return TaskSnapshot(binding.instance.hex, binding.epoch, streams, file_id)
    except StoreError:
        raise
    except sqlite3.OperationalError as exc:
        code = "limit_exceeded" if "interrupt" in str(exc) else "busy" if "locked" in str(exc) else "unavailable"
        raise StoreError(code) from None
    except (sqlite3.DatabaseError, ValueError, KeyError, TypeError, RecursionError):
        raise StoreError("corrupt") from None
    except Exception:
        raise StoreError("unavailable") from None


def _query(db, binding, action, trace_id):
    observed, cutoff = db.execute("SELECT observed_ns,cutoff_ns FROM meta").fetchone()
    now = time_ns()
    bounds = max(_number(cutoff), now-binding.days*DAY), max(now, _number(observed))
    if action == "task":
        return _task_snapshot(db, binding, trace_id, bounds)
    if action == "status":
        counts = dict(db.execute(_WINDOW + "SELECT effective,count(*) FROM visible GROUP BY effective", bounds))
        if not counts.keys() <= {"open","partial","complete","damaged"}:
            raise ValueError
        auxiliary = db.execute("SELECT t.trace_id" + _VISIBLE + """AND EXISTS (
            SELECT 1 FROM events e WHERE e.scope_id=t.scope_id AND e.trace_id=t.trace_id
            AND e.kind='flow.begin')""" + _ORDER, bounds)
        return dict(state="ok", schema=1, days=binding.days, last_write_clock_ns=observed,
                    auxiliary_latest=[_id(item[0]) for item in auxiliary],
                    visible=counts, process_loss="unknown")
    if action == "list":
        rows = db.execute(_WINDOW + "SELECT t.* FROM visible t WHERE 1 " + _FOREGROUND + _ORDER, bounds)
    else:
        rows = db.execute(_WINDOW + "SELECT * FROM visible WHERE trace_id=? LIMIT 2", (*bounds, trace_id))
    return [_entry(db, row, binding.domain, bounds, action == "show") for row in rows]


def _read(binding, action, trace_id):
    path = binding.database
    if not path.exists():
        return {"state": "no_database"}
    directory = binding.check()
    if path.stat().st_size > 100 << 20:
        raise StoreError("corrupt")
    before = path.stat()
    # 先排除 WAL 格式，避免 SQLite 在读取时初始化共享内存。
    with path.open("rb") as src:
        header = src.read(20)
    if header[:16] != b"SQLite format 3\0" or header[18:] != b"\1\1":
        raise StoreError("corrupt")
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=0.05)) as db:
        if action == "task":
            deadline = monotonic() + 0.25
            db.set_progress_handler(lambda: int(monotonic() > deadline), 1000)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("BEGIN")
        _check_schema(db, binding)
        db.row_factory = sqlite3.Row
        try:
            result = _query(db, binding, action, trace_id)
        except (ValueError, TypeError, KeyError, IndexError, RecursionError):
            raise StoreError("corrupt") from None
    if directory != binding.check() or not os.path.samestat(before, path.stat()):
        raise ValueError
    if action == "task":
        if monotonic() > deadline:
            raise StoreError("limit_exceeded")
        return result, (before.st_dev, before.st_ino)
    return result


def inspect(workspace: Path, action, trace_id=""):
    if action not in ("status", "show", "list"):
        return {"state": "not_visible"}
    if action == "show" and not _ID.fullmatch(trace_id):
        return {"state": "not_visible"}
    domains, rows = {}, []
    for domain in ("cli", "web", "webhook"):
        try:
            binding = load_binding(workspace, domain=domain, reading=True)
            if binding is None:
                continue
            data = _read(binding, action, trace_id)
            if isinstance(data, list):
                rows.extend(data)
                data = {"state":"ok"}
            domains[domain] = data
        except StoreError as exc:
            domains[domain] = {"state": str(exc) if str(exc) in ("corrupt","unsupported_version") else "unavailable"}
        except sqlite3.OperationalError as exc:
            state = "busy" if "locked" in str(exc) else "recovery_required" if "readonly" in str(exc) else "unavailable"
            domains[domain] = {"state": state}
        except (sqlite3.DatabaseError, json.JSONDecodeError):
            domains[domain] = {"state": "corrupt"}
        except Exception:
            domains[domain] = {"state": "unavailable"}
    if action == "show":
        if len(rows) == 1:
            return rows[0]
        return {"state":"not_visible", "domains":domains}
    result = {"domains": domains, "state":"authorized" if domains else "not_authorized"}
    if action == "list":
        result["traces"] = sorted(rows, key=lambda r: (r["opened_ns"],r["trace_id"]), reverse=True)[:20]
    return result
