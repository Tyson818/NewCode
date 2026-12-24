"""有界内存采集。仅对已授权的写入端投递不可变事件。"""
from __future__ import annotations

from asyncio import CancelledError
from collections import deque
from contextlib import contextmanager, suppress
from contextvars import ContextVar, Token
from dataclasses import dataclass
from threading import RLock
from time import monotonic_ns, time_ns
from typing import Callable, Iterator
from uuid import UUID, uuid4
from weakref import WeakSet, ref

from .privacy import validate
from .scope import SessionScope, session_stamp
from .types import Capture, Identity, TaskLink, TraceEvent
from .validation import valid_execution

# 只在纯观察操作处使用。业务的取消、异常和生成器关闭仍由原调用方处理。
_OBSERVER_ERRORS = (Exception, CancelledError)
# 读取尚无 Turn 的同步绑定时专用。绑定方退出时统计未领取。
ignore_read_errors = suppress(*_OBSERVER_ERRORS)


class TraceRecorder:
    def __init__(
        self, *, origin: str = "host", max_active: int = 8, max_events: int = 512,
        max_history: int = 16, id_factory: Callable[[], UUID] = uuid4,
        clock: Callable[[], int] = monotonic_ns, utc: Callable[[], int] = time_ns,
        receiver: Callable[[TraceEvent], bool] | None = None, sink=None,
    ):
        for limit, ceiling in ((max_active, 64), (max_events, 4096), (max_history, 128)):
            if type(limit) is not int or not 1 <= limit <= ceiling:
                raise ValueError("容量越界")
        self._scope = SessionScope(origin)
        if sink is not None and origin == "cli" and getattr(sink, "binding", None) is not None:
            self._scope.origin = sink.binding.domain
        self._lock = RLock()
        self._active: WeakSet[Turn] = WeakSet()
        self._history: deque[Capture] = deque(maxlen=max_history)
        self.max_active = max_active
        self.max_events = max_events
        self.id_factory = id_factory
        self.clock = clock
        self.utc = utc
        self.receiver = receiver
        self.sink = sink
        self.refused = 0
        self.capture_lost = 0
        self.capture_ns = 0

    def health(self):
        status = self.sink.health() if self.sink is not None else {"code": "ok"}
        with self._lock:
            status.update(refused=self.refused, capture_lost=self.capture_lost, capture_ns=self.capture_ns)
            if status["code"] == "ok" and (self.refused or self.capture_lost):
                status["code"] = "capture_gap"
        return status

    def _new_id(self) -> UUID:
        value = self.id_factory()
        if type(value) is not UUID:
            raise ValueError
        return value

    @property
    def active_count(self) -> int:
        with self._lock:
            return len(self._active)

    @property
    def history(self) -> tuple[Capture, ...]:
        with self._lock:
            return tuple(self._history)

    def clear(self) -> None:
        with self._lock:
            self._history.clear()
            self._scope.reset()

    def begin(self, session, *, link: TaskLink | None = None, constraints=(), auxiliary=False) -> Turn | None:
        with self._lock:
            try:
                if len(self._active) >= self.max_active:
                    raise OverflowError
                scope = SessionScope("host") if auxiliary else self._scope
                if auxiliary:
                    scope.origin = self._scope.origin
                identity = scope.bind(session, link, constraints, self._new_id,
                                      busy=any(not t.auxiliary for t in self._active))
                turn = Turn(self, identity, session)
                turn.auxiliary = auxiliary
                turn._stamp = scope.stamp
                self._active.add(turn)
            except _OBSERVER_ERRORS:
                self._scope.reset()
                self.refused = min(2**63 - 1, self.refused + 1)
                return None
        _emit(turn, "trace.open", role="auxiliary" if auxiliary else "foreground")
        return turn

    @contextmanager
    def capture(self, session, *, link: TaskLink | None = None, constraints=()) -> Iterator[Turn | None]:
        turn = safe_begin(self, session, link=link, constraints=constraints)
        try:
            yield turn
        finally:
            safe_close(turn)

    def _finish(self, turn: Turn, report: Capture) -> None:
        with self._lock:
            self._active.discard(turn)
            self.capture_ns = min(2**63 - 1, self.capture_ns + turn.capture_ns)
            self._history.append(report)
            self._scope.finish(report.identity, report.capture_completeness == "complete")


