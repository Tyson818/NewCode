"""本地 JSONL 会话归档与安全恢复。"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import threading
import time
from typing import Any

from newcode.context.redaction import redact_text, redact_value
from newcode.session import ChatMessage, ChatSession
from newcode.tools.types import ToolCall


DEFAULT_SESSIONS_ROOT = Path.home() / ".newcode" / "sessions"
SESSION_FORMAT_VERSION = 1
SESSION_CREATED_AT_VERSION = 1
SESSION_ID_PATTERN = re.compile(r"^\d{8}-\d{6}-[a-z0-9]{4}$")
MAX_CREATE_ATTEMPTS = 16
STALE_SESSION_AGE = timedelta(days=30)
TIME_SPAN_REMINDER_AGE = timedelta(hours=24)
WEBHOOK_RECEIPT_TTL = timedelta(days=30)
MAX_WEBHOOK_RECEIPTS = 128
MAX_WEBHOOK_RECEIPT_BYTES = 8 * 1024
MAX_SESSION_TITLE_CHARS = 64
SESSION_INDEX_VERSION = 1
MAX_SESSION_INDEX_ENTRIES = 100_000
MAX_SESSION_MUTATION_IDS = 256
_SESSION_TITLE_FALLBACK = "已归档会话"
_SUFFIX_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
_TITLE_SECRET = re.compile(
    r"(?i)([\"']?[A-Za-z0-9_-]*(?:api[_-]?key|token|secret|password|authorization|cookie|credential)[A-Za-z0-9_-]*[\"']?\s*[:=]\s*[\"']?)[^\"'\s,;}]+"
)
_TITLE_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_TITLE_URL_CREDENTIALS = re.compile(r"(?i)(https?://)[^/@\s:]+:[^/@\s]+@")
_LOCAL_COMMAND_NAMES = frozenset({
    "/help", "/h", "/compact", "/clear", "/plan", "/do", "/session",
    "/sessions", "/resume", "/memory", "/permission", "/status", "/review", "/team",
})


@dataclass(frozen=True)
class SessionRestoreResult:
    session: ChatSession | None
    errors: tuple[str, ...] = ()
    truncated: bool = False
    needs_time_span_reminder: bool = False


@dataclass(frozen=True)
class SessionCleanupResult:
    removed_session_ids: tuple[str, ...]
    errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class SessionSummary:
    session_id: str
    title: str
    updated_at: datetime
    message_count: int
    created_at: datetime | None = None


@dataclass(frozen=True)
class RecycledSessionSummary:
    session_id: str
    title: str
    deleted_at: datetime
    message_count: int


@dataclass(frozen=True)
class SessionMutationResult:
    session_id: str
    success: bool
    code: str | None = None


class SessionArchive:
    """只管理一个受控 sessions 根目录内的普通 JSONL 文件。"""

    def __init__(
        self,
        workspace_root: Path,
        *,
        sessions_root: Path | None = None,
        sensitive_values: Iterable[str] = (),
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve(strict=False)
        self.sessions_root = Path(sessions_root or DEFAULT_SESSIONS_ROOT)
        self.sensitive_values = tuple(sensitive_values)

    def create(
        self,
        session: ChatSession,
        *,
        now: datetime | None = None,
        suffix_factory: Callable[[], str] | None = None,
    ) -> str:
        """以排他方式创建新归档，冲突只重抽四位随机后缀。"""

        created = _as_utc(now)
        suffix = suffix_factory or _random_suffix
        root = self._ensure_root()
        prefix = created.strftime("%Y%m%d-%H%M%S")
        for _ in range(MAX_CREATE_ATTEMPTS):
            session_id = f"{prefix}-{suffix()}"
            if not is_valid_session_id(session_id):
                continue
            path = self._path_for_id(session_id, root)
            try:
                with path.open("x", encoding="utf-8", newline="\n") as file:
                    file.write(_encode_line(self._metadata(session_id, created, created_at=created)))
                session.session_id = session_id
                return session_id
            except FileExistsError:
                continue
            except OSError as exc:
                raise SessionArchiveError("session_archive_failed") from exc
        raise SessionArchiveError("session_archive_failed")

    def checkpoint(
        self,
        session: ChatSession,
        *,
        now: datetime | None = None,
    ) -> None:
        """安全重写本会话快照；仅接受此前创建过的合法 ID。"""

        with self._workspace_state_lock(self._ensure_root()):
            self._checkpoint_locked(session, now=now)

    def _checkpoint_locked(
        self, session: ChatSession, *, now: datetime | None,
        webhook_receipts: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        if not session.session_id or not is_valid_session_id(session.session_id):
            raise SessionArchiveError("session_archive_failed")
        updated = _as_utc(now)
        root = self._ensure_root()
        path = self._path_for_id(session.session_id, root)
        if not _is_safe_regular_file(path, root):
            raise SessionArchiveError("session_archive_failed")

        try:
            with path.open(encoding="utf-8") as file:
                previous_metadata = _parse_metadata(file.readline(), session.session_id, self.workspace_root)
        except (OSError, UnicodeError):
            previous_metadata = None
        if previous_metadata is None:
            raise SessionArchiveError("session_archive_failed")
        created_at = _session_created_time(previous_metadata, session.session_id)

        new_metadata = self._metadata(session.session_id, updated, created_at=created_at)
        title_override = previous_metadata.get("title_override")
        if isinstance(title_override, str) and title_override.strip():
            new_metadata["title_override"] = title_override
        if webhook_receipts is None:
            webhook_receipts = previous_metadata.get("webhook_receipts")
        if webhook_receipts:
            new_metadata["webhook_receipts"] = webhook_receipts
        records = [new_metadata]
        records.extend(_message_record(message, self.sensitive_values) for message in session.messages)
        self._atomic_replace_records(path, records)

    def _webhook_archives(self, root: Path) -> Iterator[tuple[Path, dict[str, Any]]]:
        """在工作区锁内扫描活动与回收站归档，移动会话不能绕过去重。"""

        for directory in (root, self._trash_root(root, create=False)):
            if directory is None:
                continue
            for path in directory.iterdir():
                if path.suffix != ".jsonl" or not is_valid_session_id(path.stem):
                    continue
                if not _is_safe_regular_file(path, directory):
                    raise SessionArchiveError("session_archive_failed")
                metadata, foreign = _read_metadata_for_scan(path, path.stem, self.workspace_root)
                if foreign and directory == root:
                    continue
                if metadata is None:
                    raise SessionArchiveError("session_archive_failed")
                yield path, metadata

    def _live_webhook_receipts(
        self, root: Path, now: datetime,
    ) -> dict[str, tuple[str, dict[str, Any]]]:
        live = {}
        for path, metadata in self._webhook_archives(root):
            for key, receipt in metadata.get("webhook_receipts", {}).items():
                if not _receipt_is_live(receipt, now):
                    continue
                if key in live:
                    raise SessionArchiveError("session_archive_failed")
                live[key] = (path.stem, receipt)
        return live

    def find_webhook_receipt(
        self, key_hash: str, *, now: datetime | None = None,
    ) -> tuple[str, dict[str, Any]] | None:
        root = self._safe_existing_root()
        if root is None:
            return None
        with self._workspace_state_lock(root):
            return self._live_webhook_receipts(root, _as_utc(now)).get(key_hash)

    def reserve_webhook_receipt(
        self, session: ChatSession, key_hash: str, receipt: dict[str, Any], *, now: datetime | None = None,
    ) -> tuple[str, dict[str, Any]] | None:
        """原子登记 running 收据；已有有效 key 返回其原收据，不覆盖。"""

        if not session.session_id or not is_valid_session_id(session.session_id):
            raise SessionArchiveError("session_archive_failed")
        if not _valid_webhook_receipt(key_hash, receipt) or receipt.get("status") != "running":
            raise SessionArchiveError("session_archive_failed")
        root = self._ensure_root()
        with self._workspace_state_lock(root):
            live = self._live_webhook_receipts(root, _as_utc(now))
            prior = live.get(key_hash)
            if prior is not None:
                return prior
            if len(live) >= MAX_WEBHOOK_RECEIPTS:
                raise SessionArchiveError("webhook_receipt_capacity")
            path = self._path_for_id(session.session_id, root)
            if not _is_safe_regular_file(path, root):
                raise SessionArchiveError("session_archive_failed")
            metadata = _read_metadata(path, session.session_id, self.workspace_root)
            if metadata is None:
                raise SessionArchiveError("session_archive_failed")
            receipts = _validated_receipts(metadata.get("webhook_receipts", {}))
            current = _as_utc(now)
            receipts = {
                stored_key: stored_receipt for stored_key, stored_receipt in receipts.items()
                if _receipt_is_live(stored_receipt, current)
            }
            receipts[key_hash] = dict(receipt)
            self._replace_metadata(path, session.session_id, metadata, receipts, now=now)
            return None

    def complete_webhook_receipt(
        self, session: ChatSession, key_hash: str, response: dict[str, Any], *, now: datetime | None = None,
    ) -> None:
        """将最终 transcript 与 completed receipt 在同一次原子 checkpoint 发布。"""

        with self._workspace_state_lock(self._ensure_root()):
            receipts = self._receipts_for_session(session.session_id)
            receipt = receipts.get(key_hash)
            if receipt is None or receipt.get("status") not in {"running", "outcome_unknown"}:
                raise SessionArchiveError("session_archive_failed")
            completed = dict(receipt)
            completed.update({"status": "completed", "updated_at": _as_utc(now).isoformat(), "response": response})
            if not _valid_webhook_receipt(key_hash, completed):
                raise SessionArchiveError("session_archive_failed")
            receipts[key_hash] = completed
            self._checkpoint_locked(session, now=now, webhook_receipts=receipts)

    def remove_webhook_receipt(self, session_id: str, key_hash: str) -> None:
        """仅用于 AgentLoop 尚未接收请求时撤销 reservation。"""

        with self._workspace_state_lock(self._ensure_root()):
            receipts = self._receipts_for_session(session_id)
            receipt = receipts.get(key_hash)
            if receipt is None:
                return
            if receipt.get("status") != "running":
                raise SessionArchiveError("session_archive_failed")
            receipts.pop(key_hash, None)
            root = self._safe_existing_root()
            if root is None:
                raise SessionArchiveError("session_archive_failed")
            path = self._path_for_id(session_id, root)
            metadata = _read_metadata(path, session_id, self.workspace_root)
            if metadata is None:
                raise SessionArchiveError("session_archive_failed")
            self._replace_metadata(path, session_id, metadata, receipts)

    def mark_webhook_outcome_unknown(self, session_id: str, key_hash: str, *, now: datetime | None = None) -> None:
        """原子标记未知结果，保留已有对话记录并禁止后续自动重放。"""

        with self._workspace_state_lock(self._ensure_root()):
            receipts = self._receipts_for_session(session_id)
            receipt = receipts.get(key_hash)
            if receipt is None or receipt.get("status") == "completed":
                return
            updated = dict(receipt)
            updated.update({"status": "outcome_unknown", "updated_at": _as_utc(now).isoformat()})
            updated.pop("response", None)
            receipts[key_hash] = updated
            root = self._safe_existing_root()
            if root is None:
                raise SessionArchiveError("session_archive_failed")
            path = self._path_for_id(session_id, root)
            metadata = _read_metadata(path, session_id, self.workspace_root)
            if metadata is None:
                raise SessionArchiveError("session_archive_failed")
            self._replace_metadata(path, session_id, metadata, receipts, now=now)

    def recover_running_webhook_receipts(self) -> None:
        """服务启动时将遗留 running 收据改为 outcome_unknown，不重放业务操作。"""

        root = self._safe_existing_root()
        if root is None:
            return
        with self._workspace_state_lock(root):
            for path, metadata in self._webhook_archives(root):
                session_id = path.stem
                receipts = _validated_receipts(metadata.get("webhook_receipts", {}))
                changed = False
                for key_hash, receipt in tuple(receipts.items()):
                    if receipt.get("status") == "running":
                        replacement = dict(receipt)
                        replacement.update({"status": "outcome_unknown", "updated_at": datetime.now(timezone.utc).isoformat()})
                        receipts[key_hash] = replacement
                        changed = True
                if changed:
                    self._replace_metadata(path, session_id, metadata, receipts)

    def _receipts_for_session(self, session_id: str) -> dict[str, dict[str, Any]]:
        if not is_valid_session_id(session_id):
            raise SessionArchiveError("session_archive_failed")
        root = self._safe_existing_root()
        if root is None:
            raise SessionArchiveError("session_archive_failed")
        path = self._path_for_id(session_id, root)
        metadata = _read_metadata(path, session_id, self.workspace_root)
        if metadata is None:
            raise SessionArchiveError("session_archive_failed")
        return _validated_receipts(metadata.get("webhook_receipts", {}))

    def _replace_metadata(
        self, path: Path, session_id: str, metadata: dict[str, Any], receipts: dict[str, dict[str, Any]], *, now: datetime | None = None,
    ) -> None:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError) as exc:
            raise SessionArchiveError("session_archive_failed") from exc
        if not lines or _parse_metadata(lines[0], session_id, self.workspace_root) is None:
            raise SessionArchiveError("session_archive_failed")
        updated = dict(metadata)
        updated["updated_at"] = _as_utc(now).isoformat()
        updated["webhook_receipts"] = receipts
        self._atomic_replace_records(path, [updated, *lines[1:]])

    def _atomic_replace_records(self, path: Path, records: Iterable[dict[str, Any] | str]) -> None:
        root = path.parent.resolve(strict=False)
        if not _is_safe_regular_file(path, root):
            raise SessionArchiveError("session_archive_failed")
        temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
        try:
            if temporary.exists() or temporary.is_symlink():
                raise SessionArchiveError("session_archive_failed")
            with temporary.open("x", encoding="utf-8", newline="\n") as file:
                for record in records:
                    file.write(_encode_line(record) if isinstance(record, dict) else str(record) + "\n")
                file.flush()
                os.fsync(file.fileno())
            if not _is_safe_regular_file(path, root) or not _is_safe_regular_file(temporary, root):
                raise SessionArchiveError("session_archive_failed")
            temporary.replace(path)
        except SessionArchiveError:
            raise
        except OSError as exc:
            raise SessionArchiveError("session_archive_failed") from exc
        finally:
            if temporary.exists() and not temporary.is_symlink():
                temporary.unlink(missing_ok=True)

    def rename_title(self, session_id: str, title: str) -> str:
        """持久化用户标题；只更新现有归档元数据，不改消息和排序。"""

        self._require_session_id(session_id)
        if not isinstance(title, str) or len(title) > MAX_SESSION_TITLE_CHARS:
            raise SessionArchiveError("session_title_invalid")
        if any(ord(character) < 32 or ord(character) == 127 for character in title):
            raise SessionArchiveError("session_title_invalid")
        normalized = redact_text(title, self.sensitive_values).strip()
        if not normalized or len(normalized) > MAX_SESSION_TITLE_CHARS:
            raise SessionArchiveError("session_title_invalid")
        root = self._safe_existing_root()
        if root is None:
            raise SessionArchiveError("session_archive_failed")
        with self._workspace_state_lock(root):
            summaries = self._scan_recoverable(root, _as_utc(None))
            if session_id not in {item.session_id for item in summaries}:
                raise SessionArchiveError("session_not_found")
            path = self._path_for_id(session_id, root)
            if not _is_safe_regular_file(path, root):
                raise SessionArchiveError("session_archive_failed")
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeError):
                raise SessionArchiveError("session_archive_failed") from None
            metadata = _parse_metadata(lines[0], session_id, self.workspace_root) if lines else None
            if metadata is None:
                raise SessionArchiveError("session_archive_failed")
            metadata["title_override"] = normalized
            temporary = path.with_name(f".{path.name}.rename.tmp")
            if temporary.exists() or _is_link_or_reparse(temporary):
                raise SessionArchiveError("session_archive_failed")
            try:
                with temporary.open("x", encoding="utf-8", newline="\n") as file:
                    file.write(_encode_line(metadata))
                    for line in lines[1:]:
                        file.write(line + "\n")
                    file.flush()
                    os.fsync(file.fileno())
                if not _is_safe_regular_file(temporary, root) or not _is_safe_regular_file(path, root):
                    raise SessionArchiveError("session_archive_failed")
                temporary.replace(path)
            except SessionArchiveError:
                raise
            except (OSError, UnicodeError):
                raise SessionArchiveError("session_archive_failed") from None
            finally:
                if temporary.exists() and _is_safe_regular_file(temporary, root):
                    temporary.unlink(missing_ok=True)
            return normalized

    def restore(
        self,
        session_id: str,
        *,
        now: datetime | None = None,
    ) -> SessionRestoreResult:
        """恢复可验证消息，跳过坏行，并截断第一个异常工具交换。"""

        if not is_valid_session_id(session_id):
            return SessionRestoreResult(None, ("session_restore_failed",))
        root = self._safe_existing_root()
        if root is None:
            return SessionRestoreResult(None, ("session_restore_failed",))
        path = self._path_for_id(session_id, root)
        if not _is_safe_regular_file(path, root):
            return SessionRestoreResult(None, ("session_restore_failed",))
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            return SessionRestoreResult(None, ("session_restore_failed",))
        if not lines:
            return SessionRestoreResult(None, ("session_restore_failed",))

        metadata = _parse_metadata(lines[0], session_id, self.workspace_root)
        if metadata is None:
            return SessionRestoreResult(None, ("session_restore_failed",))
        updated = _parse_time(metadata.get("updated_at"))
        if updated is None or _as_utc(now) - updated > STALE_SESSION_AGE:
            return SessionRestoreResult(None, ("session_restore_failed",))
        messages: list[ChatMessage] = []
        errors: list[str] = []
        for line in lines[1:]:
            message = _parse_message_record(line)
            if message is None:
                _add_code(errors, "session_record_invalid")
                continue
            messages.append(message)
        retained, truncated = _truncate_incomplete_tool_exchange(messages)
        if truncated:
            _add_code(errors, "session_tool_pair_truncated")
        reminder = updated is not None and _as_utc(now) - updated >= TIME_SPAN_REMINDER_AGE
        return SessionRestoreResult(
            session=ChatSession(messages=retained, session_id=session_id),
            errors=tuple(errors),
            truncated=truncated,
            needs_time_span_reminder=reminder,
        )

    def cleanup_stale(
        self,
        *,
        active_session_id: str | None = None,
        now: datetime | None = None,
    ) -> SessionCleanupResult:
        """仅删除根目录内、有效且过期的普通归档文件。"""

        root = self._safe_existing_root()
        if root is None:
            return SessionCleanupResult(())
        try:
            with self._workspace_state_lock(root):
                return self._cleanup_stale_locked(root, active_session_id, _as_utc(now))
        except SessionArchiveError:
            return SessionCleanupResult((), ("session_archive_failed",))

    def _cleanup_stale_locked(
        self, root: Path, active_session_id: str | None, current: datetime,
    ) -> SessionCleanupResult:
        removed: list[str] = []
        errors: list[str] = []
        try:
            entries = tuple(root.iterdir())
        except OSError:
            return SessionCleanupResult((), ("session_archive_failed",))
        for entry in entries:
            session_id = entry.stem
            if (
                session_id == active_session_id
                or entry.suffix != ".jsonl"
                or not is_valid_session_id(session_id)
                or not _is_safe_regular_file(entry, root)
            ):
                continue
            try:
                with entry.open(encoding="utf-8") as file:
                    first_line = file.readline()
            except (OSError, UnicodeError):
                continue
            metadata = _parse_metadata(first_line, session_id, self.workspace_root)
            updated = _parse_time(metadata.get("updated_at")) if metadata else None
            if updated is None or current - updated <= STALE_SESSION_AGE or _has_live_webhook_receipt(metadata, current):
                continue
            try:
                entry.unlink()
                removed.append(session_id)
            except OSError:
                _add_code(errors, "session_archive_failed")
        return SessionCleanupResult(tuple(removed), tuple(errors))

    def list_recoverable(self, *, now: datetime | None = None) -> tuple[SessionSummary, ...]:
        """只返回当前 workspace 内未过期、可恢复归档的安全摘要。"""

        root = self._safe_existing_root()
        if root is None:
            return ()
        with self._workspace_state_lock(root):
            summaries = self._scan_recoverable(root, _as_utc(now))
            state = self._reconcile_workspace_state(root, summaries)
            by_id = {item.session_id: item for item in summaries}
            return tuple(by_id[session_id] for session_id in state["order"] if session_id in by_id)

    def reorder(
        self, session_id: str, *, before_session_id: str | None = None, now: datetime | None = None,
    ) -> None:
        """将一个活动会话移到完整工作区顺序中指定条目前；不接收路径或整份列表。"""

        if not is_valid_session_id(session_id) or (before_session_id is not None and not is_valid_session_id(before_session_id)):
            raise SessionArchiveError("session_id_invalid")
        root = self._safe_existing_root()
        if root is None:
            raise SessionArchiveError("session_archive_failed")
        with self._workspace_state_lock(root):
            summaries = self._scan_recoverable(root, _as_utc(now))
            state = self._reconcile_workspace_state(root, summaries, current=_as_utc(now))
            active_ids = {item.session_id for item in summaries}
            if session_id not in active_ids or (before_session_id is not None and before_session_id not in active_ids):
                raise SessionArchiveError("session_not_found")
            if session_id == before_session_id:
                return
            order = [item for item in state["order"] if item != session_id]
            if before_session_id is None:
                order.append(session_id)
            else:
                order.insert(order.index(before_session_id), session_id)
            state["order"] = order
            self._write_workspace_state(root, state)

    def move_to_trash(
        self, session_id: str, *, active_session_id: str | None = None, now: datetime | None = None,
    ) -> RecycledSessionSummary:
        """把当前工作区的非活动归档原子移入回收目录。"""

        self._require_session_id(session_id)
        if session_id == active_session_id:
            raise SessionArchiveError("session_is_active")
        root = self._safe_existing_root()
        if root is None:
            raise SessionArchiveError("session_archive_failed")
        with self._workspace_state_lock(root):
            summaries = self._scan_recoverable(root, _as_utc(now))
            state = self._reconcile_workspace_state(root, summaries, current=_as_utc(now))
            summary = next((item for item in summaries if item.session_id == session_id), None)
            if summary is None:
                raise SessionArchiveError("session_not_found")
            source = self._path_for_id(session_id, root)
            trash_root = self._trash_root(root, create=True)
            target = trash_root / f"{session_id}.jsonl"
            if target.exists() or target.is_symlink() or not _is_safe_regular_file(source, root):
                raise SessionArchiveError("session_archive_failed")
            deleted_at = _as_utc(now)
            state["trash"][session_id] = deleted_at.isoformat()
            self._write_workspace_state(root, state)
            try:
                source.replace(target)
            except OSError as exc:
                state["trash"].pop(session_id, None)
                try:
                    self._write_workspace_state(root, state)
                except SessionArchiveError:
                    pass
                raise SessionArchiveError("session_archive_failed") from exc
            return RecycledSessionSummary(session_id, summary.title, deleted_at, summary.message_count)

    def list_trash(self, *, now: datetime | None = None) -> tuple[RecycledSessionSummary, ...]:
        root = self._safe_existing_root()
        if root is None:
            return ()
        with self._workspace_state_lock(root):
            summaries = self._scan_recoverable(root, _as_utc(now))
            state = self._reconcile_workspace_state(root, summaries, current=_as_utc(now))
            trash_root = self._trash_root(root, create=False)
            if trash_root is None:
                return ()
            items: list[RecycledSessionSummary] = []
            active_ids = {item.session_id for item in summaries}
            for session_id in state["order"]:
                deleted_value = state["trash"].get(session_id)
                if not isinstance(deleted_value, str) or session_id in active_ids:
                    continue
                path = trash_root / f"{session_id}.jsonl"
                summary = self._scan_one_archive(path, session_id, trash_root, _as_utc(now), allow_expired=True)
                deleted_at = _parse_time(deleted_value)
                if summary is None or deleted_at is None:
                    continue
                items.append(RecycledSessionSummary(session_id, summary.title, deleted_at, summary.message_count))
            return tuple(items)

    def restore_from_trash(self, session_id: str, *, now: datetime | None = None) -> None:
        self._require_session_id(session_id)
        root = self._safe_existing_root()
        if root is None:
            raise SessionArchiveError("session_archive_failed")
        with self._workspace_state_lock(root):
            summaries = self._scan_recoverable(root, _as_utc(now))
            state = self._reconcile_workspace_state(root, summaries, current=_as_utc(now))
            trash_root = self._trash_root(root, create=False)
            target = self._path_for_id(session_id, root)
            source = (trash_root / f"{session_id}.jsonl") if trash_root is not None else None
            if session_id in {item.session_id for item in summaries} or session_id not in state["trash"]:
                raise SessionArchiveError("session_not_in_trash")
            if source is None or not _is_safe_regular_file(source, trash_root) or target.exists() or target.is_symlink():
                raise SessionArchiveError("session_archive_failed")
            if self._scan_one_archive(source, session_id, trash_root, _as_utc(now), allow_expired=True) is None:
                raise SessionArchiveError("session_archive_failed")
            self._refresh_archive_retention(source, session_id, _as_utc(now))
            source.replace(target)
            state["trash"].pop(session_id, None)
            self._write_workspace_state(root, state)

    def permanently_delete(
        self, session_id: str, *, active_session_id: str | None = None,
    ) -> SessionMutationResult:
        return self.permanently_delete_many((session_id,), active_session_id=active_session_id)[0]

    def permanently_delete_many(
        self, session_ids: Iterable[str], *, active_session_id: str | None = None,
    ) -> tuple[SessionMutationResult, ...]:
        ids = tuple(session_ids)
        if (not ids or len(ids) > MAX_SESSION_MUTATION_IDS or len(set(ids)) != len(ids)
                or any(not is_valid_session_id(item) for item in ids)):
            raise SessionArchiveError("session_id_invalid")
        root = self._safe_existing_root()
        if root is None:
            raise SessionArchiveError("session_archive_failed")
        results: list[SessionMutationResult] = []
        with self._workspace_state_lock(root):
            summaries = self._scan_recoverable(root, _as_utc(None))
            state = self._reconcile_workspace_state(root, summaries)
            trash_root = self._trash_root(root, create=False)
            for session_id in ids:
                if session_id == active_session_id:
                    results.append(SessionMutationResult(session_id, False, "session_is_active"))
                    continue
                if trash_root is None or session_id not in state["trash"]:
                    results.append(SessionMutationResult(session_id, False, "session_not_in_trash"))
                    continue
                path = trash_root / f"{session_id}.jsonl"
                if not _is_safe_regular_file(path, trash_root):
                    results.append(SessionMutationResult(session_id, False, "session_archive_failed"))
                    continue
                # 永久删除不能使同一投递再次触发工具，未决收据需离线核对。
                metadata = _read_metadata(path, session_id, self.workspace_root)
                if metadata is None or _has_live_webhook_receipt(metadata, _as_utc(None)):
                    results.append(SessionMutationResult(session_id, False, "session_archive_failed"))
                    continue
                previous_order = list(state["order"])
                previous_trash = dict(state["trash"])
                state["trash"].pop(session_id, None)
                state["order"] = [item for item in state["order"] if item != session_id]
                try:
                    self._write_workspace_state(root, state)
                except SessionArchiveError:
                    state["order"] = previous_order
                    state["trash"] = previous_trash
                    results.append(SessionMutationResult(session_id, False, "session_archive_failed"))
                    continue
                try:
                    path.unlink()
                except OSError:
                    # 先落索引再删除归档；失败时恢复索引，文件仍留在回收站。
                    state["order"] = previous_order
                    state["trash"] = previous_trash
                    try:
                        self._write_workspace_state(root, state)
                    except SessionArchiveError:
                        # 如果回滚索引也失败，下一次 reconciliation 会发现未索引文件并 fail closed；不删除文件。
                        pass
                    results.append(SessionMutationResult(session_id, False, "session_archive_failed"))
                else:
                    results.append(SessionMutationResult(session_id, True))
            return tuple(results)

    def empty_trash(self, *, active_session_id: str | None = None) -> tuple[SessionMutationResult, ...]:
        root = self._safe_existing_root()
        if root is None:
            return ()
        with self._workspace_state_lock(root):
            summaries = self._scan_recoverable(root, _as_utc(None))
            state = self._reconcile_workspace_state(root, summaries)
            ids = tuple(item for item in state["order"] if item in state["trash"])
        if not ids:
            return ()
        return self.permanently_delete_many(ids, active_session_id=active_session_id)

    def _scan_recoverable(self, root: Path, current: datetime) -> list[SessionSummary]:
        try:
            entries = tuple(root.iterdir())
        except OSError as exc:
            raise SessionArchiveError("session_archive_failed") from exc
        summaries = []
        for entry in entries:
            session_id = entry.stem
            if entry.suffix != ".jsonl" or not is_valid_session_id(session_id) or not _is_safe_regular_file(entry, root):
                continue
            summary = self._scan_one_archive(entry, session_id, root, current)
            if summary is not None:
                summaries.append(summary)
        return summaries

    def _scan_one_archive(
        self, path: Path, session_id: str, root: Path, current: datetime, *, allow_expired: bool = False,
    ) -> SessionSummary | None:
        if not is_valid_session_id(session_id) or not _is_safe_regular_file(path, root):
            return None
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            return None
        if not lines:
            return None
        metadata = _parse_metadata(lines[0], session_id, self.workspace_root)
        updated = _parse_time(metadata.get("updated_at")) if metadata else None
        if updated is None or (not allow_expired and current - updated > STALE_SESSION_AGE):
            return None
        messages = [message for line in lines[1:] if (message := _parse_message_record(line)) is not None]
        safe_messages, _ = _truncate_incomplete_tool_exchange(messages)
        override = metadata.get("title_override")
        title = _safe_title_override(override, self.sensitive_values) if isinstance(override, str) else None
        if title is None:
            title = _session_title(safe_messages, self.sensitive_values)
        created = _session_created_time(metadata, session_id)
        return SessionSummary(session_id, title, updated, len(messages), created)

    def _refresh_archive_retention(self, path: Path, session_id: str, now: datetime) -> None:
        """回收站恢复视为一次本地操作，避免恢复成功却立刻因旧更新时间不可恢复。"""

        try:
            lines = path.read_text(encoding="utf-8").splitlines()
            metadata = _parse_metadata(lines[0], session_id, self.workspace_root) if lines else None
            updated = _parse_time(metadata.get("updated_at")) if metadata else None
            if metadata is None or updated is None or now - updated <= STALE_SESSION_AGE:
                return
            metadata["updated_at"] = now.isoformat()
            temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
            with temporary.open("x", encoding="utf-8", newline="\n") as file:
                file.write(_encode_line(metadata))
                for line in lines[1:]:
                    file.write(line + "\n")
                file.flush()
                os.fsync(file.fileno())
            if not _is_safe_regular_file(temporary, path.parent) or not _is_safe_regular_file(path, path.parent):
                raise SessionArchiveError("session_archive_failed")
            temporary.replace(path)
        except SessionArchiveError:
            raise
        except (OSError, UnicodeError):
            raise SessionArchiveError("session_archive_failed") from None
        finally:
            if "temporary" in locals() and temporary.exists() and _is_safe_regular_file(temporary, path.parent):
                temporary.unlink(missing_ok=True)

    def _reconcile_workspace_state(
        self, root: Path, summaries: list[SessionSummary], *, current: datetime | None = None,
    ) -> dict[str, Any]:
        state, exists = self._read_workspace_state(root)
        active = {item.session_id: item for item in summaries}
        trash_root = self._trash_root(root, create=False)
        trash_files: set[str] = set()
        if trash_root is not None:
            try:
                entries = tuple(trash_root.iterdir())
            except OSError as exc:
                raise SessionArchiveError("session_archive_failed") from exc
            for entry in entries:
                if entry.suffix != ".jsonl" or not is_valid_session_id(entry.stem):
                    raise SessionArchiveError("session_archive_failed")
                if not _is_safe_regular_file(entry, trash_root):
                    raise SessionArchiveError("session_archive_failed")
                if self._scan_one_archive(entry, entry.stem, trash_root, _as_utc(current), allow_expired=True) is None:
                    raise SessionArchiveError("session_archive_failed")
                trash_files.add(entry.stem)
        if not exists and trash_files:
            raise SessionArchiveError("session_archive_failed")
        if active.keys() & trash_files:
            raise SessionArchiveError("session_archive_failed")
        if trash_files - state["trash"].keys():
            raise SessionArchiveError("session_archive_failed")

        previous = json.dumps(state, sort_keys=True, separators=(",", ":"))
        # 恢复移动后若进程在索引更新前崩溃，活动归档为事实来源。
        for session_id in active:
            state["trash"].pop(session_id, None)
        # 永久删除或过期清理后留下的索引条目不会隐藏数据；仅清理缺失项。
        for session_id in tuple(state["trash"]):
            if session_id not in trash_files:
                state["trash"].pop(session_id, None)
        valid = set(active) | trash_files
        state["order"] = [item for item in state["order"] if item in valid]
        missing = [item for item in active.values() if item.session_id not in state["order"]]
        missing.sort(key=lambda item: (item.created_at or _session_id_time(item.session_id), item.session_id), reverse=True)
        state["order"] = [item.session_id for item in missing] + state["order"]
        if len(state["order"]) > MAX_SESSION_INDEX_ENTRIES:
            raise SessionArchiveError("session_archive_failed")
        current = json.dumps(state, sort_keys=True, separators=(",", ":"))
        if not exists or current != previous:
            self._write_workspace_state(root, state)
        return state

    def _read_workspace_state(self, root: Path) -> tuple[dict[str, Any], bool]:
        path = self._workspace_state_path(root)
        if _is_link_or_reparse(path):
            raise SessionArchiveError("session_archive_failed")
        if not path.exists():
            return {"version": SESSION_INDEX_VERSION, "workspace_fingerprint": workspace_fingerprint(self.workspace_root),
                    "order": [], "trash": {}}, False
        if not _is_safe_regular_file(path, root):
            raise SessionArchiveError("session_archive_failed")
        try:
            raw = path.read_bytes()
            value = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            raise SessionArchiveError("session_archive_failed") from None
        if (len(raw) > 16 * 1024 * 1024 or not isinstance(value, dict)
                or set(value) != {"version", "workspace_fingerprint", "order", "trash"}
                or value.get("version") != SESSION_INDEX_VERSION
                or value.get("workspace_fingerprint") != workspace_fingerprint(self.workspace_root)
                or not isinstance(value.get("order"), list)
                or len(value["order"]) > MAX_SESSION_INDEX_ENTRIES
                or any(not is_valid_session_id(item) for item in value["order"])
                or len(set(value["order"])) != len(value["order"])
                or not isinstance(value.get("trash"), dict)
                or any(not is_valid_session_id(key) or not isinstance(_parse_time(when), datetime)
                       for key, when in value["trash"].items())
                or not set(value["trash"]).issubset(value["order"])):
            raise SessionArchiveError("session_archive_failed")
        return value, True

    def _write_workspace_state(self, root: Path, state: dict[str, Any]) -> None:
        path = self._workspace_state_path(root)
        if path.exists() and not _is_safe_regular_file(path, root):
            raise SessionArchiveError("session_archive_failed")
        temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
        try:
            with temporary.open("x", encoding="utf-8", newline="\n") as file:
                file.write(_encode_line(state))
                file.flush()
                os.fsync(file.fileno())
            if not _is_safe_regular_file(temporary, root):
                raise SessionArchiveError("session_archive_failed")
            temporary.replace(path)
        except (OSError, ValueError, TypeError, UnicodeError):
            raise SessionArchiveError("session_archive_failed") from None
        finally:
            if temporary.exists() and _is_safe_regular_file(temporary, root):
                temporary.unlink(missing_ok=True)

    def _workspace_state_path(self, root: Path) -> Path:
        return root / f".workspace-index-{workspace_fingerprint(self.workspace_root)}.json"

    def _trash_root(self, root: Path, *, create: bool) -> Path | None:
        trash = root / f".trash-{workspace_fingerprint(self.workspace_root)}"
        if not trash.exists():
            if not create:
                return None
            try:
                trash.mkdir()
            except FileExistsError:
                pass
            except OSError as exc:
                raise SessionArchiveError("session_archive_failed") from exc
        if _is_link_or_reparse(trash) or not trash.is_dir():
            raise SessionArchiveError("session_archive_failed")
        try:
            if trash.resolve(strict=True).parent != root.resolve(strict=True):
                raise SessionArchiveError("session_archive_failed")
        except OSError:
            raise SessionArchiveError("session_archive_failed") from None
        return trash

    @staticmethod
    def _require_session_id(session_id: str) -> None:
        if not is_valid_session_id(session_id):
            raise SessionArchiveError("session_id_invalid")

    @contextmanager
    def _workspace_state_lock(self, root: Path):
        path = root / f".workspace-index-{workspace_fingerprint(self.workspace_root)}.lock"
        with _local_state_lock(path):
            fd = None
            locked = False
            try:
                if path.exists() and _is_link_or_reparse(path):
                    raise SessionArchiveError("session_archive_failed")
                fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0), 0o600)
                info = os.fstat(fd)
                if info.st_nlink != 1 or not os.path.samestat(info, path.stat()):
                    raise SessionArchiveError("session_archive_failed")
                if info.st_size == 0:
                    os.write(fd, b"\0")
                deadline = time.monotonic() + 1.0
                while True:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        if os.name == "nt":
                            import msvcrt
                            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        elif os.name == "posix":
                            import fcntl
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        else:
                            raise SessionArchiveError("session_archive_failed")
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise SessionArchiveError("session_archive_busy") from None
                        time.sleep(0.01)
                yield
            except SessionArchiveError:
                raise
            except OSError:
                raise SessionArchiveError("session_archive_failed") from None
            finally:
                if fd is not None:
                    if locked:
                        try:
                            os.lseek(fd, 0, os.SEEK_SET)
                            if os.name == "nt":
                                import msvcrt
                                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                            else:
                                import fcntl
                                fcntl.flock(fd, fcntl.LOCK_UN)
                        except OSError:
                            pass
                    os.close(fd)

    def _metadata(
        self, session_id: str, updated: datetime, *, created_at: datetime | None = None,
    ) -> dict[str, Any]:
        timestamp = updated.isoformat()
        return {
            "record_type": "metadata",
            "version": SESSION_FORMAT_VERSION,
            "session_id": session_id,
            "workspace_fingerprint": workspace_fingerprint(self.workspace_root),
            "created_at": (created_at or updated).isoformat(),
            "created_at_version": SESSION_CREATED_AT_VERSION,
            "updated_at": timestamp,
        }

    def _ensure_root(self) -> Path:
        if self.sessions_root.is_symlink():
            raise SessionArchiveError("session_archive_failed")
        try:
            self.sessions_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise SessionArchiveError("session_archive_failed") from exc
        root = self._safe_existing_root()
        if root is None:
            raise SessionArchiveError("session_archive_failed")
        return root

    def _safe_existing_root(self) -> Path | None:
        if not self.sessions_root.exists() or self.sessions_root.is_symlink():
            return None
        root = self.sessions_root.resolve(strict=False)
        return root if root.is_dir() else None

    def _path_for_id(self, session_id: str, root: Path) -> Path:
        if not is_valid_session_id(session_id):
            raise SessionArchiveError("session_archive_failed")
        path = root / f"{session_id}.jsonl"
        if path.parent != root:
            raise SessionArchiveError("session_archive_failed")
        return path


class SessionArchiveError(Exception):
    """对外只暴露安全错误码，避免归档细节泄露。"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def is_valid_session_id(value: str) -> bool:
    return bool(SESSION_ID_PATTERN.fullmatch(value))


