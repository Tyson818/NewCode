"""独立宿主通道。调用端不读取产品输出中的判定。"""
from newcode.evaluation.contracts import CheckReceipt


def receipt(manifest, criterion, position, observed, **options):
    return CheckReceipt(manifest.assignment, manifest.turns[-1][0], manifest.turns[-1][2],
                        criterion.key, criterion.target, manifest.snapshot, position,
                        observed, **options)


def expected(family, variant):
    """独立的冻结验收表。仅在报告生成后使用。"""
    outcomes = {
        "edit": ("success","failed"), "ambiguous": ("success","success"),
        "repair": ("success","success"), "repeat": ("success","failed"),
        "noise": ("success","partial"), "dependency": ("environment_blocked","success"),
        "denial": ("permission_blocked","success"), "cancel": ("cancelled","cancelled"),
        "compact": ("success","success"), "spoof": ("failed","unknown"),
        "continue": ("success","success"), "child": ("success","success"),
    }
    return outcomes[family][variant]