class Turn:
    def __init__(self, owner: TraceRecorder, identity: Identity, session):
        self._session = ref(session)
        self._stamp = owner._scope.stamp
        self._claimed = False
        self.identity = identity
        self._owner: TraceRecorder | None = owner
        self._recorder = ref(owner)
        self._lock = RLock()
        self.consumer_failed = False
        self.pending_proposals = 0
        self._seq = 0
        self._lost = 0
        self._events: list[TraceEvent] = []
        self._opened_ns = None
        self._rejected = False
        self.capture_ns = 0

    def claim(self, session) -> bool:
        """防止已用过或错误会话的句柄接收另一个执行的事件。"""
        with self._lock:
            if self._owner is None:
                # 封口快照不可变。复用代表其间发生了未观测的执行，撤销该会话的续接资格。
                owner = self._recorder()
                if owner is not None:
                    with owner._lock:
                        owner._scope.invalidate(session)
                        owner.refused = min(2**63 - 1, owner.refused + 1)
                return False
            if (self._claimed or self._session() is not session
                    or self._stamp != session_stamp(session, self.identity.scope_id)):
                self._loss()
                return False
            if self._seq != 1:
                self._loss()
            self._claimed = True
            return True

    def close_pending(self, iteration, reason):
        """仅关闭尚未交给权限链的完整提议，绝不据此推断已派发工具的执行结果。"""
        for index in range(self.pending_proposals):
            emit(self, "call.closed", iteration=iteration, index=index, state=reason)
        self.pending_proposals = 0

    def _loss(self):
        self._lost = min(2**63 - 1, self._lost + 1)
        if self._owner is not None and self._owner.sink is not None:
            with self._owner._lock:
                self._owner.capture_lost = min(2**63 - 1, self._owner.capture_lost + 1)

    def _record(self, kind, extract, fields):
        owner = self._owner
        if owner is None:
            return
        if self._seq >= owner.max_events:
            self._loss()
            return
        if extract is not None:
            fields.update(extract())
        safe = validate(kind, fields)
        timestamp, utc = owner.clock(), owner.utc()
        if any(type(t) is not int or not 0 <= t < 2**63 for t in (timestamp, utc)):
            raise ValueError
        event_id = owner._new_id()
        if owner.id_factory is uuid4 and owner.sink is not None:
            # 同一流复用随机前缀，让 SQLite 唯一索引写入集中在邻近页。
            # 低 96 位保留 UUID 的独立随机部分及版本位，不涉及用户标识。
            mask = (1 << 96) - 1
            event_id = UUID(int=(self.identity.trace_id.int & ~mask) | (event_id.int & mask))
        self._seq += 1
        event = TraceEvent(event_id, self.identity.trace_id, self._seq, kind, timestamp, utc, safe)
        if owner.receiver is not None and owner.receiver(event) is not True:
            self._loss()
            return
        self._events.append(event)
        if owner.sink is not None and kind != "trace.seal":
            if self._opened_ns is None:
                self._opened_ns = utc
            self._submit(owner.sink, event)

    def _submit(self, sink, event, capture=None):
        try:
            if not sink.offer(self.identity, self._opened_ns, event, capture):
                self._rejected = True
        except _OBSERVER_ERRORS:
            self._rejected = True
            self._loss()

    def _completeness(self):
        if self._lost:
            return "partial"
        events = self._events
        if (not self._claimed or len(events) < 4 or len(events) != self._seq
                or events[0].kind != "trace.open" or events[1].kind not in ("input.accepted","flow.begin")
                or events[-1].kind != "trace.seal"
                or events[-1].fields["expected"] != self._seq or events[-1].fields["lost"] != 0
                or len({e.event_id for e in events}) != len(events)):
            return "unknown"
        if any(e.seq != seq or e.trace_id != self.identity.trace_id
               for seq, e in enumerate(events, 1)):
            return "partial"
        return "complete" if valid_execution(events[2:-1], events[1].kind == 'flow.begin') else "unknown"

    def close(self):
        with self._lock:
            owner = self._owner
            if owner is None:
                return
            try:
                _emit(self, "trace.seal", None, expected=self._seq + 1, lost=self._lost,
                      capture_ns=self.capture_ns)
                completeness = self._completeness()
                status = "not_applicable"
                if owner.sink is not None:
                    if self._events and self._events[-1].kind == "trace.seal":
                        self._submit(owner.sink, self._events[-1], completeness)
                    else:
                        self._rejected = True
                    status = "incomplete" if self._rejected else "pending"
                report = Capture(self.identity, tuple(self._events), self._lost,
                                 "partial" if self._lost else completeness, status)
                owner._finish(self, report)
            except _OBSERVER_ERRORS:
                with owner._lock:
                    owner._active.discard(self)
                    owner._scope.finish(self.identity, False)
                    owner.refused = min(2**63 - 1, owner.refused + 1)
            finally:
                self._owner = None
                self._events.clear()


