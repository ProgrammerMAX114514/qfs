# Copyright 2026 ProgrammerMAX
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from qfs import __version__, cli, versioning

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_version_mapping_roundtrip_and_invalid_forms() -> None:
    assert versioning.is_canonical_version("0.1.0b0")
    assert versioning.parse_version("0.1.0b0").canonical() == "0.1.0b0"
    assert versioning.canonical_from_tag("0.1.0-beta") == "0.1.0b0"
    assert versioning.canonical_from_tag("0.1.0-beta.1") == "0.1.0b1"
    assert versioning.canonical_from_tag("0.2.0-rc.1") == "0.2.0rc1"
    assert versioning.canonical_from_tag("0.2.0") == "0.2.0"
    assert versioning.tag_from_version("0.1.0b0") == "0.1.0-beta"
    assert versioning.tag_from_version("0.1.0b1") == "0.1.0-beta.1"
    assert versioning.tag_from_version("0.2.0rc1") == "0.2.0-rc.1"
    assert versioning.tag_from_version("0.2.0") == "0.2.0"
    for tag in (
        "0.1.0-beta",
        "0.1.0-beta.2",
        "0.2.0-rc.1",
        "1.0.0",
    ):
        assert (
            versioning.tag_from_version(
                versioning.canonical_from_tag(tag)
            )
            == tag
        )
    for bad_tag in (
        "v0.1.0",
        "0.1.0_beta",
        "01.2.3",
        "0.1.0-beta.0",
        "0.1.0-pre",
        "1.2",
        "0.1.0-beta-1",
    ):
        with pytest.raises(ValueError):
            versioning.canonical_from_tag(bad_tag)
    for bad_version in (
        "0.1.0-beta",
        "0.1.0b01",
        "01.0.0b0",
        "0.1.0a1",
        "0.1.0.post1",
        "0.1.0.dev0",
        "",
    ):
        assert not versioning.is_canonical_version(bad_version)
        with pytest.raises(ValueError):
            versioning.parse_version(bad_version)


def test_version_source_is_unique_and_pyproject_is_dynamic() -> None:
    assert versioning.is_canonical_version(__version__)
    assert versioning.parse_version(__version__).pre_kind == "b"
    init_text = (REPO_ROOT / "src" / "qfs" / "__init__.py").read_text(
        encoding="utf-8"
    )
    assert f'__version__ = "{__version__}"' in init_text
    project = tomllib.loads(
        (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    metadata = project["project"]
    assert metadata["dynamic"] == ["version"]
    assert "version" not in metadata
    assert project["tool"]["hatch"]["version"]["path"] == (
        "src/qfs/__init__.py"
    )
    # No duplicate hardcoded product version outside the single source and
    # release documentation that is checked separately.
    pattern = re.compile(
        r"""^version\s*=\s*["']\d+\.\d+\.\d+(?:[a-z]+\d+)?["']""",
        re.MULTILINE,
    )
    assert not pattern.search(
        (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )


def test_find_git_root_supports_directory_and_gitfile(tmp_path) -> None:
    repo = tmp_path / "repo"
    nested = repo / "a" / "b"
    nested.mkdir(parents=True)
    assert versioning.find_git_root(nested) is None
    (repo / ".git").mkdir()
    assert versioning.find_git_root(nested) == repo.resolve()
    assert versioning.find_git_root(repo / ".git") == repo.resolve()
    other = tmp_path / "worktree"
    (other / "nested").mkdir(parents=True)
    (other / ".git").write_text("gitdir: somewhere\n", encoding="utf-8")
    assert versioning.find_git_root(other / "nested") == other.resolve()


def test_git_helpers_and_degrade(monkeypatch, tmp_path) -> None:
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        calls.append(list(command))
        if "--porcelain" in command:
            return SimpleNamespace(returncode=0, stdout=" M file\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="abc1234\n", stderr="")

    monkeypatch.setattr(
        versioning, "find_git_executable", lambda: "fake-git"
    )
    monkeypatch.setattr(versioning.subprocess, "run", fake_run)
    assert versioning.short_git_commit(tmp_path) == "abc1234"
    assert versioning.git_worktree_dirty(tmp_path) is True
    assert calls[0][:3] == ["fake-git", "rev-parse", "--short"]
    assert calls[1][:3] == ["fake-git", "status", "--porcelain"]

    monkeypatch.setattr(
        versioning.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0, stdout="", stderr=""
        ),
    )
    assert versioning.short_git_commit(tmp_path) is None
    assert versioning.git_worktree_dirty(tmp_path) is False

    monkeypatch.setattr(
        versioning.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1, stdout="", stderr="fatal"
        ),
    )
    assert versioning.short_git_commit(tmp_path) is None
    assert versioning.git_worktree_dirty(tmp_path) is False

    monkeypatch.setattr(
        versioning.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("no git")),
    )
    assert versioning.short_git_commit(tmp_path) is None
    assert versioning.git_worktree_dirty(tmp_path) is False

    monkeypatch.setattr(versioning, "find_git_executable", lambda: None)
    monkeypatch.setattr(
        versioning.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("must not run git without executable")
        ),
    )
    assert versioning.short_git_commit(tmp_path) is None
    assert versioning.git_worktree_dirty(tmp_path) is False


def test_format_version_line_variants(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        versioning, "find_git_root", lambda start: tmp_path
    )
    monkeypatch.setattr(
        versioning, "short_git_commit", lambda root: "abc1234"
    )
    monkeypatch.setattr(
        versioning, "git_worktree_dirty", lambda root: False
    )
    assert (
        versioning.format_version_line("0.1.0b0")
        == "qfs 0.1.0b0 (git abc1234)"
    )
    monkeypatch.setattr(
        versioning, "git_worktree_dirty", lambda root: True
    )
    assert (
        versioning.format_version_line("0.1.0b0")
        == "qfs 0.1.0b0 (git abc1234-dirty)"
    )
    monkeypatch.setattr(
        versioning, "short_git_commit", lambda root: None
    )
    assert versioning.format_version_line("0.1.0b0") == "qfs 0.1.0b0"
    monkeypatch.setattr(
        versioning, "find_git_root", lambda start: None
    )
    assert (
        versioning.format_version_line("1.2.0rc1")
        == "qfs 1.2.0rc1"
    )
    with pytest.raises(ValueError):
        versioning.format_version_line("0.1.0-beta")


def test_version_action_is_clean_and_not_localized(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        cli,
        "format_version_line",
        lambda: "qfs 0.1.0b0 (git abc1234-dirty)",
    )
    for args in (
        ["--version"],
        ["--lang", "zh_CN", "--color", "never", "--version"],
        ["--version", "--lang", "en_US"],
    ):
        with pytest.raises(SystemExit) as excinfo:
            cli.main(args)
        assert excinfo.value.code == 0
        captured = capsys.readouterr()
        assert captured.out == "qfs 0.1.0b0 (git abc1234-dirty)\n"
        assert captured.err == ""


def test_repo_version_line_shape() -> None:
    line = versioning.format_version_line()
    assert re.fullmatch(
        rf"qfs {re.escape(__version__)}(?: \(git [0-9a-f]+(?:-dirty)?\))?",
        line,
    ), line
