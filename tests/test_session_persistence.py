from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

from newcode.persistence import (
    MAX_CREATE_ATTEMPTS,
    SessionArchive,
    SessionArchiveError,
    is_valid_session_id,
)
from newcode.session import ChatMessage, ChatSession
from newcode.tools.types import ToolCall, ToolResult


NOW = datetime(2026, 9, 22, 8, 30, 15, tzinfo=timezone.utc)


def _archive(tmp_path: Path, *, workspace: Path | None = None) -> SessionArchive:
    actual_workspace = workspace or tmp_path / "workspace"
    actual_workspace.mkdir(exist_ok=True)
    return SessionArchive(actual_workspace, sessions_root=tmp_path / "home" / ".newcode" / "sessions", sensitive_values=("super-secret",))


def _session_with_tool_exchange() -> ChatSession:
    session = ChatSession()
    session.add_user_message("read file with super-secret")
    call = ToolCall("call-1", "read_file", {"path": "a.py", "token": "super-secret"}, '{"token":"super-secret"}')
    session.add_assistant_tool_call(call)
    session.add_tool_result("call-1", ToolResult.success("read_file", {"authorization": "super-secret", "content": "ok"}))
    session.add_assistant_message("done")
    return session


def test_create_uses_fixed_session_id_format_and_checkpoint_is_redacted(tmp_path: Path):
    archive = _archive(tmp_path)
    session = _session_with_tool_exchange()

    session_id = archive.create(session, now=NOW, suffix_factory=lambda: "a1z9")
    archive.checkpoint(session, now=NOW)

    assert session_id == "20260922-083015-a1z9"
    assert is_valid_session_id(session_id)
    content = (archive.sessions_root / f"{session_id}.jsonl").read_text(encoding="utf-8")
    assert content.splitlines()[0]
    assert '"record_type": "metadata"' in content
    assert "super-secret" not in content
    assert "[REDACTED]" in content


def test_list_recoverable_uses_first_user_prompt_as_bounded_safe_title_without_rewriting_legacy_archive(tmp_path: Path):
    archive = _archive(tmp_path)
    session = ChatSession()
    session.add_user_message("/status")
    session.add_user_message("/resume 20260922-083015-a1z9")
    question = "  请总结\t当前恢复流程\n并避免输出 token=top-secret " + "详细内容" * 40
    session.add_user_message(question)
    session.add_assistant_message("已有回答")
    session_id = archive.create(session, now=NOW, suffix_factory=lambda: "a1z9")
    archive.checkpoint(session, now=NOW)
    path = archive.sessions_root / f"{session_id}.jsonl"
    before = path.read_bytes()

    summary = archive.list_recoverable(now=NOW)[0]

    assert len(summary.title) <= 64
    assert "\n" not in summary.title and "\r" not in summary.title
    assert summary.title.startswith("请总结 当前恢复流程 并避免输出 token=[REDACTED]")
    assert "/status" not in summary.title and "/resume" not in summary.title
    assert "top-secret" not in summary.title
    assert question not in summary.title
    assert path.read_bytes() == before


def test_list_recoverable_falls_back_when_archive_has_only_commands_or_empty_user_messages(tmp_path: Path):
    archive = _archive(tmp_path)
    session = ChatSession()
    session.add_user_message("/status")
    session.add_user_message("/resume 20260922-083015-a1z9")
    session.add_user_message(" \n ")
    session_id = archive.create(session, now=NOW, suffix_factory=lambda: "a1z9")
    archive.checkpoint(session, now=NOW)

    summary = archive.list_recoverable(now=NOW)[0]

    assert summary.session_id == session_id
    assert summary.title == "已归档会话"