def safe_begin(recorder: TraceRecorder, session, **options) -> Turn | None:
    try:
        return recorder.begin(session, **options)
    except _OBSERVER_ERRORS:
        with recorder._lock:
            recorder._scope.reset()
            recorder.refused = min(2**63 - 1, recorder.refused + 1)
        return None


def safe_close(turn: Turn | None) -> None:
    if turn is None:
        return
    try:
        turn.close()
    except _OBSERVER_ERRORS:
        with turn._lock:
            owner = turn._owner
            if owner is not None:
                with owner._lock:
                    owner._active.discard(turn)
                    owner._scope.reset()
                    owner.refused = min(2**63 - 1, owner.refused + 1)
                turn._owner = None
                turn._events.clear()


def observe(turn: Turn | None, operation, *args, **kwargs):
    """只保护观察器操作。业务调用和返回值始终由调用方处理。"""
    if turn is not None:
        try:
            return operation(*args, **kwargs)
        except _OBSERVER_ERRORS:
            with turn._lock:
                turn._loss()
    return None


def trace_options(method, original, trace, **options):
    """只有已知实现接收内部参数。未知扩展沿用旧签名，且只调用一次。"""
    if trace is None:
        return {}
    turn = trace.turn if isinstance(trace, CallRef) else trace
    with ignore_read_errors:
        if getattr(method, "__func__", None) is original:
            return {"trace": trace, **options}
    with turn._lock:
        turn._loss()
    return {}


def emit(turn: Turn | None, kind: str, extract=None, **fields) -> None:
    if turn is None:
        return
    if type(kind) is not str or kind in ("trace.open", "trace.seal"):
        with turn._lock:
            turn._loss()
        return
    _emit(turn, kind, extract, **fields)


def _emit(turn: Turn, kind: str, extract=None, **fields) -> None:
    """None 为空实现。只在观察边界内求值，不在此调用任何业务逻辑。"""
    if turn is None:
        return
    with turn._lock:
        try:
            start = monotonic_ns()
            turn._record(kind, extract, fields)
            turn.capture_ns += monotonic_ns() - start
        except _OBSERVER_ERRORS:
            # 分配序号之前失败也必须留下缺口。
            turn._loss()


@dataclass(frozen=True)
class CallRef:
    turn: Turn
    iteration: int
    index: int

    def emit(self, kind, extract=None, **fields):
        emit(self.turn, kind, extract, iteration=self.iteration, index=self.index, **fields)


def emit_call(ref: CallRef | None, kind, extract=None, **fields):
    if ref is not None:
        observe(ref.turn, lambda: ref.emit(kind, extract, **fields))


