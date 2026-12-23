from types import SimpleNamespace

from newcode.config import AppConfig
from newcode.providers.deepseek import DeepSeekProvider
from newcode.trace import TraceRecorder, usage
from newcode.trace.policy import _prices
from test_trace_review import writing_loop
from test_trace_loop import fields


def test_actual_sdk_usage(tmp_path):
    calls = []
    def create(**kwargs):
        calls.append(kwargs)
        data = dict(prompt_tokens=100, completion_tokens=20, total_tokens=120,
                    prompt_cache_hit_tokens=60, prompt_cache_miss_tokens=40,
                    completion_tokens_details={"reasoning_tokens": 5})
        return iter([dict(choices=[dict(delta={"content":"ok"}, finish_reason="stop")], usage=data),
                     SimpleNamespace(choices=[], usage=SimpleNamespace(**data)), dict(choices=[], usage=None)])
    loop, _, _ = writing_loop(tmp_path)
    loop.provider = DeepSeekProvider(AppConfig(model="deepseek-chat"), "offline",
                                    SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    r = TraceRecorder()
    with r.capture(loop.session) as t:
        answer = list(loop.run("secret", trace=t))
    assert answer[-1].content == "ok" and len(calls) == 1 and "stream_options" not in calls[0]
    end, = fields(r.history[-1], "request.end")
    assert [end[k] for k in usage.TOKENS] == [100,20,120,60,40,5]
    assert r.history[-1].capture_completeness == "complete"
    for rates, expected in [({"hit":"1","miss":"2","output":"5"},"0.00024"),
                            ({"input":"1","output":"5"},"0.0002")]:
        prices = _prices([dict(model="deepseek-chat", from_ns=0, until_ns=9, version=1, currency="CNY", rates=rates)])
        assert usage.cost(end, "deepseek-chat", prices, 1)["estimated_cost"] == expected


def test_missing_conflict():
    acc = usage.Accumulator()
    assert acc.result() == {"quality":"missing"}
    acc.update({"prompt_tokens":0})
    assert acc.result() == {"input":0,"quality":"partial"}
    acc.update({"completion_tokens":1, "total_tokens":1})
    assert acc.result()["quality"] == "actual"
    acc.update({"prompt_tokens":True,"total_tokens":2})
    assert acc.result() == {"output":1,"quality":"conflict"}


def test_search_nonstream_and_interrupted(tmp_path):
    from newcode.trace import flows

    class Client:
        def __init__(self):
            self.chat = SimpleNamespace(completions=self)
            self.calls = []
        def with_options(self, **kwargs):
            return self
        def create(self, **kwargs):
            self.calls.append(kwargs)
            sample = dict(choices=[dict(delta={"content":"first"})], usage=dict(prompt_tokens=10))
            return iter([sample,sample]) if kwargs["stream"] else sample
    client = Client()
    provider = DeepSeekProvider(AppConfig(model="deepseek-chat"), "offline", client)
    r = TraceRecorder()
    with flows.flow("compact_manual", recorder=r):
        stream = provider.stream_chat([])
        assert not client.calls
        next(stream)
        stream.close()
        provider.search_web("SECRET")
    assert len(client.calls) == 2
    assert [f["purpose"] for f in fields(r.history[-1],"request.begin")] == ["compact_manual","search"]
    assert [f["state"] for f in fields(r.history[-1],"request.end")] == ["interrupted","ok"]
    assert usage.totals(r.history[-1].events)["total_missing"] == 2
