from __future__ import annotations

import hashlib
from pathlib import Path
import stat
from types import SimpleNamespace

import pytest

from newcode.skills.discovery import SkillDiscovery


def _entry(name: str = "package") -> str:
    return f"---\nname: {name}\ndescription: A directory skill.\ntools:\n- read_file\nmode: shared\n---\n\nbody\n"


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_directory_skill_uses_skill_md_and_indexes_safe_relative_resources(tmp_path: Path):
    workspace = tmp_path / "workspace"
    package = workspace / ".newcode" / "skills" / "package"
    _write(package / "SKILL.md", _entry())
    _write(package / "templates" / "message.txt", "hello")
    _write(package / "references" / "guide.md", "guide")

    catalog = SkillDiscovery(tmp_path / "builtin").discover(workspace, user_home=tmp_path / "home")

    skill = catalog.skills[0]
    assert skill.entry == package / "SKILL.md"
    assert [resource.relative_path for resource in skill.resources] == [
        "references/guide.md",
        "templates/message.txt",
    ]
    assert all(not Path(resource.relative_path).is_absolute() and ".." not in resource.relative_path for resource in skill.resources)


def test_symbolic_link_resource_rejects_only_unsafe_package(tmp_path: Path):
    workspace = tmp_path / "workspace"
    skills = workspace / ".newcode" / "skills"
    package = skills / "package"
    _write(package / "SKILL.md", _entry())
    _write(skills / "valid.md", "---\nname: valid\ndescription: Valid skill.\ntools:\n- read_file\nmode: shared\n---\nbody")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    try:
        (package / "escape.txt").symlink_to(outside)
    except OSError:
        pytest.skip("当前平台不允许测试符号链接")

    catalog = SkillDiscovery(tmp_path / "builtin").discover(workspace, user_home=tmp_path / "home")

    assert [skill.frontmatter.name for skill in catalog.skills] == ["valid"]
    assert [item.code for item in catalog.diagnostics] == ["skill_resource_unsafe"]


def test_directory_without_safe_skill_md_is_isolated(tmp_path: Path):
    workspace = tmp_path / "workspace"
    _write(workspace / ".newcode" / "skills" / "missing" / "readme.md", "not an entry")

    catalog = SkillDiscovery(tmp_path / "builtin").discover(workspace, user_home=tmp_path / "home")

    assert catalog.skills == ()
    assert catalog.diagnostics == ()


def test_refresh_uses_current_bytes_for_metadata_and_digest(tmp_path):
    workspace = tmp_path / "workspace"
    path = workspace / ".newcode" / "skills" / "package" / "SKILL.md"
    path.parent.mkdir(parents=True)
    discovery = SkillDiscovery(tmp_path / "builtin")
    for name, newline in (("first", "\r\n"), ("other", "\n")):
        raw = _entry(name).replace("\n", newline).encode()
        path.write_bytes(raw)
        item, = discovery.discover(workspace, user_home=tmp_path / "home").skills
        assert item.digest == hashlib.sha256(raw).hexdigest()
        assert item.frontmatter.name == name


def test_resource_link_mode_is_rejected_without_following(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    package = workspace / ".newcode" / "skills" / "package"
    _write(package / "SKILL.md", _entry())
    resource = package / "link"
    _write(resource, "fixture")
    original = Path.lstat

    def lstat(path):
        return SimpleNamespace(st_mode=stat.S_IFLNK) if path == resource else original(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    result = SkillDiscovery(tmp_path / "builtin").discover(workspace, user_home=tmp_path / "home")
    assert not result.skills and [d.code for d in result.diagnostics] == ["skill_resource_unsafe"]
