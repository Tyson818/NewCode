"""进程内共享写线程。条件锁只保护入队、批次所有权与健康计数。"""
from __future__ import annotations

from collections import deque
from threading import Condition, Lock, Thread
from time import monotonic, sleep, time_ns

from .contract import Envelope, NORMAL, freeze

_MAX = 2**63 - 1


class Sink:
    """每个获准宿主的独立发送端，无业务对象引用。"""

    def __init__(self, writer, binding):
        self.writer = writer
        self.binding = binding
        self.closed = False
        self.pending = self.dropped = self.committed = self.peak = 0
        self.duplicates = self.conflicts = self.expired = self.failed = 0
        self.last_commit_ns = None
        self.unknown = False
        self.code = "ok"

    def _fault(self, code, count):
        self.code = code
        self.dropped = min(_MAX, self.dropped + count)

    def health(self):
        with self.writer.cv:
            return dict(code=self.code, dropped=self.dropped, loss_unknown=self.unknown,
                        pending=self.pending, peak=self.peak, committed=self.committed,
                        duplicates=self.duplicates, conflicts=self.conflicts,
                        expired=self.expired, failed=self.failed, last_commit_ns=self.last_commit_ns)

    def offer(self, identity, opened_ns, event, capture=None):
        b = self.binding
        try:
            item = freeze(Envelope(b.instance, b.epoch, identity, opened_ns, event, capture), b)
        except Exception:
            with self.writer.cv:
                self._fault("invalid", 1)
            return False
        return self.writer.enqueue(self, item)

    def close(self, *, deadline=None):
        self.writer.release(self, deadline=deadline)


class Writer:
    def __init__(self, *, capacity=1024, reserve=64):
        if not 0 < reserve < capacity <= 1024:
            raise ValueError("capacity")
        self.capacity = capacity
        self.reserve = reserve
        self.cv = Condition()
        self.queue = deque()
        self.ports = set()
        self.outstanding = 0
        self.stopping = False
        self._storage = None
        self.thread = Thread(target=self._run, name="newcode-trace", daemon=True)

    def attach(self, binding):
        with self.cv:
            if self.stopping or len(self.ports) >= 64:
                raise RuntimeError("unavailable")
            port = Sink(self, binding)
            self.ports.add(port)
            if self.thread.ident is None:
                self.thread.start()
            return port

    def enqueue(self, port, item):
        with self.cv:
            if port.closed or self.stopping:
                port._fault("unavailable", 1)
                return False
            limit = self.capacity - (self.reserve if item.event.kind in NORMAL else 0)
            if self.outstanding >= limit:
                port._fault("queue_full", 1)
                return False
            self.queue.append((port, item))
            self.outstanding += 1
            port.pending += 1
            port.peak = max(port.peak, port.pending)
            # 只有首条和达到批次上限时才需要唤醒。关闭仍单独广播。
            if len(self.queue) in (1, 64):
                self.cv.notify()
            return True

    def release(self, port, *, deadline=None):
        # 为 Windows 等待粒度及线程唤醒留出余量，排空与 join 共用总预算。
        if deadline is None:
            deadline = monotonic() + 0.27
        with self.cv:
            if port.closed:
                return
            port.closed = True
            self.ports.discard(port)
            if not self.ports:
                self.stopping = True
            self.cv.notify_all()
            while port.pending and (delay := deadline - monotonic()) > 0:
                self.cv.wait(delay)
            if port.pending:
                port.unknown = True
                port.code = "close_timeout"
        if self.stopping and self.thread.is_alive():
            self.thread.join(max(0, deadline - monotonic()))

    def _next(self):
        with self.cv:
            while not self.queue and not self.stopping:
                self.cv.wait(60)
                if not self.queue and self.ports:
                    return None, []
            if not self.queue:
                return None, None
            port = self.queue[0][0]
            deadline = monotonic() + 0.1
            while not self.stopping and not port.closed and len(self.queue) < 64:
                if any(p.closed for p, _ in self.queue):
                    break
                delay = deadline - monotonic()
                if delay <= 0:
                    break
                self.cv.wait(delay)
            batch = []
            # 保持每个端口的 FIFO，交错工作区不必逐事件重开数据库。
            for _ in range(len(self.queue)):
                entry = self.queue.popleft()
                if entry[0] is port and len(batch) < 64:
                    batch.append(entry[1])
                else:
                    self.queue.append(entry)
            return port, batch

    def _run(self):
        current = None
        try:
            while True:
                current, batch = self._next()
                if batch is None:
                    break
                if current is None:
                    with self.cv:
                        idle = tuple(self.ports)
                    for port in idle:
                        if not port.closed:
                            self._write(port, [])
                else:
                    self._write(current, batch)
                current = batch = None
        except BaseException:
            with self.cv:
                self.stopping = True
                affected = self.ports | {p for p, _ in self.queue}
                if current:
                    affected.add(current)
                for port in affected:
                    port.unknown = True
                    port._fault("worker_failed", 0)
                    port.pending = 0
                self.queue.clear()
                self.outstanding = 0
                self.cv.notify_all()

        finally:
            self._disconnect()

    def _disconnect(self):
        if self._storage is not None:
            storage, self._storage = self._storage, None
            try:
                storage.close()
            except Exception:
                pass

    def _write(self, port, batch):

        deadline = monotonic() + 0.2
        code = "busy"
        counts = None
        try:
            import sqlite3
            from .store import Store, StoreError
            while True:
                try:
                    if self._storage is None or self._storage.binding != port.binding:
                        self._disconnect()
                        self._storage = Store(port.binding)
                    self._storage.write(batch)
                    counts = self._storage.last_write
                    if counts is None:
                        code = "unknown"
                    elif counts.conflicts:
                        code = "conflict"
                    elif counts.failed:
                        code = "rejected"
                    else:
                        code = "expired" if counts.expired else "ok"
                    break
                except StoreError as exc:
                    code = exc.args[0]
                    break
                except sqlite3.Error as exc:
                    # 3.10 没有 sqlite_errorcode，不输出原错误或路径。
                    number = getattr(exc, "sqlite_errorcode", 0) & 255
                    if number in (5, 6) or "locked" in str(exc).lower():
                        if monotonic() + 0.04 >= deadline:
                            break
                        sleep(0.01)
                        continue
                    if number in (11, 26):
                        code = "corrupt"
                    elif number == 13:
                        code = "full"
                    else:
                        code = "unavailable"
                    break
        except ImportError:
            code = "unavailable"
        except Exception:
            code = "unsafe_scope"
        if code != "ok" or port.closed:
            self._disconnect()
        with self.cv:
            if counts is None:
                if code == "unknown":
                    port.unknown = True
                    port.code = code
                else:
                    port.failed = min(_MAX, port.failed + len(batch))
                    port._fault(code, len(batch))
            else:
                if counts.rejected:
                    port._fault(code, counts.rejected)
                port.duplicates = min(_MAX, port.duplicates + counts.duplicates)
                port.conflicts = min(_MAX, port.conflicts + counts.conflicts)
                port.expired = min(_MAX, port.expired + counts.expired)
                port.failed = min(_MAX, port.failed + counts.failed)
                if counts.inserted:
                    port.last_commit_ns = time_ns()
                    port.committed = min(_MAX, port.committed + counts.inserted)
            port.pending -= len(batch)
            self.outstanding -= len(batch)
            self.cv.notify_all()


_owner_lock = Lock()
_owner = None


def open_sink(binding):
    global _owner
    with _owner_lock:
        if _owner is None or not _owner.thread.is_alive():
            _owner = Writer()
        return _owner.attach(binding)
