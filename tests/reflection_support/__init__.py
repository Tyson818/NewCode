"""T3 隔离验证。禁止在产品包导入。"""
from hashlib import sha256
from pathlib import Path

FROZEN = {
    "oracle": "420fae9a30410e9f0db504d0c0335acD220288060482a04f548711451eb0b736".lower(),
    "scenarios": "e758352f45034df4d63638c3682782c9ecea505199b18f9cf990c69b84ded004",
    "protocol": "6cc6cd0b225e058bafe89a77cc08079fbac4c9f58f1e8ce8514b03468d5a2953",
}


def lines(name):
    data = Path(__file__).with_name(name + ".txt").read_bytes().replace(b"\r\n", b"\n")
    assert sha256(data).hexdigest() == FROZEN[name]
    return data.decode().splitlines()
