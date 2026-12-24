"""写线程专用的 SQLite v1。只追加脱敏事实，不执行恢复回放。"""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
import json
import os
import shutil
import sqlite3
import tempfile
from time import time_ns
from uuid import UUID

from .contract import freeze
from .privacy import validate
from .types import TraceEvent
from .validation import valid_execution

DAY = 86400 * 10**9
SCHEMA = (
    """CREATE TABLE meta(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        schema_version INTEGER NOT NULL, instance TEXT NOT NULL, epoch INTEGER NOT NULL,
        binding_key TEXT NOT NULL, cutoff_ns INTEGER NOT NULL,
        observed_ns INTEGER NOT NULL, purged_ns INTEGER NOT NULL)""",
    """CREATE TABLE scopes(scope_id TEXT PRIMARY KEY NOT NULL,
        origin TEXT NOT NULL CHECK(origin='cli'))""",
    """CREATE TABLE traces(
        scope_id TEXT NOT NULL REFERENCES scopes, trace_id TEXT NOT NULL,
        session_ref TEXT NOT NULL, generation INTEGER NOT NULL, temporary INTEGER NOT NULL,
        task_id TEXT NOT NULL, run_id TEXT NOT NULL, goal_rev INTEGER NOT NULL,
        turn_id TEXT NOT NULL, boundary TEXT NOT NULL, constraints_json TEXT NOT NULL,
        constraint_coverage TEXT NOT NULL, opened_ns INTEGER NOT NULL, expires_ns INTEGER NOT NULL,
        received INTEGER NOT NULL DEFAULT 0, expected INTEGER, lost INTEGER, missing INTEGER,
        outcome TEXT, capture TEXT, local_state TEXT NOT NULL DEFAULT 'open',
        integrity TEXT NOT NULL DEFAULT 'open'
        CHECK(integrity IN ('open','partial','complete','damaged')),
        PRIMARY KEY(scope_id,trace_id), UNIQUE(scope_id,turn_id))""",
    """CREATE TABLE events(
        scope_id TEXT NOT NULL, trace_id TEXT NOT NULL, seq INTEGER NOT NULL CHECK(seq BETWEEN 1 AND 4096),
        event_id TEXT NOT NULL, kind TEXT NOT NULL, monotonic_ns INTEGER NOT NULL,
        utc_ns INTEGER NOT NULL, event_version INTEGER NOT NULL CHECK(event_version=1),
        policy_version INTEGER NOT NULL CHECK(policy_version=1),
        payload TEXT NOT NULL CHECK(length(payload)<=1024), capture TEXT, required TEXT NOT NULL,
        PRIMARY KEY(scope_id,trace_id,seq), UNIQUE(scope_id,event_id),
        FOREIGN KEY(scope_id,trace_id) REFERENCES traces ON DELETE CASCADE)""",
    """CREATE TABLE links(scope_id TEXT NOT NULL, trace_id TEXT NOT NULL, child TEXT NOT NULL,
        PRIMARY KEY(scope_id,trace_id,child),
        FOREIGN KEY(scope_id,trace_id) REFERENCES traces ON DELETE CASCADE)""",
    "CREATE INDEX children ON links(scope_id,child)",
    "CREATE INDEX expiry ON traces(expires_ns)",
    "CREATE INDEX timeline ON traces(scope_id,opened_ns,trace_id)",
    "CREATE INDEX task_runs ON traces(scope_id,task_id,run_id)",
    "CREATE INDEX session_turns ON traces(scope_id,session_ref,generation)",
    "CREATE INDEX by_kind ON events(scope_id,trace_id,kind,seq)",
)


class StoreError(Exception):
    """仅在内部传播固定类别。"""


def _schema(binding):
    if binding.domain not in ("cli", "web", "webhook"):
        raise StoreError("unsafe_scope")
    return tuple(sql.replace("origin='cli'", f"origin='{binding.domain}'") for sql in SCHEMA)


def _initialize(db, binding):
    for statement in _schema(binding):
        db.execute(statement)
    db.execute("INSERT INTO meta VALUES(1,1,?,?,?,0,0,0)",
               (binding.instance.hex, binding.epoch, binding.key))
    db.execute("PRAGMA user_version=1")