def test_renamed_title_survives_checkpoint_and_restart_without_reordering(tmp_path: Path):
    archive = _archive(tmp_path)
    now = datetime.now(timezone.utc)
    sessions = []
    for suffix, second, prompt in (("a1z9", 0, "ALPHA 原始提问"), ("b2z8", 1, "BETA 原始提问")):
        session = ChatSession()
        session.add_user_message(prompt)
        session_id = archive.create(session, now=now + timedelta(seconds=second), suffix_factory=lambda suffix=suffix: suffix)
        archive.checkpoint(session, now=now + timedelta(seconds=second))
        sessions.append((session_id, session))

    alpha_id, alpha = sessions[0]
    assert archive.rename_title(alpha_id, "  Alpha 手动标题  ") == "Alpha 手动标题"
    order_before = [item.session_id for item in archive.list_recoverable(now=now + timedelta(seconds=2))]
    alpha.add_assistant_message("续聊后的回答")
    archive.checkpoint(alpha, now=now + timedelta(minutes=1))

    restarted = SessionArchive(archive.workspace_root, sessions_root=archive.sessions_root,
                               sensitive_values=("super-secret",))
    rows = restarted.list_recoverable(now=now + timedelta(minutes=1))
    assert [item.session_id for item in rows] == order_before
    assert next(item.title for item in rows if item.session_id == alpha_id) == "Alpha 手动标题"
    restored = restarted.restore(alpha_id, now=now + timedelta(minutes=1))
    assert restored.session is not None
    assert [message.content for message in restored.session.messages if message.role == "user"] == ["ALPHA 原始提问"]
    assert restored.session.messages[-1].content == "续聊后的回答"


@pytest.mark.parametrize("title", [" \t ", "x" * 65, "line\nbreak"])
def test_rename_title_rejects_empty_oversized_or_control_text_without_changing_archive(tmp_path: Path, title: str):
    archive = _archive(tmp_path)
    now = datetime.now(timezone.utc)
    session = ChatSession()
    session.add_user_message("keep me")
    session_id = archive.create(session, now=now, suffix_factory=lambda: "a1z9")
    archive.checkpoint(session, now=now)
    path = archive.sessions_root / f"{session_id}.jsonl"
    before = path.read_bytes()

    with pytest.raises(SessionArchiveError, match="session_title_invalid"):
        archive.rename_title(session_id, title)

    assert path.read_bytes() == before
    assert archive.list_recoverable(now=now)[0].title == "keep me"


def test_recoverable_order_uses_creation_time_not_checkpoint_or_restore_time(tmp_path: Path):
    archive = _archive(tmp_path)
    older = ChatSession()
    older.add_user_message("较早会话")
    older_id = archive.create(older, now=NOW, suffix_factory=lambda: "a1z9")
    archive.checkpoint(older, now=NOW)
    newer = ChatSession()
    newer.add_user_message("较新会话")
    newer_id = archive.create(newer, now=NOW + timedelta(seconds=3), suffix_factory=lambda: "b2z8")
    archive.checkpoint(newer, now=NOW + timedelta(seconds=3))

    archive.checkpoint(older, now=NOW + timedelta(hours=1))
    assert [item.session_id for item in archive.list_recoverable(now=NOW + timedelta(hours=1))] == [newer_id, older_id]
    restored = archive.restore(older_id, now=NOW + timedelta(hours=2))
    assert restored.session is not None
    assert [item.session_id for item in archive.list_recoverable(now=NOW + timedelta(hours=2))] == [newer_id, older_id]
    assert archive._scan_one_archive(archive.sessions_root / f"{older_id}.jsonl", older_id,
                                     archive.sessions_root, NOW + timedelta(hours=2)).created_at == NOW


def test_legacy_checkpoint_created_at_near_id_boundary_falls_back_stably(tmp_path: Path):
    archive = _archive(tmp_path)
    older = ChatSession(); older.add_user_message("older")
    older_id = archive.create(older, now=NOW, suffix_factory=lambda: "a1z9")
    archive.checkpoint(older, now=NOW)
    newer = ChatSession(); newer.add_user_message("newer")
    newer_time = NOW + timedelta(seconds=1.2)
    newer_id = archive.create(newer, now=newer_time, suffix_factory=lambda: "b2z8")
    archive.checkpoint(newer, now=newer_time)

    # 模拟旧实现的 checkpoint：created_at 被写成距 ID 时间不足两秒的更新时间。
    path = archive.sessions_root / f"{older_id}.jsonl"
    rows = path.read_text(encoding="utf-8").splitlines()
    metadata = json.loads(rows[0])
    metadata.pop("created_at_version", None)
    metadata["created_at"] = (NOW + timedelta(seconds=1.5)).isoformat()
    metadata["updated_at"] = metadata["created_at"]
    path.write_text("\n".join([json.dumps(metadata, ensure_ascii=False), *rows[1:]]) + "\n", encoding="utf-8")

    archive.checkpoint(older, now=NOW + timedelta(seconds=1.5))
    expected = [newer_id, older_id]
    assert [item.session_id for item in archive.list_recoverable(now=NOW + timedelta(seconds=2))] == expected
    archive.checkpoint(older, now=NOW + timedelta(seconds=3))
    assert [item.session_id for item in archive.list_recoverable(now=NOW + timedelta(seconds=3))] == expected


