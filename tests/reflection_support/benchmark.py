"""独立运行，输出按分配逐行复算的非内容测量。"""
from collections import defaultdict
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
import json

from pytest import MonkeyPatch

from newcode.reflection.service import ReflectionHost
from reflection_support.factory import execute, setup, sample
from reflection_support.lab import consume, install, sandbox


def stats(xs):
    ordered = sorted(xs)
    return [len(xs), *(round(ordered[ceil(q*len(xs))-1], 3) for q in (.5, .95, 1))]


def run(root, mp, repeats=50):
    b, _ = setup(root, mp)
    config = b.root / "reflection-policy.json"
    raw_policy = json.loads(config.read_text())
    host = None
    install(mp)
    modes = ["baseline", "off", "manual_idle", "auto"]
    series = defaultdict(list)
    cases = ["chat", "repeat many", "repair many", "denied"]
    try:
        for n in range(-5, repeats):
            for case in cases:
                facts = {}
                elapsed = {}
                measures = {}
                for mode in modes[n%4:]+modes[:n%4]:
                    if host:
                        host.close()
                        host = None
                    if mode != "baseline":
                        raw_policy["bindings"][0]["mode"] = "manual" if mode == "manual_idle" else mode
                        config.write_text(json.dumps(raw_policy))
                        host = ReflectionHost.open(b.workspace)
                        assert (host is None) == (mode == "off")
                    record = {}
                    raw = execute(b, case, record)
                    elapsed[mode] = record.pop("elapsed")
                    facts[mode] = record
                    if mode != "auto":
                        continue
                    # 每次独立装配，确保基准和关闭组没有运行中的反思线程。
                    t = monotonic()
                    data = sample(b, case, raw)
                    job = sandbox(host, data)
                    measures["prepare"] = (monotonic()-t)*1000
                    assert data.size < 256*1024
                    t = monotonic()
                    submitted = host.try_submit(job)
                    measures["submit"] = (monotonic()-t)*1000
                    elapsed[mode] += measures["submit"]
                    assert submitted.outcome == "queued", submitted
                    result = consume(host, job)
                    measures.update(worker=result.elapsed_ms, queue=result.queue_ms,
                                    analysis=result.analysis_ms, total=(monotonic()-t)*1000)
                    assert result.report.outcome == {"chat":"skipped", "denied":"diagnostic"}.get(
                        case, "candidate"), result.report.outcome
                    assert not (result.requests or result.input_tokens or result.output_tokens)
                assert all(x == facts["baseline"] for x in facts.values()), case
                if n >= 0:
                    for k in modes[1:]:
                        measures[k+"_delta"] = elapsed[k]-elapsed["baseline"]
                    for k,v in {**elapsed,**measures}.items():
                        series[k].append(v)
                    print(json.dumps([n, case, elapsed, measures]), flush=True)
        print(json.dumps({k:stats(v) for k,v in series.items()}))
    finally:
        if host:
            host.close()


if __name__ == "__main__":
    with TemporaryDirectory() as d, MonkeyPatch.context() as mp:
        run(Path(d), mp)
