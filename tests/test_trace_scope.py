import json
from pathlib import Path
from uuid import uuid4

import pytest

from newcode.trace import policy
from newcode.teams.paths import _mkdir_private


def authorize(tmp_path, monkeypatch, count=1, **options):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    root = home / ".newcode" / "self-improvement"
    for path in (root.parent, root):
        _mkdir_private(path)
    entries, spaces = [], []
    for n in range(count):
        space = tmp_path / str(n)
        space.mkdir()
        spaces.append(space)
        entries.append(dict(key=policy.workspace_key(space), instance=uuid4().hex,
                            epoch=1, origins=["cli"], days=14, budget=100 << 20))
        entries[-1].update(options)
    path = root / "policy.json"
    path.write_text(json.dumps(dict(version=1, trace_enabled=True, bindings=entries)))
    path.chmod(0o600)
    return [policy.load_binding(space) for space in spaces]


def test_scope(tmp_path, monkeypatch):
    a, b = authorize(tmp_path, monkeypatch, 2)
    assert a.database != b.database and not a.database.parent.exists()
    a.workspace.rename(tmp_path / "old")
    a.workspace.mkdir()
    assert policy.load_binding(a.workspace) is None
    assert policy.load_binding(b.workspace) == b


def test_worktrees(tmp_path):
    ids = set()
    for name in ("a", "b"):
        root, admin = tmp_path / name, tmp_path / "git" / "worktrees" / name
        root.mkdir()
        admin.mkdir(parents=True)
        (root / ".git").write_text("gitdir: " + str(admin))
        ids.add(policy.workspace_key(root))
    assert len(ids) == 2


def test_policy_link_and_acl(tmp_path, monkeypatch):
    a, = authorize(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        policy.load_binding(a.root)
    path = a.root / "policy.json"
    (tmp_path / "alias").hardlink_to(path)
    with pytest.raises(Exception):
        policy.load_binding(a.workspace)
    (tmp_path / "alias").unlink()
    monkeypatch.setattr(policy, "verify_private", lambda p: (_ for _ in ()).throw(PermissionError()))
    with pytest.raises(PermissionError):
        policy.load_binding(a.workspace)