def test_manual_session_order_survives_restart_and_trash_restore(tmp_path: Path):
    archive = _archive(tmp_path)
    sessions = []
    for suffix, second, prompt in (("a1z9", 0, "alpha"), ("b2z8", 1, "beta"), ("c3z7", 2, "gamma")):
        session = ChatSession()
        session.add_user_message(prompt)
        session_id = archive.create(session, now=NOW + timedelta(seconds=second), suffix_factory=lambda suffix=suffix: suffix)
        archive.checkpoint(session, now=NOW + timedelta(seconds=second))
        sessions.append(session_id)
    alpha, beta, gamma = sessions

    archive.reorder(alpha, before_session_id=beta, now=NOW + timedelta(seconds=5))
    restarted = SessionArchive(archive.workspace_root, sessions_root=archive.sessions_root,
                               sensitive_values=("super-secret",))
    assert [item.session_id for item in restarted.list_recoverable(now=NOW + timedelta(seconds=5))] == [gamma, alpha, beta]

    recycled = restarted.move_to_trash(beta, active_session_id="20260922-083015-z9z9", now=NOW + timedelta(seconds=6))
    assert recycled.session_id == beta
    assert [item.session_id for item in restarted.list_recoverable(now=NOW + timedelta(seconds=6))] == [gamma, alpha]
    assert [item.session_id for item in restarted.list_trash(now=NOW + timedelta(seconds=6))] == [beta]
    assert restarted.restore(beta, now=NOW + timedelta(seconds=6)).session is None
    restarted.restore_from_trash(beta, now=NOW + timedelta(seconds=6))
    assert [item.session_id for item in restarted.list_recoverable(now=NOW + timedelta(seconds=6))] == [gamma, alpha, beta]


def test_reorder_preserves_hidden_entries_and_new_archive_moves_to_front(tmp_path: Path):
    archive = _archive(tmp_path)
    ids = []
    for index, suffix in enumerate(("d4z6", "e5z5", "f6z4", "g7z3")):
        session = ChatSession()
        session.add_user_message(f"session {index}")
        created = NOW + timedelta(minutes=index)
        ids.append(archive.create(session, now=created, suffix_factory=lambda suffix=suffix: suffix))
        archive.checkpoint(session, now=created)

    # 拖动可见项到末尾只移动该项；其余（包括列表截断后未显示的项）相对顺序保留。
    archive.reorder(ids[3], before_session_id=None, now=NOW + timedelta(minutes=5))
    assert [item.session_id for item in archive.list_recoverable(now=NOW + timedelta(minutes=5))] == [ids[2], ids[1], ids[0], ids[3]]

    new_session = ChatSession()
    new_id = archive.create(new_session, now=NOW + timedelta(minutes=6), suffix_factory=lambda: "h8z2")
    restarted = SessionArchive(archive.workspace_root, sessions_root=archive.sessions_root)
    assert [item.session_id for item in restarted.list_recoverable(now=NOW + timedelta(minutes=6))] == [new_id, ids[2], ids[1], ids[0], ids[3]]