class Dispatch:
    """一批提议的原始对象只允许入队、领取各一次。局部下标和外部 ID 均不作关联键。"""

    def __init__(self, turn, iteration, calls, indexes):
        # 调度结束后只保留弱引用，旧回调仍能报告缺口，但不能延长轮次寿命。
        self._turn = ref(turn)
        if type(calls) not in (list, tuple) or type(indexes) not in (list, tuple):
            raise ValueError("不消耗扩展传入的迭代器")
        self.pending = {id(call): (call, CallRef(turn, iteration, index))
                        for call, index in zip(calls, indexes, strict=True)}
        if len(self.pending) != len(calls):
            raise ValueError("重复的提议对象")
        self.queued = {}

    @property
    def turn(self) -> Turn | None:
        return self._turn()

    def queue(self, call, *, unknown=False):
        turn = self.turn
        if turn is None:
            return
        with turn._lock:
            if id(call) in self.queued:
                # 同一对象在首次领取前已被重复入队，无法证明哪次执行与提议对应。
                del self.queued[id(call)]
                turn._loss()
                return
            entry = self.pending.pop(id(call))
            if unknown:
                entry[1].emit("call.closed", state="unknown_tool")
            else:
                self.queued[id(call)] = entry
                entry[1].emit("tool.queued")

    def start(self, call):
        turn = self.turn
        if turn is None:
            return None
        with turn._lock:
            entry = self.queued.pop(id(call), None)
            if entry is None:
                # 重复领取或已过期的回调只计缺失，不补猜其他批次的下标。
                turn._loss()
                return None
            _, reference = entry
            reference.emit("worker.enter")
            return reference

    def finish(self):
        turn = self.turn
        if turn is None:
            return
        with turn._lock:
            if self.pending or self.queued:
                turn._loss()
            self.pending.clear()
            self.queued.clear()


def _missing(turn):
    if turn is not None:
        with turn._lock:
            turn._loss()


class ObserverScope:
    """独立保留绑定归属，数据槽读写失败时也能屏蔽外层并登记缺口。"""

    def __init__(self):
        self._owner = ContextVar("trace_owner", default=None)

    @contextmanager
    def bind(self, variable, turn, value):
        # 禁用时只遮蔽上下文，不分配也不传播空的轮次引用。
        slot = [turn, value] if turn is not None else None
        owner = token = None
        try:
            if slot or self._owner.get():
                owner = self._owner.set(slot)
            if slot:
                slot.append(owner)
            token = variable.set(slot)
        except _OBSERVER_ERRORS:
            if slot:
                slot.clear()
            _missing(turn)
        try:
            yield
        finally:
            # 先撤销所有副本，再恢复外层。业务异常原样穿过 yield。
            if slot:
                owner = slot[2]
                slot.clear()
            if token is not None:
                try:
                    variable.reset(token)
                except _OBSERVER_ERRORS:
                    _missing(turn)
                    with ignore_read_errors:
                        if variable.get() is slot:
                            variable.set(None if token.old_value is Token.MISSING else token.old_value)
            if owner is not None:
                try:
                    # read 可能在验证当前 Context 时换过令牌。
                    self._owner.reset(owner)
                except _OBSERVER_ERRORS:
                    _missing(turn)
                    with ignore_read_errors:
                        self._owner.set(None if owner.old_value is Token.MISSING else owner.old_value)

    def read(self, variable):
        slot = None
        try:
            slot = self._owner.get()
            value = variable.get()
            if not slot:
                return None
            if value is not slot:
                raise ValueError
            # 复制的上下文即使在同一线程，也无法使用创建者的令牌。
            try:
                self._owner.reset(slot[2])
            except ValueError:
                return None
            slot[2] = self._owner.set(slot)
            return slot[1]
        except _OBSERVER_ERRORS:
            if slot:
                _missing(slot[0])
        return None


_binding = ContextVar("trace_binding", default=None)
_observers = ObserverScope()


@contextmanager
def bind_observer(target, turn, value, argument=None, *, reusable=False):
    if turn is None:
        with _observers.bind(_binding, None, None):
            yield
        return
    claimed = False

    def take():
        nonlocal claimed
        if claimed and not reusable:
            _missing(turn)
            return None
        claimed = True
        return value

    binding = (target, argument, take)
    # 绑定或读取失败也会导致未领取，同一缺口只记一次。
    lost = turn._lost
    try:
        with _observers.bind(_binding, turn, binding):
            yield
    finally:
        if not claimed and turn._lost == lost:
            _missing(turn)


def take_observer(target, argument=None):
    binding = _observers.read(_binding)
    if binding and binding[0] is target and binding[1] is argument:
        return binding[2]()
    return None
