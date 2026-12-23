import pytest

from newcode.session import ChatSession
from newcode.trace import TraceRecorder, emit
from newcode.trace.privacy import proposal


def test_omitted_content_does_not_mean_capture_failed(tmp_path):
    from test_trace_loop import capture_reply

    recorder = TraceRecorder()
    capture_reply(tmp_path, recorder, ChatSession(), constraints=("read_only", "SECRET"))
    report = recorder.history[-1]
    assert "SECRET" not in repr(report)
    assert report.identity.constraints == ("read_only",)
    assert report.identity.semantics == "not_retained"
    assert report.capture_completeness == "complete"


@pytest.mark.parametrize("bad", [
    {"iteration": True}, {"iteration": -1}, {"iteration": 2**100},
    {"iteration": 1, "text": {"Authorization": "SECRET"}}, {"iteration": "SECRET"},
])
def test_reject_unknown_and_malformed_fields(bad):
    recorder = TraceRecorder()
    with recorder.capture(ChatSession()) as turn:
        emit(turn, "iteration.begin", **bad)
    assert recorder.history[-1].lost
    assert "SECRET" not in repr(recorder.history)


def test_untrusted_source_and_tool_shape():
    with pytest.raises(ValueError):
        TraceRecorder(origin="webhook")
    from newcode.tools.types import ToolCall
    call = ToolCall("SECRET", "SECRET", {"password": "SECRET", "path": "SECRET"}, "SECRET")
    assert proposal(call)["tool"] == "other"
    assert "SECRET" not in repr(proposal(call))
