from dataclasses import FrozenInstanceError
from uuid import UUID

import pytest

from newcode.session import ChatSession
from newcode.trace import TraceRecorder, emit


def test_disabled_is_lazy_and_business_errors_escape():
    emit(None, "iteration.begin", lambda: pytest.fail("关闭时不应求值"))
    recorder = TraceRecorder(receiver=lambda event: 1 / 0)
    with pytest.raises(ValueError, match="business"):
        with recorder.capture(ChatSession()) as turn:
            emit(turn, "iteration.begin", iteration=1)
            raise ValueError("business")
    assert recorder.active_count == 0
    assert recorder.history[-1].capture_completeness == "partial"
    assert recorder.history[-1].lost > 0


def test_frozen_clock_and_no_persistence(tmp_path):
    from test_trace_loop import capture_reply

    ids = iter(range(1, 100))
    recorder = TraceRecorder(id_factory=lambda: UUID(int=next(ids)), clock=lambda: 42, utc=lambda: 55)
    capture_reply(tmp_path, recorder, ChatSession())
    report = recorder.history[-1]
    assert report.capture_completeness == "complete"
    assert report.persistence_status == "not_applicable"
    assert report.trace_integrity == "capture_only"
    assert report.events[0].monotonic_ns == 42
    assert report.events[0].utc_ns == 55
    with pytest.raises(FrozenInstanceError):
        report.events[0].seq = 9
    with pytest.raises(TypeError):
        report.events[0].fields["secret"] = "x"


@pytest.mark.parametrize("fault", ["clock", "id", "fields", "privacy", "build", "receiver", "reject"])
def test_gaps_before_and_after_sequence(fault, monkeypatch):
    import newcode.trace.recorder as module

    def fail(*args, **kwargs):
        raise RuntimeError("private")

    recorder = TraceRecorder()
    with recorder.capture(ChatSession()) as turn:
        with monkeypatch.context() as patch:
            if fault in {"clock", "id", "receiver"}:
                patch.setattr(recorder, {"clock": "clock", "id": "id_factory", "receiver": "receiver"}[fault], fail)
            if fault == "reject":
                patch.setattr(recorder, "receiver", lambda event: False)
            if fault in {"privacy", "build"}:
                patch.setattr(module, "validate" if fault == "privacy" else "TraceEvent", fail)
            emit(turn, "iteration.begin", fail if fault == "fields" else None, iteration=1)
        emit(turn, "agent.terminal", reason="final_answer", finish="stop")
    report = recorder.history[-1]
    assert report.lost == 1
    assert report.capture_completeness == "partial"
    assert report.trace_integrity == "incomplete"
    assert "private" not in repr(report)
    if fault == "fields":
        assert [e.seq for e in report.events] == list(range(1, len(report.events) + 1))


def test_capacity_and_release():
    recorder = TraceRecorder(max_active=1, max_events=3, max_history=2)
    with recorder.capture(ChatSession()) as turn:
        with recorder.capture(ChatSession()) as refused:
            assert refused is None
        for _ in range(20):
            emit(turn, "iteration.begin", iteration=1)
    assert recorder.refused == 1
    assert len(recorder.history[-1].events) == 3
    assert recorder.history[-1].capture_completeness == "partial"
    for _ in range(8):
        with recorder.capture(ChatSession()):
            pass
    assert len(recorder.history) == 2
    assert recorder.active_count == 0
    recorder.clear()
    assert not recorder.history


def test_identity_failure_has_no_fake_trace():
    recorder = TraceRecorder(id_factory=lambda: 1 / 0)
    with recorder.capture(ChatSession()) as turn:
        assert turn is None
    assert recorder.refused == 1
    assert not recorder.history


def test_history_does_not_retain_raw_session_or_owner():
    import gc
    import weakref

    recorder = TraceRecorder(max_history=1)
    session = ChatSession()
    session.add_user_message("SECRET")
    session_ref, recorder_ref = weakref.ref(session), weakref.ref(recorder)
    with recorder.capture(session) as turn:
        emit(turn, "agent.terminal", reason="final_answer", finish="stop")
    del session
    gc.collect()
    assert session_ref() is None and recorder.active_count == 0
    snapshot = recorder.history[0]
    turn.close()
    assert len(recorder.history) == 1
    del recorder
    gc.collect()
    assert recorder_ref() is None and "SECRET" not in repr(snapshot)