def workspace_fingerprint(workspace_root: Path) -> str:
    return hashlib.sha256(str(Path(workspace_root).resolve(strict=False)).encode("utf-8")).hexdigest()


def _random_suffix() -> str:
    return "".join(secrets.choice(_SUFFIX_ALPHABET) for _ in range(4))


def _message_record(message: ChatMessage, sensitive_values: tuple[str, ...]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "role": message.role,
        "content": _redact_message_content(message, sensitive_values),
        "tool_call_id": message.tool_call_id,
    }
    if message.message_id is not None:
        payload["message_id"] = message.message_id
    if message.request_id is not None:
        payload["request_id"] = message.request_id
    if message.tool_calls:
        payload["tool_calls"] = [
            {
                "id": call.id,
                "name": call.name,
                "arguments": _json_safe(redact_value(call.arguments, sensitive_values), sensitive_values),
                "raw_arguments": redact_text(call.raw_arguments, sensitive_values),
            }
            for call in message.tool_calls
        ]
    return {"record_type": "message", "message": payload}


def _redact_message_content(message: ChatMessage, sensitive_values: tuple[str, ...]) -> str | None:
    if message.content is None:
        return None
    if message.role != "tool":
        return redact_text(message.content, sensitive_values)
    try:
        decoded = json.loads(message.content)
    except json.JSONDecodeError:
        return redact_text(message.content, sensitive_values)
    return json.dumps(
        _json_safe(redact_value(decoded, sensitive_values), sensitive_values),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _json_safe(value: Any, sensitive_values: tuple[str, ...]) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, list):
        return [_json_safe(item, sensitive_values) for item in value]
    if isinstance(value, tuple):
        return [_json_safe(item, sensitive_values) for item in value]
    if isinstance(value, dict):
        return {
            str(key): _json_safe(item, sensitive_values)
            for key, item in value.items()
        }
    return redact_text(str(value), sensitive_values)


