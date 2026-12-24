"""隔离宿主在开轮时登记身份，禁止从结果倒推预期成员。"""
from newcode.evaluation.contracts import RunManifest, digest


def seal(binding, assignment, identities, snapshot, cutoff, **options):
    first = identities[0]
    scope = digest((binding.instance.hex, binding.epoch, first.origin, first.scope_id,
                    first.session_ref, first.generation, first.task_id, first.temporary_session))
    return RunManifest(assignment, scope, tuple(
        (i.run_id.hex, i.trace_id.hex, i.goal_rev) for i in identities), snapshot, cutoff, **options)
