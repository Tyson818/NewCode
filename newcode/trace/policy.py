"""只读本机登记。复用已有平台 ACL 校验，不读取项目配置或创建团队资源。"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from newcode.teams.paths import (
    _mkdir_private, canonical_directory, current_user_sid, reject_links, verify_private,
)


def _stamp(path):
    info = path.stat()
    if not info.st_ino:
        raise ValueError("unsafe_scope")
    return [os.path.normcase(str(path)), info.st_dev, info.st_ino,
            getattr(info, "st_birthtime_ns", info.st_ctime_ns if os.name == "nt" else None)]


def workspace_key(workspace: Path) -> str:
    return _workspace_key(canonical_directory(workspace))


def _workspace_key(root: Path) -> str:
    principal = current_user_sid() if os.name == "nt" else os.geteuid()
    parts = [os.name, principal, _stamp(root)]
    marker = root / ".git"
    reject_links(marker, missing=True)
    if marker.is_dir():
        parts.append(_stamp(marker))
    elif marker.is_file():
        with marker.open("rb") as src:
            pointer = src.read(4097)
        if len(pointer) > 4096 or not pointer.startswith(b"gitdir: "):
            raise ValueError("unsafe_scope")
        # 只接受本机规范路径，拒绝 UNC、重解析点和无法验证的工作树。
        target = Path(os.fsdecode(pointer[8:].strip()))
        if not target.is_absolute():
            target = root / target
        parts.extend([_stamp(marker), _stamp(canonical_directory(target))])
    return sha256(json.dumps(parts).encode()).hexdigest()


@dataclass(frozen=True)
class Binding:
    workspace: Path
    root: Path
    key: str
    instance: UUID
    epoch: int
    days: int
    budget: int
    prices: tuple = ()
    domain: str = "cli"
    reading: bool = False

    @property
    def database(self):
        return self.root / "workspaces" / self.instance.hex / (
            "trace.sqlite3" if self.domain == "cli" else f"trace-{self.domain}.sqlite3")

    def check(self, *, create=False):
        """仅写线程允许创建已经授权的子目录。"""
        if load_binding(self.workspace, domain=self.domain, reading=self.reading) != self or (create and self.reading):
            raise ValueError("unsafe_scope")
        db = self.database
        # 主路径逐段检查覆盖父目录。创建后重验，现存附属文件逐项检查。
        reject_links(db, missing=True)
        for path in (db.parent.parent, db.parent):
            if create and not path.exists():
                try:
                    _mkdir_private(path)
                except FileExistsError:
                    pass
                reject_links(path)
            verify_private(path)
        for suffix in ("", "-journal", "-wal", "-shm"):
            path = db.with_name(db.name + suffix)
            # lstat 不把悬空链接误当作缺失。
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            reject_links(path, missing=bool(suffix))
            if path.exists():
                if suffix in ("-wal", "-shm") or not path.is_file():
                    raise ValueError("unsafe_scope")
                try:
                    verify_private(path)
                except Exception:
                    if not suffix or path.exists():
                        raise
        return _stamp(db.parent)


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("unsafe_scope")
    return result


def _prices(rows):
    from .usage import MODELS
    if type(rows) is not list or len(rows) > 64:
        raise ValueError
    result = []
    for row in rows:
        if (set(row) != {"model","from_ns","until_ns","version","currency","rates"}
                or row["model"] not in MODELS or row["currency"] not in ("CNY","USD","EUR")
                or not all(type(row[k]) is int and 0 <= row[k] < 2**63
                           for k in ("from_ns","until_ns","version"))
                or not row["from_ns"] < row["until_ns"]):
            raise ValueError
        rates = row["rates"]
        if (set(rates) not in ({"input","output"}, {"hit","miss","output"})
                or not all(re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,8})?", v) for v in rates.values())):
            raise ValueError
        result.append((row["model"],row["from_ns"],row["until_ns"],row["version"],row["currency"],
                       tuple(sorted(rates.items()))))
    return tuple(result)


def load_binding(workspace: Path, *, domain="cli", reading=False) -> Binding | None:
    root = Path.home() / ".newcode" / "self-improvement"
    policy = root / "policy.json"
    if not policy.is_file():
        return None
    workspace = canonical_directory(workspace)
    reject_links(policy)
    resolved = root.resolve(strict=True)
    if resolved.is_relative_to(workspace) or workspace.is_relative_to(resolved):
        raise ValueError("unsafe_scope")
    for path in (root.parent, root, policy):
        verify_private(path)
    with policy.open("rb") as src:
        raw = src.read(65537)
    if len(raw) > 65536:
        raise ValueError("unsafe_scope")
    config = json.loads(raw, object_pairs_hook=_unique)
    prices = _prices(config.pop("prices", []))
    if (set(config) != {"version", "trace_enabled", "bindings"}
            or type(config["version"]) is not int or config["version"] != 1
            or type(config["trace_enabled"]) is not bool or (not reading and not config["trace_enabled"]) or type(config["bindings"]) is not list):
        return None
    # 本次读取已逐段检查原路径。只复用本次解析结果，不跨批缓存授权。
    key = _workspace_key(workspace)
    seen, instances = set(), set()
    match = None
    for entry in config["bindings"]:
        readers = entry.pop("read_origins", [])
        origins = entry.get("origins")
        for group in (origins, readers):
            if (type(group) is not list or len(group) != len(set(group))
                    or not set(group) <= {"cli", "web", "webhook"}):
                raise ValueError("unsafe_scope")
        if set(entry) != {"key", "instance", "epoch", "origins", "days", "budget"}:
            raise ValueError("unsafe_scope")
        instance = UUID(hex=entry["instance"])
        epoch, days, budget = entry["epoch"], entry["days"], entry["budget"]
        if (instance.version != 4 or instance.hex != entry["instance"] or instance in instances
                or entry["key"] in seen
                or not all(type(v) is int for v in (epoch, days, budget))
                or not 1 <= epoch < 2**63 or not 1 <= days <= 14 or not 0 < budget <= 100 << 20):
            raise ValueError("unsafe_scope")
        seen.add(entry["key"])
        instances.add(instance)
        if key == entry["key"] and domain in (readers if reading else origins):
            match = Binding(workspace, root, key, instance, epoch, days, budget, prices, domain, reading)
    return match
