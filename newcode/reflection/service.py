"""受信业务宿主接口。封存和结果领取均在业务路径之外进行。"""
from __future__ import annotations

from asyncio import CancelledError
from collections import Counter, deque
from dataclasses import dataclass, replace
from threading import Event, Lock, Thread
from time import monotonic
from weakref import WeakKeyDictionary

from newcode.evaluation.contracts import GoalContract, digest, require
from newcode.trace.types import Identity
from .contracts import Decision, Grant, Material, Provenance
from .report import ReflectionReport, analyze, consistent
from .rules import select
from .source import fresh, inspect, policy

_ERRORS = (Exception, CancelledError)
_BUSY = Decision("skipped", "busy")
_REFUSED = Decision("refused", "not_visible")
_FAILURE = Decision("refused", "unavailable")
# 进程只装配一个宿主。切换域需先关闭并等待旧 worker 释放。
_OWNER = Lock()


@dataclass(frozen=True, eq=False)
class Job:
    grant: Grant
    material: Material


@dataclass(frozen=True)
class Result:
    report: Decision | ReflectionReport
    queue_ms: float = 0
    elapsed_ms: float = 0
    analysis_ms: float = 0
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost: int = 0


class ReflectionHost:
    """创建和关闭由同一宿主管理。只允许本机已确认的直接业务输入。"""

    @classmethod
    def open(cls, workspace, origin="cli"):
        if _OWNER.locked():
            return None
        access = policy(workspace, origin)
        if access is None or not _OWNER.acquire(False):
            return None
        try:
            return cls(access, _OWNER)
        except _ERRORS:
            _OWNER.release()
            return None

    def __init__(self, access, owner):
        require(owner is _OWNER)
        self.access = access
        self._lock = Lock()
        self._running = Lock()
        self._wake = Event()
        self._stop = Event()
        self._grants = WeakKeyDictionary()
        self._jobs = WeakKeyDictionary()
        self._pending = deque()
        self._done = {}
        self._bytes = 0
        self._seen = {}
        self._cool = {}
        self._starts = deque()
        self._counts = Counter()
        self._worker = None
        self._released = False
        if access.mode == "auto":
            self._worker = Thread(target=self._loop, name="reflection", daemon=True)
            self._worker.start()

    def begin(self, first, goal, provenance):
        """任务开轮时由受信代码调用。不能从追溯报告补签。"""
        try:
            b = self.access.binding
            if (type(first) is not Identity or first.temporary_session or first.boundary != "new"
                    or first.origin != b.domain or type(goal) is not GoalContract
                    or not goal.complete or goal.revision != first.goal_rev
                    or type(provenance) is not Provenance or not provenance.eligible(b.key, b.domain)):
                return None
            grant = Grant(first, goal, provenance, self.access.generation, monotonic()+3600)
            if not self._lock.acquire(False):
                return None
            try:
                if not self._stop.is_set() and len(self._grants) < 256:
                    self._grants[grant] = None
                    return grant
            finally:
                self._lock.release()
        except _ERRORS:
            return None

    def prepare(self, grant, snapshot, commitments, observations, report):
        """独立宿主封口步骤，仅在 T1 提交且 T2 最终评测完成后调用。"""
        try:
            with self._lock:
                require(grant in self._grants and self._grants[grant] is None)
            require(self._live(grant) and self.access.current() and type(report) is dict
                    and report["measurement_only"] is False and report["task_id"] == grant.first.task_id.hex
                    and commitments[0].goal == grant.goal)
            data = Material(grant.first, grant.provenance, grant.generation, digest(snapshot),
                            commitments, tuple(replace(o) for o in observations),
                            report["ruleset"], digest(report))
            require(not any(p.manifest.measurement_only for p in (*data.observations, *commitments)))
            job = Job(grant, data)
            with self._lock:
                require(self._live(grant) and grant in self._grants and self._grants[grant] is None)
                self._grants[grant] = data.key
                self._jobs[job] = data.key
            return job
        except _ERRORS:
            return None

    def _live(self, grant):
        return (not self._stop.is_set() and not grant.cancelled.is_set()
                and grant.expires > monotonic() and grant.generation == self.access.generation)

    def _known(self, job):
        return (type(job) is Job and self._live(job.grant)
                and self._jobs.get(job) == job.material.key == self._grants.get(job.grant))

    def _count(self, reason):
        self._counts[reason] = min(2**63-1, self._counts[reason]+1)

    def _prune(self, now):
        for table in (self._seen, self._cool):
            for key in list(table):
                if table[key] <= now:
                    del table[key]
        while self._starts and self._starts[0]+60 <= now:
            self._starts.popleft()
        for job, (until, _) in list(self._done.items()):
            if until <= now or not self._live(job.grant):
                self._bytes -= job.material.size
                del self._done[job]
                self._count("expired")

    def _reserve(self, job, auto):
        if not self._lock.acquire(False):
            return _BUSY
        try:
            now = monotonic()
            if not self._known(job):
                return _REFUSED
            self._prune(now)
            m = job.material
            if m.key in self._seen:
                return Decision("skipped", "duplicate")
            if (len(self._seen) >= 256 or self._bytes + m.size > 8 << 20
                    or auto and len(self._pending) >= 8):
                self._count("capacity")
                return Decision("skipped", "capacity")
            self._seen[m.key] = float("inf")
            self._bytes += m.size
            if auto:
                self._pending.append((job, now))
                self._wake.set()
            self._count("accepted")
        finally:
            self._lock.release()

    def try_submit(self, job):
        """Auto 宿主在封口通知中调用。只接收预制句柄，绝不等待或回退同步。"""
        try:
            if self.access.mode != "auto":
                return Decision("skipped", "manual")
            return self._reserve(job, True) or Decision("queued", "accepted")
        except _ERRORS:
            return _FAILURE

    def on_task_finished(self, grant, snapshot, commitments, observations, report):
        """供受信宿主注册为评测封口回调，禁止挂在 AgentLoop 的业务线程。

        返回句柄和投递状态。Manual 需本人另行请求，Auto 在此完成投递。
        """
        job = self.prepare(grant, snapshot, commitments, observations, report)
        if job is None:
            return None, _REFUSED
        return job, self.try_submit(job)

    def _admit(self, view, decision):
        now = monotonic()
        group = view.report["errors"]["groups"][decision.group] if decision.group is not None else None
        cluster = (decision.reason, group["attempts"][0]["fingerprint"][2:6] if group else "surfaces")
        with self._lock:
            self._prune(now)
            if cluster in self._cool:
                return Decision("skipped", "cooldown")
            if len(self._starts) >= 6 or len(self._cool) >= 128:
                return Decision("skipped", "budget")
            self._starts.append(now)
            self._cool[cluster] = now+300

    def _evaluate(self, job, queued):
        start = monotonic()
        wait = start-queued
        if wait > 5 or not self._live(job.grant):
            return Result(Decision("skipped", "expired"))
        data = job.material
        value = inspect(self.access, data)
        analysis = 0
        if not isinstance(value, Decision):
            decision = select(value)
            out = decision
            if decision.outcome == "analyze":
                out = self._admit(value, decision)
                if not out and self._live(job.grant) and monotonic()-start < 2:
                    tick = monotonic()
                    out = analyze(value)
                    analysis = monotonic()-tick
                    if isinstance(out, ReflectionReport) and not consistent(value, out):
                        return Result(_FAILURE)
                if not out:
                    return Result(Decision("skipped", "expired"))
        else:
            out = value
        if out.outcome != "refused" and not fresh(self.access, data):
            return Result(_REFUSED)
        elapsed = monotonic()-start
        if elapsed >= 2 or not self._live(job.grant):
            return Result(Decision("skipped", "expired"))
        return Result(out, wait*1000, elapsed*1000, analysis*1000)

    def _perform(self, job, queued, auto):
        try:
            result = self._evaluate(job, queued)
        except _ERRORS:
            result = Result(_FAILURE)
        with self._lock:
            self._bytes -= job.material.size
            try:
                now = monotonic()
                self._seen[job.material.key] = now+600
                if not self._known(job):
                    self._count("revoked")
                    return Result(_REFUSED)
                self._count(result.report.outcome)
                if auto:
                    if len(self._done) >= 8:
                        self._count("overflow")
                    else:
                        self._bytes += job.material.size
                        self._done[job] = now+30, result
                return result
            except _ERRORS:
                self._seen.pop(job.material.key, None)
                self._count("unavailable")
                return Result(_FAILURE)

    def reflect_once(self, job):
        """Manual 预览只在独立本机调用线程执行。"""
        if not self._running.acquire(False):
            return Result(_BUSY)
        try:
            now = monotonic()
            rejected = self._reserve(job, False)
            return Result(rejected) if rejected else self._perform(job, now, False)
        except _ERRORS:
            return Result(_FAILURE)
        finally:
            self._running.release()
            self._release_owner()

    def take(self, job):
        """在安全消费点重新核对来源。结果至多领取一次。"""
        try:
            with self._lock:
                self._prune(monotonic())
                if not self._known(job):
                    return Result(_REFUSED)
                item = self._done.pop(job, None)
                if not item:
                    return None
                self._bytes -= job.material.size
            until, result = item
            if fresh(self.access, job.material):
                with self._lock:
                    if self._known(job) and monotonic() < until:
                        return result
        except _ERRORS:
            return Result(_FAILURE)
        return Result(_REFUSED)

    def health(self):
        with self._lock:
            return dict(self._counts, pending=len(self._pending), results=len(self._done),
                        retained_bytes=self._bytes, stopped=self._stop.is_set())

    def _step(self):
        with self._lock:
            self._prune(monotonic())
            if self._stop.is_set() or not self._pending:
                self._wake.clear()
                return
            job, queued = self._pending.popleft()
        self._perform(job, queued, True)

    def _loop(self):
        try:
            while not self._stop.is_set():
                self._wake.wait(.2)
                with self._running:
                    self._step()
        except _ERRORS:
            with self._lock:
                self._count("worker_failed")
        finally:
            self._stop.set()
            self._clear()
            self._release_owner(worker_exit=True)

    def _clear(self):
        with self._lock:
            for job, _ in self._pending:
                self._bytes -= job.material.size
            for job in self._done:
                self._bytes -= job.material.size
            self._counts["discarded"] += len(self._pending)+len(self._done)
            self._pending.clear()
            self._done.clear()
            self._jobs.clear()
            self._grants.clear()

    def _release_owner(self, worker_exit=False):
        with self._lock:
            if worker_exit:
                self._worker = None
            if (self._stop.is_set() and not self._released and self._worker is None
                    and not self._running.locked()):
                self._released = True
                _OWNER.release()

    def close(self):
        self._stop.set()
        self._wake.set()
        self._clear()
        worker = self._worker
        if worker:
            # 为系统时钟粒度和清理留出余量，宿主总等待预算 100 ms。
            worker.join(timeout=.06)
        self._release_owner()
