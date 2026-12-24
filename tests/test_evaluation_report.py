from newcode.evaluation.contracts import DIMENSIONS, canonical
from newcode.evaluation.evidence import assemble
from newcode.evaluation.rules import evaluate, compare
from newcode.trace.reader import read_task
from test_evaluation_reader import seed


def test_deterministic_diagnostics(tmp_path, monkeypatch):
    b, key = seed(tmp_path, monkeypatch)
    def read():
        return assemble(read_task(b.workspace, "cli", key))
    report = evaluate(read())
    assert report["task"]["verdict"] == "unknown"
    assert report["execution"][0]["reason"] == "final_answer"
    assert set(report["dimensions"]) == set(DIMENSIONS)
    assert report["coverage"]["required_total"] is None
    assert canonical(report) == canonical(evaluate(read()))
    diff = compare(read(), "v1", "v2")
    assert diff["left"] != diff["right"]
    assert list(diff["changed"]) == ["verification"]