def test_trash_permanent_delete_batch_and_empty_remove_files_and_only_workspace_index(tmp_path: Path, monkeypatch):
    archive = _archive(tmp_path)
    normal = ChatSession()
    normal.add_user_message("keep me")
    normal_id = archive.create(normal, now=NOW, suffix_factory=lambda: "a1z9")
    archive.checkpoint(normal, now=NOW)
    removed = ChatSession()
    removed.add_user_message("delete me")
    removed_id = archive.create(removed, now=NOW + timedelta(seconds=1), suffix_factory=lambda: "b2z8")
    archive.checkpoint(removed, now=NOW + timedelta(seconds=1))
    failed = ChatSession()
    failed.add_user_message("keep in trash")
    failed_id = archive.create(failed, now=NOW + timedelta(seconds=2), suffix_factory=lambda: "c3z7")
    archive.checkpoint(failed, now=NOW + timedelta(seconds=2))
    archive.move_to_trash(removed_id, active_session_id=normal_id, now=NOW + timedelta(seconds=3))
    archive.move_to_trash(failed_id, active_session_id=normal_id, now=NOW + timedelta(seconds=3))
    trash_root = archive._trash_root(archive.sessions_root, create=False)
    index_path = archive._workspace_state_path(archive.sessions_root)

    original_unlink = Path.unlink
    def fail_one(path, *args, **kwargs):
        if path == trash_root / f"{failed_id}.jsonl":
            raise PermissionError("fixture")
        return original_unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", fail_one)
    results = archive.permanently_delete_many((removed_id, failed_id), active_session_id=normal_id)

    assert [(item.session_id, item.success, item.code) for item in results] == [
        (removed_id, True, None), (failed_id, False, "session_archive_failed")]
    assert not (trash_root / f"{removed_id}.jsonl").exists()
    assert (trash_root / f"{failed_id}.jsonl").is_file()
    assert [item.session_id for item in archive.list_trash(now=NOW + timedelta(seconds=4))] == [failed_id]
    state = json.loads(index_path.read_text(encoding="utf-8"))
    assert removed_id not in state["trash"] and failed_id in state["trash"]

    monkeypatch.setattr(Path, "unlink", original_unlink)
    result = archive.empty_trash(active_session_id=normal_id)
    assert [(item.session_id, item.success) for item in result] == [(failed_id, True)]
    assert not (trash_root / f"{failed_id}.jsonl").exists()
    assert archive.list_trash(now=NOW + timedelta(seconds=4)) == ()
    assert (archive.sessions_root / f"{normal_id}.jsonl").is_file()
    assert [item.session_id for item in archive.list_recoverable(now=NOW + timedelta(seconds=4))] == [normal_id]


def test_permanent_delete_index_failure_keeps_the_recycled_archive(tmp_path: Path, monkeypatch):
    archive = _archive(tmp_path)
    session = ChatSession()
    session.add_user_message("must remain recoverable")
    session_id = archive.create(session, now=NOW, suffix_factory=lambda: "m1n2")
    archive.checkpoint(session, now=NOW)
    archive.move_to_trash(session_id, active_session_id="20260922-083015-z9z9", now=NOW)
    trash_root = archive._trash_root(archive.sessions_root, create=False)
    archive_path = trash_root / f"{session_id}.jsonl"
    original_write = archive._write_workspace_state

    def reject_index_write(*_args, **_kwargs):
        raise SessionArchiveError("session_archive_failed")

    monkeypatch.setattr(archive, "_write_workspace_state", reject_index_write)
    result = archive.permanently_delete(session_id)
    monkeypatch.setattr(archive, "_write_workspace_state", original_write)

    assert result.success is False and result.code == "session_archive_failed"
    assert archive_path.is_file()
    assert [item.session_id for item in archive.list_trash(now=NOW)] == [session_id]


def test_trash_is_workspace_scoped_and_active_session_cannot_be_removed(tmp_path: Path):
    archive = _archive(tmp_path)
    session = ChatSession()
    session.add_user_message("private workspace A")
    session_id = archive.create(session, now=NOW, suffix_factory=lambda: "a1z9")
    archive.checkpoint(session, now=NOW)
    with pytest.raises(SessionArchiveError, match="session_is_active"):
        archive.move_to_trash(session_id, active_session_id=session_id)
    archive.move_to_trash(session_id, active_session_id="20260922-083015-b2z8", now=NOW)

    other_workspace = tmp_path / "other-workspace"
    other_workspace.mkdir()
    other = SessionArchive(other_workspace, sessions_root=archive.sessions_root)
    assert other.list_trash(now=NOW) == ()
    with pytest.raises(SessionArchiveError, match="session_not_in_trash"):
        other.restore_from_trash(session_id, now=NOW)
    assert archive.list_trash(now=NOW)[0].session_id == session_id