def _check_schema(db, binding, *, full=True):
    if db.execute("PRAGMA user_version").fetchone()[0] != 1:
        raise StoreError("unsupported_version")
    definitions = {r[0] for r in db.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL")}
    if definitions != set(_schema(binding)):
        raise StoreError("corrupt")
    if db.execute("SELECT schema_version,instance,epoch,binding_key FROM meta").fetchall() != [
            (1, binding.instance.hex, binding.epoch, binding.key)]:
        raise StoreError("unsafe_scope")
    if full and (db.execute("PRAGMA foreign_key_check").fetchone()
                 or db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",)):
        raise StoreError("corrupt")


def _identity(item):
    i = item.identity
    return (i.scope_id.hex, i.trace_id.hex, i.session_ref.hex, i.generation, int(i.temporary_session),
            i.task_id.hex, i.run_id.hex, i.goal_rev, i.turn_id.hex, i.boundary,
            json.dumps(i.constraints) if i.constraints else "[]", i.constraint_coverage, item.opened_ns)


def _row(item):
    e = item.event
    return (item.identity.scope_id.hex, e.trace_id.hex, e.seq, e.event_id.hex, e.kind, e.monotonic_ns,
            e.utc_ns, e.event_version, e.policy_version, item.payload,
            item.capture, json.dumps(sorted(v.hex for v in item.required)) if item.required else "[]")


def _damage(db, key):
    db.execute("UPDATE traces SET local_state='damaged',integrity='damaged' WHERE scope_id=? AND trace_id=?", key)


@dataclass(frozen=True)
class Retention:
    now: int
    cutoff: int
    purged: int
    ttl: int


@dataclass
class WriteCounts:
    inserted: int = 0
    duplicates: int = 0
    conflicts: int = 0
    expired: int = 0
    failed: int = 0

    @property
    def rejected(self):
        return self.conflicts + self.expired + self.failed


def _damage_owners(db, conflicts):
    # 分组可能让其他流的归属行晚于冲突出现。所有保存点结束后再按最终键核对。
    damaged = set()
    for item in conflicts:
        scope = item.identity.scope_id.hex
        damaged.add((scope, item.identity.trace_id.hex))
        owners = db.execute("""SELECT trace_id FROM traces WHERE scope_id=? AND turn_id=?
            UNION SELECT trace_id FROM events WHERE scope_id=? AND event_id=?""",
            (scope, item.identity.turn_id.hex, scope, item.event.event_id.hex))
        damaged.update((scope, trace) for trace, in owners)
    for key in damaged:
        _damage(db, key)


def _append(db, key, group, retention):
    counts = WriteCounts()
    conflicts = []
    # 同流通常共享不可变 Identity。外部独立构造的信封仍逐一比较全部身份字段。
    first = group[0]
    first_identity = _identity(first)

    def identity_of(item):
        if item.identity is first.identity and item.opened_ns == first.opened_ns:
            return first_identity
        return _identity(item)

    original = db.execute("SELECT * FROM traces WHERE scope_id=? AND trace_id=?", key).fetchone()
    if original is not None:
        # 只有已保存的开流时间和期限能决定整条流是否过期。
        identity = original[:13]
        opened, expires = original[12:14]
        if opened <= retention.cutoff or expires <= retention.now:
            counts.expired = len(group)
            return counts, conflicts
    else:
        # 没有可信原行时先逐项筛选。过期或溢出的信封不能替其他事件建立身份。
        candidates = []
        for item in group:
            if item.opened_ns <= max(retention.cutoff, retention.purged):
                counts.expired += 1
            elif item.opened_ns + retention.ttl >= 2**63:
                counts.failed += 1
            else:
                candidates.append(item)
        if not candidates:
            return counts, conflicts
        identities = {identity_of(item) for item in candidates}
        if len(identities) != 1:
            return counts, candidates
        identity = identities.pop()
        group = candidates
        db.execute("INSERT INTO scopes VALUES(?,?) ON CONFLICT DO NOTHING",
                   (key[0], group[0].identity.origin))
        inserted = db.execute("""INSERT INTO traces(scope_id,trace_id,session_ref,generation,
            temporary,task_id,run_id,goal_rev,turn_id,boundary,constraints_json,constraint_coverage,
            opened_ns,expires_ns) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(scope_id,turn_id) DO NOTHING""", (*identity, identity[-1] + retention.ttl))
        if not inserted.rowcount:
            return counts, group

    # 常规批次由唯一约束直接判重，避免每个事件一次查询和 Python/SQLite 往返。
    # 默认 ABORT 只撤销本条多值 INSERT，冲突时仍走逐项归属与幂等检查。
    if (1 < len(group) <= 64 and all(not item.required and identity_of(item) == identity
                                      for item in group)):
        values = ",".join(["(?,?,?,?,?,?,?,?,?,?,?,?)"] * len(group))
        params = tuple(value for item in group for value in _row(item))
        try:
            db.execute("INSERT INTO events VALUES " + values, params)
        except sqlite3.IntegrityError:
            pass
        else:
            counts.inserted += len(group)
            # 新建流的多值插入已整条成功，当前事务内只有这些行。旧流仍从库中重建。
            _project(db, key, group if original is None else None)
            return counts, conflicts

    for item in group:
        if identity != identity_of(item):
            conflicts.append(item)
            continue
        row = _row(item)
        matches = db.execute("""SELECT * FROM events WHERE scope_id=? AND
            (event_id=? OR (trace_id=? AND seq=?))""", (key[0], row[3], key[1], row[2])).fetchall()
        if matches:
            if matches == [row]:
                counts.duplicates += 1
            else:
                conflicts.append(item)
            continue
        db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", row)
        counts.inserted += 1
        db.executemany("INSERT INTO links VALUES(?,?,?) ON CONFLICT DO NOTHING",
                       ((*key, child.hex) for child in item.required))
    _project(db, key)
    return counts, conflicts


def _project(db, key, inserted=None):
    where = " WHERE scope_id=? AND trace_id=?"
    count = db.execute("SELECT count(*) FROM events" + where, key).fetchone()[0]
    if inserted is not None and count != len(inserted):
        inserted = None
    if inserted is None:
        seals = db.execute("SELECT seq,payload,capture FROM events" + where +
                           " AND kind='trace.seal' ORDER BY seq LIMIT 2", key).fetchall()
    else:
        seals = [(i.event.seq, i.payload, i.capture) for i in inserted if i.event.kind == "trace.seal"]
        seals.sort(key=lambda row: row[0])
    status = "open"
    expected = lost = missing = capture = outcome = None
    if seals:
        seq, payload, capture = seals[0]
        seal = json.loads(payload)
        expected, lost = seal["expected"], seal["lost"]
        if inserted is None:
            rows = db.execute("SELECT * FROM events" + where + " ORDER BY seq", key)
            events = [TraceEvent(UUID(hex=r[3]), UUID(hex=r[1]), r[2], r[4], r[5], r[6],
                                 validate(r[4], json.loads(r[9]))) for r in rows]
        else:
            events = sorted((item.event for item in inserted), key=lambda e: e.seq)
        missing = expected - sum(e.seq <= expected for e in events)
        terminals = [e.fields["reason"] for e in events if e.kind == "agent.terminal"]
        if len(terminals) == 1:
            outcome = terminals[0]
        if len(seals) != 1 or seq != expected or events[-1].seq > seq:
            status = "damaged"
        elif (count == seq and count >= 4 and not lost and capture == "complete"
              and events[0].kind == "trace.open" and events[1].kind in ("input.accepted","flow.begin")
              and valid_execution(events[2:-1], events[1].kind == 'flow.begin')):
            status = "complete"
        else:
            status = "partial"
    db.execute("""UPDATE traces SET received=?,expected=?,lost=?,missing=?,outcome=?,capture=?,
        local_state=CASE WHEN local_state='damaged' THEN local_state ELSE ? END,
        integrity=CASE WHEN local_state='damaged' THEN local_state ELSE ? END""" + where,
               (count, expected, lost, missing, outcome, capture, status, status, *key))


def _dependencies(db, retention):
    # 当前只承认同域一层叶子流。未知、循环、嵌套和缺失均保守降级。
    db.execute("""UPDATE traces AS t SET integrity=CASE WHEN EXISTS (
        SELECT 1 FROM links l LEFT JOIN traces c
        ON c.scope_id=l.scope_id AND c.trace_id=l.child
        WHERE l.scope_id=t.scope_id AND l.trace_id=t.trace_id AND
        (c.local_state IS NOT 'complete' OR c.expires_ns<=? OR c.opened_ns<=? OR EXISTS (SELECT 1 FROM links x
            WHERE x.scope_id=c.scope_id AND x.trace_id=c.trace_id)))
        THEN 'partial' ELSE 'complete' END
        WHERE local_state='complete' AND (scope_id,trace_id) IN (SELECT scope_id,trace_id FROM links)""",
        (retention.now, retention.cutoff))


class Store:
    def __init__(self, binding, clock=time_ns):
        self.binding = binding
        self.clock = clock
        self.last_write = None
        self.path = binding.database
        self.directory = binding.check(create=True)
        self._space()
        if not self.path.exists():
            self._create()
        self.file_id = self.path.stat()
        self._verify()
        self.db = db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True,
                                       timeout=0.025, isolation_level=None)
        try:
            self._verify()
            self._configure(db)
            db.execute("BEGIN EXCLUSIVE")
            _check_schema(db, binding)
            _dependencies(db, self._maintain())
            db.commit()
        except BaseException:
            db.close()
            raise

    def _configure(self, db):
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA synchronous=FULL")
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
            raise StoreError("unsupported_version")
        size = db.execute("PRAGMA page_size").fetchone()[0]
        db.execute(f"PRAGMA max_page_count={max(1, self.binding.budget // (3 * size))}")

    def _create(self):
        """同目录私有文件完成初始化后才发布。并发胜者的文件绝不替换。"""
        from pathlib import Path
        from newcode.teams.paths import reject_links, verify_private

        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".trace-init-")
        os.close(fd)
        staged = Path(name)
        try:
            reject_links(staged)
            verify_private(staged)
            with closing(sqlite3.Connection(staged.as_uri() + "?mode=rw", uri=True,
                                            timeout=0.025, isolation_level=None)) as db:
                self._configure(db)
                db.execute("BEGIN EXCLUSIVE")
                _initialize(db, self.binding)
                _check_schema(db, self.binding)
                db.commit()
            if self.binding.check() != self.directory:
                raise StoreError("unsafe_scope")
            try:
                if os.name == "nt":
                    staged.rename(self.path)
                else:
                    os.link(staged, self.path)
            except FileExistsError:
                pass
        finally:
            staged.unlink(missing_ok=True)

    def _verify(self):
        try:
            valid = (self.binding.check() == self.directory
                     and os.path.samestat(self.file_id, self.path.stat()))
        except Exception:
            valid = False
        if not valid:
            raise StoreError("unsafe_scope")

    def _space(self):
        used = 0
        for path in self.path.parent.iterdir():
            try:
                used += path.lstat().st_size
            except FileNotFoundError:
                # 其他进程提交后可能已移除 rollback journal。
                continue
        if used + 65536 > self.binding.budget or shutil.disk_usage(self.path.parent).free < 65536 + used:
            raise StoreError("full")

    def _maintain(self):
        db = self.db
        ttl = self.binding.days * DAY
        observed, cutoff, purged = db.execute(
            "SELECT observed_ns, cutoff_ns, purged_ns FROM meta").fetchone()
        # 当前策略只与本次时钟配对，历史生效的截止线不后退。
        now = self.clock()
        cutoff = max(now - ttl, cutoff)
        if now < observed:
            # 回拨时锁定上一事务已按原期限失效、但尚未物理清除的行。
            # 0 表示已失效，避免旧时钟峰值继续作用于校时后新建的流。
            db.execute("""UPDATE traces SET expires_ns=0 WHERE expires_ns>? AND expires_ns<=?
                AND opened_ns>?""", (now, observed, cutoff))
        else:
            # 检测到回拨的事务只保留逻辑失效事实，下一次时钟稳定后再分批删除。
            expired = db.execute("""SELECT rowid, opened_ns FROM traces
                WHERE expires_ns<=? OR opened_ns<=? LIMIT 32""", (now, cutoff)).fetchall()
            for rowid, opened in expired:
                purged = max(purged, opened)
                db.execute("DELETE FROM traces WHERE rowid=?", (rowid,))
        db.execute("UPDATE meta SET observed_ns=?,cutoff_ns=?,purged_ns=?", (now, cutoff, purged))
        db.execute("DELETE FROM scopes WHERE NOT EXISTS (SELECT 1 FROM traces WHERE traces.scope_id=scopes.scope_id)")
        return Retention(now, cutoff, purged, ttl)

    def write(self, batch):
        """保持拒收数返回契约。只有整批提交后才能取得本次分类计数。"""
        self.last_write = None
        self._verify()
        self._space()
        groups = defaultdict(list)
        for item in batch:
            item = freeze(item, self.binding)
            groups[(item.identity.scope_id.hex, item.event.trace_id.hex)].append(item)
        db = self.db
        db.execute("BEGIN IMMEDIATE")
        counts = WriteCounts()
        try:
            _check_schema(db, self.binding, full=False)
            retention = self._maintain()
            conflicts = []
            # 固定跨流处理顺序，流内仍保留投递顺序。冲突归属按整批最终结果判断。
            for key, group in sorted(groups.items()):
                db.execute("SAVEPOINT stream")
                try:
                    delta, rejected = _append(db, key, group, retention)
                except (sqlite3.IntegrityError, StoreError, ValueError, OverflowError):
                    db.execute("ROLLBACK TO stream")
                    counts.failed += len(group)
                else:
                    counts.inserted += delta.inserted
                    counts.duplicates += delta.duplicates
                    counts.expired += delta.expired
                    counts.failed += delta.failed
                    conflicts.extend(rejected)
                db.execute("RELEASE stream")
            counts.conflicts = len(conflicts)
            _damage_owners(db, conflicts)
            _dependencies(db, retention)
            try:
                db.commit()
            except sqlite3.Error:
                # 已失去事务时没有可供确认的回滚，禁止重试或报告确定丢失。
                if not db.in_transaction:
                    raise StoreError("unknown") from None
                raise
            self.last_write = counts
            return counts.rejected
        except BaseException:
            db.rollback()
            raise

    def close(self):
        self.db.close()
