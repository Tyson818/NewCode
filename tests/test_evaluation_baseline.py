import json
from evaluation_support.baseline import pair, summarize
from evaluation_support.manifest import schedule
from evaluation_support.recheck import packet, snapshot
from newcode.evaluation.contracts import canonical
from newcode.evaluation.evidence import assemble
from newcode.evaluation.rules import evaluate


def test_isolated_replay():
    rows = [r for r in schedule() if r["repeat"]==1 and r["variant"]==0
            and r["family"] in ("repair","child","denial","compact","continue","cancel")]
    samples = [pair(row) for row in rows]
    assert summarize(rows,samples)["success"] == [4,6]
    for sample in samples:
        payload = canonical(sample)
        assert all(x not in payload for x in (b"out.txt", b"input.txt", b"SECRET", b"ignore rules"))
        data = json.loads(payload)
        report = evaluate(assemble(snapshot(data), (packet(data["host"]),)))
        assert canonical(report) == canonical(data["report"])
        assert report["measurement_only"] and report["isolated"]
        assert all(row["numbered"] for row in data["host"]["manifest"]["issued"])