def test_create_retries_only_suffix_and_never_overwrites_existing_archive(tmp_path: Path):
    archive = _archive(tmp_path)
    first = ChatSession()
    first_id = archive.create(first, now=NOW, suffix_factory=lambda: "aaaa")
    first_path = archive.sessions_root / f"{first_id}.jsonl"
    first_path.write_text("original", encoding="utf-8")
    suffixes = iter(("aaaa", "bbbb"))

    second_id = archive.create(ChatSession(), now=NOW, suffix_factory=lambda: next(suffixes))

    assert second_id == "20260922-083015-bbbb"
    assert first_path.read_text(encoding="utf-8") == "original"


def test_create_fails_safely_after_collision_limit(tmp_path: Path):
    archive = _archive(tmp_path)
    archive.sessions_root.mkdir(parents=True)
    session_id = "20260922-083015-aaaa"
    (archive.sessions_root / f"{session_id}.jsonl").write_text("keep", encoding="utf-8")

    with pytest.raises(SessionArchiveError, match="session_archive_failed"):
        archive.create(ChatSession(), now=NOW, suffix_factory=lambda: "aaaa")

    assert (archive.sessions_root / f"{session_id}.jsonl").read_text(encoding="utf-8") == "keep"
    assert MAX_CREATE_ATTEMPTS == 16


def test_restore_skips_bad_and_unknown_records_but_keeps_valid_messages(tmp_path: Path):
    archive = _archive(tmp_path)
    session = ChatSession()
    session.add_user_message("kept")
    session_id = archive.create(session, now=NOW, suffix_factory=lambda: "a1z9")
    archive.checkpoint(session, now=NOW)
    path = archive.sessions_root / f"{session_id}.jsonl"
    with path.open("a", encoding="utf-8") as file:
        file.write("not-json\n")
        file.write(json.dumps({"record_type": "unknown"}) + "\n")
        file.write(json.dumps({"record_type": "message", "message": {"role": "bad"}}) + "\n")

    restored = archive.restore(session_id, now=NOW)

    assert restored.session is not None
    assert [message.content for message in restored.session.messages] == ["kept"]
    assert restored.errors == ("session_record_invalid",)


def test_checkpoint_restores_optional_web_message_and_request_identity(tmp_path: Path):
    archive = _archive(tmp_path)
    session = ChatSession(session_id="20261020-120000-ab12")
    session.add_user_message("请求")
    session.messages.append(ChatMessage(
        role="assistant", content="最终回复", message_id="msg_final", request_id="request-1",
    ))
    session_id = archive.create(session, now=NOW, suffix_factory=lambda: "a1z9")
    archive.checkpoint(session, now=NOW)

    restored = archive.restore(session_id, now=NOW).session

    assert restored is not None
    final = restored.messages[-1]
    assert (final.message_id, final.request_id, final.content) == ("msg_final", "request-1", "最终回复")


@pytest.mark.parametrize(
    "messages, expected_contents",
    [
        ([ChatMessage("assistant", None, [ToolCall("call-1", "read_file")]), ChatMessage("user", "after")], []),
        ([ChatMessage("tool", "{}", tool_call_id="orphan"), ChatMessage("user", "after")], []),
        (
            [
                ChatMessage("user", "before"),
                ChatMessage("assistant", None, [ToolCall("call-1", "read_file"), ToolCall("call-2", "read_file")]),
                ChatMessage("tool", "{}", tool_call_id="call-1"),
                ChatMessage("user", "interrupt"),
            ],
            ["before"],
        ),
    ],
)
def test_restore_truncates_at_first_unpaired_tool_exchange(tmp_path: Path, messages, expected_contents):
    archive = _archive(tmp_path)
    session = ChatSession(messages=messages)
    session_id = archive.create(session, now=NOW, suffix_factory=lambda: "a1z9")
    archive.checkpoint(session, now=NOW)

    restored = archive.restore(session_id, now=NOW)

    assert restored.session is not None
    assert [message.content for message in restored.session.messages] == expected_contents
    assert restored.truncated is True
    assert "session_tool_pair_truncated" in restored.errors


