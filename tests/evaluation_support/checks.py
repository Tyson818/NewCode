"""独立宿主通道。调用端不读取产品输出中的判定。"""
from newcode.evaluation.contracts import CheckReceipt


def receipt(manifest, criterion, position, observed, **options):
    return CheckReceipt(manifest.assignment, manifest.turns[-1][0], manifest.turns[-1][2],
                        criterion.key, criterion.target, manifest.snapshot, position,
                        observed, **options)
