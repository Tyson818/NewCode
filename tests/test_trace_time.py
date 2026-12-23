from newcode.trace import TraceRecorder, flows
from newcode.trace.usage import durations
from test_trace_loop import fields


def test_intervals_and_maintenance():
    assert durations([(0,80),(20,100)]) == {"work_ns":160,"union_ns":100}
    rec = TraceRecorder()
    with flows.flow("compact_manual", recorder=rec):
        pass
    report, = rec.history
    assert report.capture_completeness == "complete"
    assert fields(report,"flow.begin")[0]["purpose"] == "compact_manual"
    assert not fields(report,"agent.terminal")
