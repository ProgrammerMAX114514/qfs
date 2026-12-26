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


def _copy_release_docs(root: Path) -> None:
    import shutil

    for name in (
        "README.md",
        "README.zh-CN.md",
        "CHANGELOG.md",
        "CHANGELOG.zh-CN.md",
        "SECURITY.md",
    ):
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / name, target)
    notes_dir = REPO_ROOT / ".github" / "release-notes"
    for source in sorted(notes_dir.glob("*.md")):
        target = root / ".github" / "release-notes" / source.name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def test_repository_release_docs_are_consistent() -> None:
    from qfs.release_docs import collect_docs_errors

    assert collect_docs_errors(REPO_ROOT, __version__) == []


def test_docs_guard_detects_bilingual_and_version_drift(tmp_path) -> None:
    from qfs.release_docs import collect_docs_errors

    def errors_for(name: str, mutate) -> str:
        root = tmp_path / name
        _copy_release_docs(root)
        mutate(root)
        return "\n".join(collect_docs_errors(root, __version__))

    def drop_zh_bullet(root: Path) -> None:
        path = root / "CHANGELOG.zh-CN.md"
        text = path.read_text(encoding="utf-8")
        text = text.replace(
            "- 基于 BLAKE3 的单向增量同步：各端独立 SQLite 角色哈希表与元数据缓存、Git 风格排除规则、原子传输、重试与 32 MiB 检查点续传。\n",
            "",
        )
        path.write_text(text, encoding="utf-8")

    assert "分类条目数量不一致" in errors_for("drop-bullet", drop_zh_bullet)

    def wrong_zh_date(root: Path) -> None:
        path = root / "CHANGELOG.zh-CN.md"
        path.write_text(
            path.read_text(encoding="utf-8").replace(
                "## [0.1.0-beta] - 2026-12-25",
                "## [0.1.0-beta] - 2026-12-24",
            ),
            encoding="utf-8",
        )

    assert "日期不一致" in errors_for("wrong-date", wrong_zh_date)

    def wrong_readme(root: Path) -> None:
        from qfs.versioning import tag_from_version

        current = tag_from_version(__version__)
        path = root / "README.md"
        path.write_text(
            path.read_text(encoding="utf-8").replace(
                f"Current version: **{current}**",
                "Current version: **0.1.0-rc.1**",
            ),
            encoding="utf-8",
        )

    assert "README.md 当前版本标签不一致" in errors_for("readme", wrong_readme)

    def wrong_zh_readme(root: Path) -> None:
        from qfs.versioning import tag_from_version

        current = tag_from_version(__version__)
        path = root / "README.zh-CN.md"
        path.write_text(
            path.read_text(encoding="utf-8").replace(
                f"当前版本：**{current}**",
                "当前版本：**0.1.0-rc.1**",
            ),
            encoding="utf-8",
        )

    assert "README.zh-CN.md 当前版本标签不一致" in errors_for(
        "readme-zh", wrong_zh_readme
    )

    def drop_zh_readme(root: Path) -> None:
        (root / "README.zh-CN.md").unlink()

    assert "无法读取 README.zh-CN.md" in errors_for(
        "missing-zh-readme", drop_zh_readme
    )

    def drop_security_row(root: Path) -> None:
        from qfs.versioning import tag_from_version

        current = tag_from_version(__version__)
        path = root / "SECURITY.md"
        path.write_text(
            "\n".join(
                line
                for line in path.read_text(encoding="utf-8").splitlines()
                if current not in line
            )
            + "\n",
            encoding="utf-8",
        )

    assert "SECURITY.md 受支持版本表缺少当前版本" in errors_for(
        "security", drop_security_row
    )

    def add_todo(root: Path) -> None:
        from qfs.versioning import tag_from_version

        current = tag_from_version(__version__)
        path = root / f".github/release-notes/{current}.zh-CN.md"
        text = path.read_text(encoding="utf-8")
        path.write_text(
            text.replace("## 备注\n\n- ", "## 备注\n\n- TODO ", 1),
            encoding="utf-8",
        )

    assert "未填占位" in errors_for("todo", add_todo)

    def remove_zh_notes(root: Path) -> None:
        from qfs.versioning import tag_from_version

        current = tag_from_version(__version__)
        (root / f".github/release-notes/{current}.zh-CN.md").unlink()

    assert "无法读取" in errors_for("missing-notes", remove_zh_notes)

    def wrong_latest(root: Path) -> None:
        from qfs.versioning import tag_from_version

        current = tag_from_version(__version__)
        path = root / "CHANGELOG.md"
        path.write_text(
            path.read_text(encoding="utf-8").replace(
                f"## [{current}] - ",
                "## [0.1.0-beta.9] - ",
            ),
            encoding="utf-8",
        )

    assert "最新已发布版本与当前版本不一致" in errors_for(
        "latest", wrong_latest
    )


