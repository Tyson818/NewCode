"""只在测试内装配的预览宿主。测试材料不能经生产 begin 获准。"""
from time import monotonic, sleep

from newcode.reflection import service
from newcode.reflection.contracts import Grant
from newcode.reflection.source import _review


def sandbox(host, data):
    grant = Grant(data.first, data.commitments[0].goal, data.provenance, data.generation, monotonic()+60)
    job = service.Job(grant, data)
    with host._lock:
        host._grants[grant] = data.key
        host._jobs[job] = data.key
    return job


def install(monkeypatch):
    # 替换测试进程取证入口，不创建任何业务来源许可。
    monkeypatch.setattr(service, "inspect", lambda access, data: _review(access.binding, data))


def consume(host, job):
    end = monotonic()+8
    while monotonic() < end:
        value = host.take(job)
        if value is not None:
            return value
        sleep(.005)
    raise AssertionError(host.health())