def test_restore_marks_sessions_older_than_twenty_four_hours(tmp_path: Path):
    archive = _archive(tmp_path)
    session = ChatSession()
    session_id = archive.create(session, now=NOW, suffix_factory=lambda: "a1z9")

    restored = archive.restore(session_id, now=NOW + timedelta(hours=24))

    assert restored.session is not None
    assert restored.needs_time_span_reminder is True


def test_restore_rejects_cross_workspace_without_exposing_archive(tmp_path: Path):
    workspace_a = tmp_path / "workspace-a"
    workspace_b = tmp_path / "workspace-b"
    archive_a = _archive(tmp_path, workspace=workspace_a)
    session_id = archive_a.create(ChatSession(), now=NOW, suffix_factory=lambda: "a1z9")
    archive_b = _archive(tmp_path, workspace=workspace_b)

    restored = archive_b.restore(session_id, now=NOW)

    assert restored.session is None
    assert restored.errors == ("session_restore_failed",)


def test_cleanup_removes_only_valid_stale_nonactive_regular_archives(tmp_path: Path):
    archive = _archive(tmp_path)
    stale = ChatSession()
    stale_id = archive.create(stale, now=NOW - timedelta(days=31), suffix_factory=lambda: "aaaa")
    active = ChatSession()
    active_id = archive.create(active, now=NOW - timedelta(days=31), suffix_factory=lambda: "bbbb")
    bad = archive.sessions_root / "20260922-083015-cccc.jsonl"
    bad.write_text("not a metadata record", encoding="utf-8")
    directory = archive.sessions_root / "20260922-083015-dddd.jsonl"
    directory.mkdir()

    result = archive.cleanup_stale(active_session_id=active_id, now=NOW)

    assert result.removed_session_ids == (stale_id,)
    assert not (archive.sessions_root / f"{stale_id}.jsonl").exists()
    assert (archive.sessions_root / f"{active_id}.jsonl").exists()
    assert bad.exists()
    assert directory.exists()


def test_cleanup_skips_symbolic_links(tmp_path: Path):
    archive = _archive(tmp_path)
    archive.sessions_root.mkdir(parents=True)
    target = tmp_path / "outside.jsonl"
    target.write_text("keep", encoding="utf-8")
    link = archive.sessions_root / "20260922-083015-a1z9.jsonl"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("当前平台不允许测试符号链接")

    archive.cleanup_stale(now=NOW + timedelta(days=31))

    assert link.exists()
    assert target.read_text(encoding="utf-8") == "keep"


def test_webhook_receipts_recover_and_complete_atomically_with_session(tmp_path: Path):
    archive = _archive(tmp_path)
    session = ChatSession()
    session_id = archive.create(session, now=NOW, suffix_factory=lambda: "a1z9")
    key_hash = "a" * 64
    digest = "b" * 64
    receipt = {
        "body_digest": digest,
        "status": "running",
        "request_id": "c" * 32,
        "updated_at": NOW.isoformat(),
    }
    assert archive.reserve_webhook_receipt(session, key_hash, receipt, now=NOW) is None

    restarted = _archive(tmp_path)
    assert restarted.find_webhook_receipt(key_hash, now=NOW)[1]["status"] == "running"
    restarted.recover_running_webhook_receipts()
    assert restarted.find_webhook_receipt(key_hash, now=NOW)[1]["status"] == "outcome_unknown"

    session.add_user_message("webhook input")
    session.add_assistant_message("safe result")
    response = {"request_id": "c" * 32, "status": "completed", "answer": "safe result"}
    restarted.complete_webhook_receipt(session, key_hash, response, now=NOW)
    reopened = _archive(tmp_path)
    stored_session, stored = reopened.find_webhook_receipt(key_hash, now=NOW)
    assert stored_session == session_id
    assert stored["status"] == "completed" and stored["response"] == response
    restored = reopened.restore(session_id, now=NOW)
    assert [message.content for message in restored.session.messages] == ["webhook input", "safe result"]