def test_docs_parsers_reject_malformed_inputs() -> None:
    from qfs.release_docs import (
        parse_changelog,
        parse_readme_version,
        parse_release_notes,
    )

    with pytest.raises(ValueError):
        parse_changelog("## [Unreleased]\n\nNothing yet.\n", language="en")
    with pytest.raises(ValueError):
        parse_changelog(
            "## [0.1.0-beta] - 2026-12-25\n\n### Added\n- x\n",
            language="en",
        )
    with pytest.raises(ValueError):
        parse_changelog(
            "## [Unreleased]\n\nNothing yet.\n\n"
            "## [0.1.0-beta] - 2026-13-99\n\n### Added\n- x\n",
            language="en",
        )
    with pytest.raises(ValueError):
        parse_readme_version("no version line\n")
    with pytest.raises(ValueError):
        parse_release_notes("# Release Notes - qfs 0.1.0-beta\n", language="en")


def test_readme_version_parsers_and_changelog_footer_links() -> None:
    from qfs.release_docs import parse_changelog, parse_readme_version

    assert parse_readme_version(
        "# qfs\n\nCurrent version: **0.1.0-beta.2** "
        "(canonical version `0.1.0b2`, demo)\n"
    ) == ("0.1.0-beta.2", "0.1.0b2")
    assert parse_readme_version(
        "# qfs\n\n当前版本：**0.1.0-beta.2**（标准版本号 `0.1.0b2`，示例）\n",
        language="zh-CN",
    ) == ("0.1.0-beta.2", "0.1.0b2")
    with pytest.raises(ValueError):
        parse_readme_version(
            "# qfs\n\n当前版本：**0.1.0-beta.2**（标准版本号 `0.1.0b2`）\n"
        )
    with pytest.raises(ValueError):
        parse_readme_version("no version line\n", language="zh-CN")

    linked = (
        "# Changelog\n\n## [Unreleased]\n\nNothing yet.\n\n"
        "## [0.1.0-beta.2] - 2026-12-26\n\n### Added\n\n- Feature.\n\n"
        "[Unreleased]: https://github.com/Example/qfs/compare/0.1.0-beta.2...HEAD\n"
        "[0.1.0-beta.2]: https://github.com/Example/qfs/compare/0.1.0-beta.1...0.1.0-beta.2\n"
        "[0.1.0-beta.1]: https://github.com/Example/qfs/compare/0.1.0-beta...0.1.0-beta.1\n"
    )
    doc = parse_changelog(linked, language="en")
    assert doc.unreleased.empty is True
    assert doc.releases[0].tag == "0.1.0-beta.2"
    assert doc.releases[0].bullet_counts == (("Added", 1),)

    inner_link = (
        "# Changelog\n\n## [Unreleased]\n\nNothing yet.\n\n"
        "## [0.1.0-beta.2] - 2026-12-26\n\n### Added\n\n"
        "- First.\n[bad]: https://example.com\n- Second.\n"
    )
    with pytest.raises(ValueError):
        parse_changelog(inner_link, language="en")