def _encode_line(record: dict[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n"


def _parse_metadata(line: str, session_id: str, workspace: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(value, dict):
        return None
    if (
        value.get("record_type") != "metadata"
        or value.get("version") != SESSION_FORMAT_VERSION
        or value.get("session_id") != session_id
        or value.get("workspace_fingerprint") != workspace_fingerprint(workspace)
        or _parse_time(value.get("updated_at")) is None
    ):
        return None
    receipts = value.get("webhook_receipts", {})
    if not isinstance(receipts, dict) or _validated_receipts(receipts) != receipts:
        return None
    return value


def _read_metadata(path: Path, session_id: str, workspace: Path) -> dict[str, Any] | None:
    if not _is_safe_regular_file(path, path.parent):
        return None
    try:
        with path.open(encoding="utf-8") as file:
            first_line = file.readline()
    except (OSError, UnicodeError):
        return None
    return _parse_metadata(first_line, session_id, workspace)


def _read_metadata_for_scan(path: Path, session_id: str, workspace: Path) -> tuple[dict[str, Any] | None, bool]:
    """扫描共享用户 sessions 根时忽略可识别的其他 workspace 归档。"""

    try:
        with path.open(encoding="utf-8") as file:
            first_line = file.readline()
        raw = json.loads(first_line)
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None, False
    if (
        isinstance(raw, dict)
        and raw.get("record_type") == "metadata"
        and raw.get("version") == SESSION_FORMAT_VERSION
        and raw.get("session_id") == session_id
        and isinstance(raw.get("workspace_fingerprint"), str)
        and raw["workspace_fingerprint"] != workspace_fingerprint(workspace)
    ):
        return None, True
    return _parse_metadata(first_line, session_id, workspace), False


def _valid_webhook_receipt(key_hash: str, receipt: Any) -> bool:
    if not re.fullmatch(r"[0-9a-f]{64}", key_hash or "") or not isinstance(receipt, dict):
        return False
    allowed = {"body_digest", "status", "request_id", "updated_at", "response"}
    if set(receipt) - allowed or not {"body_digest", "status", "request_id", "updated_at"}.issubset(receipt):
        return False
    if not isinstance(receipt.get("body_digest"), str) or not re.fullmatch(r"[0-9a-f]{64}", receipt["body_digest"]):
        return False
    if receipt.get("status") not in ("running", "completed", "outcome_unknown"):
        return False
    if not isinstance(receipt.get("request_id"), str) or not re.fullmatch(r"[a-f0-9]{32}", receipt["request_id"]):
        return False
    if _parse_time(receipt.get("updated_at")) is None:
        return False
    response = receipt.get("response")
    if receipt.get("status") == "completed":
        if not isinstance(response, dict) or set(response) != {"request_id", "status", "answer"}:
            return False
        if response.get("request_id") != receipt["request_id"] or response.get("status") != "completed":
            return False
        if not isinstance(response.get("answer"), str) or len(response["answer"]) > 4096:
            return False
    elif response is not None:
        return False
    try:
        return len(_encode_line({"receipt": receipt, "key_hash": key_hash}).encode("utf-8")) <= MAX_WEBHOOK_RECEIPT_BYTES
    except (TypeError, ValueError):
        return False


def _validated_receipts(value: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(value, dict) or len(value) > MAX_WEBHOOK_RECEIPTS:
        return {}
    valid: dict[str, dict[str, Any]] = {}
    for key_hash, receipt in value.items():
        if not isinstance(key_hash, str) or not _valid_webhook_receipt(key_hash, receipt):
            return {}
        valid[key_hash] = dict(receipt)
    return valid


def _receipt_is_live(receipt: dict[str, Any], now: datetime) -> bool:
    updated = _parse_time(receipt.get("updated_at"))
    return receipt["status"] != "completed" or updated is None or now - updated <= WEBHOOK_RECEIPT_TTL


def _has_live_webhook_receipt(metadata: dict[str, Any], now: datetime) -> bool:
    return any(_receipt_is_live(receipt, now) for receipt in metadata.get("webhook_receipts", {}).values())


def _parse_message_record(line: str) -> ChatMessage | None:
    try:
        record = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(record, dict) or record.get("record_type") != "message":
        return None
    message = record.get("message")
    if not isinstance(message, dict):
        return None
    role = message.get("role")
    content = message.get("content")
    tool_call_id = message.get("tool_call_id")
    if role not in ("system", "user", "assistant", "tool") or content is not None and not isinstance(content, str):
        return None
    if tool_call_id is not None and not isinstance(tool_call_id, str):
        return None
    message_id = message.get("message_id")
    request_id = message.get("request_id")
    if any(value is not None and (not isinstance(value, str) or not 1 <= len(value) <= 128)
           for value in (message_id, request_id)):
        return None
    raw_calls = message.get("tool_calls")
    calls = None if raw_calls is None else _parse_tool_calls(raw_calls)
    if raw_calls is not None and calls is None:
        return None
    try:
        return ChatMessage(
            role=role, content=content, tool_calls=calls, tool_call_id=tool_call_id,
            message_id=message_id, request_id=request_id,
        )
    except (TypeError, ValueError):
        return None


def _session_title(messages: list[ChatMessage], sensitive_values: tuple[str, ...]) -> str:
    """从首条有效用户消息生成不超过一行的安全归档标题。"""

    for message in messages:
        if message.role != "user" or not message.content:
            continue
        candidate = " ".join(message.content.split())
        if not candidate or _is_local_command(candidate):
            continue
        candidate = redact_text(candidate, sensitive_values)
        candidate = _TITLE_URL_CREDENTIALS.sub(r"\1[REDACTED]@", candidate)
        candidate = _TITLE_BEARER.sub("Bearer [REDACTED]", candidate)
        candidate = _TITLE_SECRET.sub(r"\1[REDACTED]", candidate)
        candidate = " ".join("".join(
            character if character >= " " and character != "\x7f" else " "
            for character in candidate
        ).split())
        candidate = candidate.strip()
        if not candidate or candidate.casefold() in {"[redacted]", "bearer [redacted]"}:
            continue
        return candidate[:MAX_SESSION_TITLE_CHARS].rstrip()
    return _SESSION_TITLE_FALLBACK


def _safe_title_override(value: str, sensitive_values: tuple[str, ...]) -> str | None:
    candidate = redact_text(value, sensitive_values)
    candidate = _TITLE_URL_CREDENTIALS.sub(r"\1[REDACTED]@", candidate)
    candidate = _TITLE_BEARER.sub("Bearer [REDACTED]", candidate)
    candidate = _TITLE_SECRET.sub(r"\1[REDACTED]", candidate)
    candidate = "".join(character if character >= " " and character != "\x7f" else " " for character in candidate).strip()
    if not candidate or len(candidate) > MAX_SESSION_TITLE_CHARS:
        return None
    return candidate


def _is_local_command(text: str) -> bool:
    """本地 slash 命令不作为归档会话标题。"""

    first = text.split(maxsplit=1)[0].casefold()
    return first in _LOCAL_COMMAND_NAMES


def _parse_tool_calls(value: Any) -> list[ToolCall] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not value:
        return None
    calls: list[ToolCall] = []
    for item in value:
        if not isinstance(item, dict):
            return None
        call_id = item.get("id")
        name = item.get("name")
        arguments = item.get("arguments")
        raw_arguments = item.get("raw_arguments")
        if (
            not isinstance(call_id, str)
            or not isinstance(name, str)
            or not isinstance(arguments, dict)
            or not isinstance(raw_arguments, str)
        ):
            return None
        calls.append(ToolCall(call_id, name, arguments, raw_arguments))
    return calls


def _truncate_incomplete_tool_exchange(messages: list[ChatMessage]) -> tuple[list[ChatMessage], bool]:
    pending: set[str] = set()
    exchange_start: int | None = None
    for index, message in enumerate(messages):
        if pending:
            if message.role != "tool" or message.tool_call_id not in pending:
                return messages[: exchange_start or 0], True
            pending.remove(message.tool_call_id)
            if not pending:
                exchange_start = None
            continue
        if message.role == "tool":
            return messages[:index], True
        if message.tool_calls:
            call_ids = [call.id for call in message.tool_calls]
            if len(call_ids) != len(set(call_ids)) or any(not call_id for call_id in call_ids):
                return messages[:index], True
            pending = set(call_ids)
            exchange_start = index
    if pending:
        return messages[: exchange_start or 0], True
    return messages, False


def _is_safe_regular_file(path: Path, root: Path) -> bool:
    if _is_link_or_reparse(path) or not path.is_file():
        return False
    try:
        return path.resolve(strict=False).parent == root.resolve(strict=False)
    except OSError:
        return False


_LOCAL_STATE_LOCKS: dict[str, threading.RLock] = {}
_LOCAL_STATE_LOCKS_GUARD = threading.Lock()


def _local_state_lock(path: Path) -> threading.RLock:
    key = str(path.resolve(strict=False)).casefold()
    with _LOCAL_STATE_LOCKS_GUARD:
        return _LOCAL_STATE_LOCKS.setdefault(key, threading.RLock())


def _is_link_or_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(info.st_mode):
        return True
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(getattr(info, "st_file_attributes", 0) & reparse)


def _session_id_time(session_id: str) -> datetime:
    try:
        return datetime.strptime(session_id[:15], "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)


def _session_created_time(metadata: dict[str, Any], session_id: str) -> datetime:
    """只信任由当前归档器写入的创建时间；旧格式统一回退到不可变 session ID 时间。"""

    encoded = _session_id_time(session_id)
    value = _parse_time(metadata.get("created_at"))
    if metadata.get("created_at_version") != SESSION_CREATED_AT_VERSION or value is None:
        return encoded
    return value


def _as_utc(value: datetime | None) -> datetime:
    current = value or datetime.now(timezone.utc)
    return current.replace(tzinfo=timezone.utc) if current.tzinfo is None else current.astimezone(timezone.utc)


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return _as_utc(parsed)


def _add_code(codes: list[str], code: str) -> None:
    if code not in codes:
        codes.append(code)
