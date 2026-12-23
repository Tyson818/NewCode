"""后台只携带冻结父身份和弱引用，不保留原始会话。"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from weakref import ref
from uuid import uuid4

from . import usage
from .recorder import emit, observe, safe_begin, safe_close
from .types import Identity


@dataclass(frozen=True)
class Ticket:
    owner: ref
    parent: Identity
    link: str
    purpose: str
    queued: int


def iterate(stream, turn):
    if turn is None:
        return stream
    def bound():
        iterator = iter(stream)
        marker = object()
        while True:
            with usage.active(turn, getattr(turn, "purpose", "main")):
                event = next(iterator, marker)
            if event is marker:
                return
            yield event
    return bound()


def dispatch(purpose):
    turn, _, call = usage.current()
    def build():
        key = uuid4().hex
        emit(turn, "dispatch", purpose=purpose, link=key,
             **({"iteration": call.iteration, "index": call.index} if call else {}))
        return Ticket(ref(turn._owner), turn.identity, key, purpose, turn._owner.clock())
    return observe(turn, build)


def mark(state, **values):
    turn, _, call = usage.current()
    if call:
        values.update(iteration=call.iteration, index=call.index)
    emit(turn, "boundary", state=state, **values)


def shared(ticket):
    turn, _, _ = usage.current()
    if turn is not None:
        if type(ticket) is Ticket and ticket.owner() is turn._owner:
            mark("shared", link=ticket.link)
        else:
            mark("unbound")


class _Anchor:
    session_id = None


@contextmanager
def flow(purpose, *, ticket=None, recorder=None, session=None, agent=False):
    if ticket is not None:
        recorder = ticket.owner()
    if recorder is None:
        yield None
        return
    if session is None:
        session = _Anchor()
    turn = safe_begin(recorder, session, auxiliary=True)
    if turn is not None:
        turn.purpose = purpose
        turn.ticket = ticket
    if agent:
        try:
            yield turn
        finally:
            safe_close(turn)
        return
    if observe(turn, lambda: turn.claim(session)):
        emit(turn, "flow.begin", purpose=purpose)
        relation(turn)
    state = "interrupted"
    try:
        with usage.active(None if purpose == 'webhook' else turn, purpose):
            yield turn
        state = "returned"
    except Exception:
        state = "failed"
        raise
    finally:
        emit(turn, "flow.end", state=state)
        safe_close(turn)


def relation(turn):
    ticket = getattr(turn, "ticket", None)
    if ticket:
        emit(turn, "relation", lambda: dict(parent=ticket.parent.trace_id.hex, link=ticket.link,
             purpose=ticket.purpose, queued_ns=turn._owner.clock() - ticket.queued))
    elif getattr(turn, "purpose", None) == "skill":
        emit(turn, "boundary", state="isolated_skill")


def child_events(loop, text, ticket, **kwargs):
    if ticket is None:
        yield from loop.run(text, **kwargs)
        return
    if getattr(getattr(loop, "tool_context", None), "worktree_task_id", None) is not None:
        with flow(ticket.purpose, ticket=ticket) as boundary:
            emit(boundary, "boundary", state="outside")
            # 工作树未单独许可时只记录边界，不传播父采集上下文。
        yield from loop.run(text, **kwargs)
        return
    with flow(ticket.purpose, ticket=ticket, session=loop.session, agent=True) as turn:
        yield from loop.run(text, trace=turn, **kwargs)
