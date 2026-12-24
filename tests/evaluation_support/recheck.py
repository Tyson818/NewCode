"""仅复算本机已知摘要的合成批次，逐条还原白名单字段，不打开原始数据库。"""
from hashlib import sha256
import json
from pathlib import Path
import sys
from uuid import UUID
from zipfile import ZipFile

from newcode.evaluation.contracts import (Action, CheckReceipt, Criterion, GoalContract,
                                          RunManifest, ReceiptSeal, canonical, digest)
from newcode.evaluation.evidence import Observations, assemble
from newcode.evaluation.rules import evaluate
from newcode.trace.reader import TaskSnapshot, TraceSlice
from newcode.trace.types import TraceEvent, Identity
from newcode.trace.privacy import validate
from .recount import recount


def snapshot(data):
    streams = []
    for row in data["streams"]:
        i = dict(row["identity"])
        for k in ("scope_id","session_ref","task_id","run_id","turn_id","trace_id"):
            i[k] = UUID(i[k])
        i["constraints"] = tuple(i["constraints"])
        events = []
        for e in row["events"]:
            event = dict(e, trace_id=UUID(e["trace_id"]), event_id=UUID(e["event_id"]),
                         fields=validate(e["kind"], e["fields"]))
            events.append(TraceEvent(**event))
        streams.append(TraceSlice(Identity(**i), tuple(events), row["integrity"],
                                  tuple(row["required"]), row["foreground"]))
    return TaskSnapshot(data["instance"], data["epoch"], tuple(streams), (0,0))


def packet(host):
    m = host["manifest"]
    g = host["goal"]
    goal = GoalContract(**dict(g, criteria=tuple(Criterion(**dict(c, checks=tuple(c["checks"])))
                                                 for c in g["criteria"])))
    # 旧合成包仅有条目重数。只允许在已核对整包摘要的测试通道内重建诊断输入。
    issued = m.get("issued", ())
    if issued and type(issued[0]) is int:
        from collections import Counter
        if Counter(issued) != Counter(r["key"] for r in host["receipts"]):
            raise ValueError("incomplete_legacy_archive")
        issued = ()
    seal = RunManifest(**dict(m, turns=tuple(map(tuple,m["turns"])), required=tuple(m["required"]),
                              issued=tuple(ReceiptSeal(**row) for row in issued)))
    checks = tuple(CheckReceipt(**dict(r, checks=tuple(r["checks"]))) for r in host["receipts"])
    actions = tuple(Action(**dict(a, checks=tuple(a["checks"]) if a.get("checks") is not None else None))
                    for a in host["actions"])
    return Observations(goal, seal, checks, actions)


def check(path, expected):
    with Path(path).open("rb") as file:
        if sha256(file.read()).hexdigest() != expected:
            raise ValueError("archive_changed")
        file.seek(0)
        with ZipFile(file) as archive:
            meta = json.loads(archive.read("manifest.json"))
            result = json.loads(archive.read("summary.json"))
            if result["manifest"] != digest(meta) or result["failures"]:
                raise ValueError("invalid_batch")
            ledger = []
            for n, row in enumerate(meta["plan"]):
                data = json.loads(archive.read(f"rows/{n}.json"))
                report = evaluate(assemble(snapshot(data), (packet(data["host"]),)))
                if canonical(report) != canonical(data["report"]) or row["id"] != data["probe"]["id"]:
                    raise ValueError("report_mismatch")
                ledger.append(data["probe"])
            summary = recount(meta["plan"], ledger)
            if any(result["summary"][k] != v for k,v in summary.items()):
                raise ValueError("recount")
            return len(ledger)


if __name__ == "__main__":
    print(check(*sys.argv[1:]))
