"""宿主在同一临时范围内显式续接。既不读取归档，也不持有会话正文。"""
from __future__ import annotations

from hashlib import blake2b
from weakref import ref

from .privacy import constraints
from .types import Identity, TaskLink


def session_stamp(session, scope_id):
    """仅用于当前进程的会话变更检查，不保留归档 ID 原文。"""
    if session.session_id is None:
        return None
    return blake2b(session.session_id.encode("utf-8"), key=scope_id.bytes, digest_size=16).digest()


class SessionScope:
    def __init__(self, origin: str):
        if type(origin) is not str or origin not in {"host", "cli"}:
            raise ValueError("不支持的采集来源")
        self.origin = origin
        self.generation = 0
        self._session = None
        self._scope_id = None
        self.stamp = None
        self._candidate = None
        self.previous: Identity | None = None

    def reset(self):
        self._session = None
        self.previous = None
        self._candidate = None

    def finish(self, identity, complete):
        if self._candidate is identity:
            self.previous = identity if complete else None
            self._candidate = None

    def invalidate(self, session):
        if self._session is not None and self._session() is session:
            self.previous = self._candidate = None

    def bind(self, session, link, supplied, new_id, *, busy: bool) -> Identity:
        if session is None:
            raise ValueError
        previous = self.previous
        self.previous = None
        self._candidate = None
        if self._scope_id is None:
            self._scope_id = new_id()
        stamp = session_stamp(session, self._scope_id)
        if self._session is None or self._session() is not session or self.stamp != stamp:
            self.stamp = stamp
            previous = None
            self._session_ref = new_id()
            self._session = ref(session)
            self.generation += 1

        # 只接受宿主上一轮返回的原对象，不能凭字典或同形 ID 续接。
        resume = (not busy and previous is not None and type(link) is TaskLink
                  and link.previous is previous and type(link.action) is str
                  and link.action in {"continue", "amend", "retry"})
        action = link.action if resume else "new" if link is None else "unlinked"
        accepted = constraints(supplied)
        coverage = ("omitted" if type(supplied) is not tuple or len(accepted) != len(supplied)
                    else "host_supplied" if accepted else "unavailable")
        if resume:
            accepted = tuple(dict.fromkeys((*previous.constraints, *accepted)))
            if previous.constraint_coverage == "omitted":
                coverage = "omitted"
            elif accepted and coverage != "omitted":
                coverage = "host_supplied"
        identity = Identity(
            self._scope_id, self.origin, self._session_ref, self.generation,
            previous.task_id if resume else new_id(),
            previous.run_id if resume and action != "retry" else new_id(),
            previous.goal_rev + int(action == "amend") if resume else 1,
            new_id(), new_id(), action, accepted, coverage, session.session_id is None,
        )
        if not busy:
            self._candidate = identity
        return identity
