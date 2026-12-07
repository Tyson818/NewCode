"""Loopback、Host、Origin 与进程级 token 安全校验。"""

from __future__ import annotations

import secrets


def new_access_token() -> str:
    return secrets.token_urlsafe(32)


def token_matches(expected: str, supplied: str) -> bool:
    return bool(supplied) and secrets.compare_digest(expected, supplied)


def valid_web_origin(*, host: str | None, origin: str | None, port: int, dev_origin: str | None = None) -> bool:
    expected_host = f"127.0.0.1:{port}"
    expected_origin = f"http://{expected_host}"
    if host != expected_host or not origin:
        return False
    return origin == expected_origin or (dev_origin is not None and origin == dev_origin)