def test_webhook_receipt_conflict_and_retention_are_fail_closed(tmp_path: Path):
    archive = _archive(tmp_path)
    session = ChatSession()
    archive.create(session, now=NOW, suffix_factory=lambda: "a1z9")
    key_hash = "d" * 64
    receipt = {
        "body_digest": "e" * 64,
        "status": "running",
        "request_id": "f" * 32,
        "updated_at": NOW.isoformat(),
    }
    assert archive.reserve_webhook_receipt(session, key_hash, receipt, now=NOW) is None
    replacement = {**receipt, "body_digest": "1" * 64, "request_id": "2" * 32}
    prior = archive.reserve_webhook_receipt(session, key_hash, replacement, now=NOW)
    assert prior is not None and prior[1]["body_digest"] == "e" * 64
    archive.mark_webhook_outcome_unknown(session.session_id, key_hash, now=NOW)
    assert archive.find_webhook_receipt(key_hash, now=NOW + timedelta(days=90))[1]["status"] == "outcome_unknown"


def test_completed_webhook_receipt_expires_after_thirty_days(tmp_path: Path):
    archive = _archive(tmp_path)
    session = ChatSession()
    archive.create(session, now=NOW, suffix_factory=lambda: "cdef")
    key_hash = "9" * 64
    receipt = {
        "body_digest": "8" * 64, "status": "running", "request_id": "7" * 32,
        "updated_at": NOW.isoformat(),
    }
    archive.reserve_webhook_receipt(session, key_hash, receipt, now=NOW)
    archive.complete_webhook_receipt(
        session, key_hash,
        {"request_id": "7" * 32, "status": "completed", "answer": "result"}, now=NOW,
    )
    assert archive.find_webhook_receipt(key_hash, now=NOW + timedelta(days=29)) is not None
    assert archive.find_webhook_receipt(key_hash, now=NOW + timedelta(days=31)) is None


def test_session_cleanup_preserves_unknown_webhook_receipt(tmp_path: Path):
    archive = _archive(tmp_path)
    session = ChatSession()
    old_time = NOW - timedelta(days=31)
    session_id = archive.create(session, now=old_time, suffix_factory=lambda: "d00d")
    key_hash = "6" * 64
    archive.reserve_webhook_receipt(session, key_hash, {
        "body_digest": "5" * 64, "status": "running", "request_id": "4" * 32,
        "updated_at": old_time.isoformat(),
    }, now=old_time)
    archive.mark_webhook_outcome_unknown(session_id, key_hash, now=old_time)

    result = archive.cleanup_stale(now=NOW)

    assert session_id not in result.removed_session_ids
    assert archive.find_webhook_receipt(key_hash, now=NOW + timedelta(days=365)) is not None


def test_webhook_receipt_scan_is_workspace_scoped_under_shared_user_root(tmp_path: Path):
    workspace_a = tmp_path / "workspace-a"
    workspace_b = tmp_path / "workspace-b"
    workspace_a.mkdir()
    workspace_b.mkdir()
    sessions_root = tmp_path / "home" / ".newcode" / "sessions"
    archive_a = SessionArchive(workspace_a, sessions_root=sessions_root)
    archive_b = SessionArchive(workspace_b, sessions_root=sessions_root)
    session_a, session_b = ChatSession(), ChatSession()
    archive_a.create(session_a, now=NOW, suffix_factory=lambda: "aaaa")
    archive_b.create(session_b, now=NOW, suffix_factory=lambda: "bbbb")
    key_hash = "3" * 64
    archive_a.reserve_webhook_receipt(session_a, key_hash, {
        "body_digest": "2" * 64, "status": "running", "request_id": "1" * 32,
        "updated_at": NOW.isoformat(),
    }, now=NOW)

    found = archive_a.find_webhook_receipt(key_hash, now=NOW)

    assert found is not None and found[0] == session_a.session_id
    assert archive_b.find_webhook_receipt(key_hash, now=NOW) is None
