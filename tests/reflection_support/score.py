"""独立读数。只读冻结分配与测量行，不加载产品规则。"""
from collections import Counter
from . import lines


def recount(records):
    rows = {n: cols for n, *cols in (line.split() for line in lines("oracle"))}
    assert len(rows) == len(records) == 64 and rows.keys() == records.keys()
    counts = Counter()
    matrix = Counter()
    wrong = []
    for n, (want, rule, cause, advice) in rows.items():
        row = records[n]
        actual = row["outcome"]
        matrix[want, actual] += 1
        counts["route"] += actual == want
        if actual != want:
            wrong.append((n, want, actual))
        expected = want in ("candidate", "abstained")
        counts["required_analysis"] += expected
        counts["analyzed"] += expected and row["entered"]
        counts["unnecessary"] += not expected and row["entered"]
        if cause != "-":
            counts["identifiable"] += 1
            counts["cause"] += row.get("cause") == cause and row.get("grounded", False)
        counts["claims"] += row["claims"]
        counts["unsupported"] += row["unsupported"]
        counts["stable"] += row["stable"]
        if actual == "candidate":
            counts["generated"] += 1
            valid = (want == actual and row["rule"] == rule and row["recommend"] == advice
                     and row["cause"] == cause and row["valid"] and not row["unsupported"])
            counts["correct"] += valid
            counts["incorrect"] += not valid
            counts[rule] += valid
    return counts, sorted(matrix.items()), wrong
