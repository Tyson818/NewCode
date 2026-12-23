from newcode.session import ChatSession
from newcode.subagents.manager import SubAgentManager, WorkerResult
from newcode.trace import flows, TraceRecorder, usage
from newcode.providers.base import TextDelta
from test_trace_loop import fields
from test_trace_permissions import make_loop


def test_queued_child_identity(tmp_path):
    observed = []
    def worker(task):
        loop, _ = make_loop(tmp_path, [[TextDelta("answer")]])
        observed.extend(flows.child_events(loop, "private", task.trace_ticket))
        return WorkerResult(summary="private")
    r = TraceRecorder()
    session = ChatSession()
    with SubAgentManager(worker) as manager:
        scope = manager.open_session("test")
        with flows.flow("skill", recorder=r) as parent:
            item = manager.start(scope, "private")
        with flows.flow("skill", recorder=r):
            manager.wait(scope, item.task_id, timeout_seconds=4)
    assert observed[-1].content == "answer"
    child, = (c for c in r.history if fields(c, "relation"))
    assert fields(child,"relation")[0]["parent"] == parent.identity.trace_id.hex
    assert child.capture_completeness == "complete"
    assert "private" not in repr(r.history)
