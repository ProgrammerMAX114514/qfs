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

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import release as release_tool
from qfs.release_docs import parse_changelog


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _release_notes(tag: str, canonical: str, date: str) -> tuple[str, str]:
    en = (
        f"# Release Notes - qfs {tag}\n\n"
        f"Release date: {date}\n"
        f"Package: qfs {canonical} (sdist / wheel)\n\n"
        "## Highlights\n\n- Release highlight.\n\n"
        "## Changes\n\n- Release change.\n\n"
        "## Verification\n\n- Release verification.\n\n"
        "## Notes\n\n- Release note.\n"
    )
    zh = (
        f"# 发布说明 - qfs {tag}\n\n"
        f"Release date: {date}\n"
        f"Package: qfs {canonical} (sdist / wheel)\n\n"
        "## 要点\n\n- 发布要点。\n\n"
        "## 变更\n\n- 发布变更。\n\n"
        "## 验证\n\n- 发布验证。\n\n"
        "## 备注\n\n- 发布备注。\n"
    )
    return en, zh


def _write_minimal_repo(
    root: Path,
    *,
    version: str = "0.1.0b0",
    tag: str = "0.1.0-beta",
    date: str = "2026-12-25",
) -> None:
    _write(root / "src" / "qfs" / "__init__.py", f'__version__ = "{version}"\n')
    _write(
        root / "pyproject.toml",
        '[project]\nname = "qfs"\ndynamic = ["version"]\n\n'
        '[tool.hatch.version]\npath = "src/qfs/__init__.py"\n',
    )
    _write(
        root / "README.md",
        f"# qfs\n\nCurrent version: **{tag}** (canonical version `{version}`, test)\n",
    )
    _write(
        root / "README.zh-CN.md",
        f"# qfs\n\n当前版本：**{tag}**（标准版本号 `{version}`，测试）\n",
    )
    _write(
        root / "SECURITY.md",
        "## 受支持的版本\n\n| 版本线 | 标准版本号 | 状态 |\n| --- | --- | --- |\n"
        f"| `{tag}` | `{version}` | 当前 |\n",
    )
    _write(
        root / "CHANGELOG.md",
        "# Changelog\n\n## [Unreleased]\n\nNothing yet.\n\n"
        f"## [{tag}] - {date}\n\n### Added\n\n- Initial release.\n",
    )
    _write(
        root / "CHANGELOG.zh-CN.md",
        "# 更新日志\n\n## [Unreleased]\n\n暂无。\n\n"
        f"## [{tag}] - {date}\n\n### Added\n\n- 首次发布。\n",
    )
    en, zh = _release_notes(tag, version, date)
    _write(root / ".github" / "release-notes" / f"{tag}.md", en)
    _write(root / ".github" / "release-notes" / f"{tag}.zh-CN.md", zh)


def _write_prepare_repo(root: Path) -> None:
    version = "0.2.0b0"
    tag = "0.2.0-beta"
    previous_tag = "0.1.0-beta"
    previous_version = "0.1.0b0"
    _write(root / "src" / "qfs" / "__init__.py", f'__version__ = "{version}"\n')
    _write(
        root / "pyproject.toml",
        '[project]\nname = "qfs"\ndynamic = ["version"]\n\n'
        '[tool.hatch.version]\npath = "src/qfs/__init__.py"\n',
    )
    _write(
        root / "README.md",
        f"# qfs\n\nCurrent version: **{tag}** (canonical version `{version}`, test)\n",
    )
    _write(
        root / "README.zh-CN.md",
        f"# qfs\n\n当前版本：**{tag}**（标准版本号 `{version}`，测试）\n",
    )
    _write(
        root / "SECURITY.md",
        "## 受支持的版本\n\n| 版本线 | 标准版本号 | 状态 |\n| --- | --- | --- |\n"
        f"| `{tag}` | `{version}` | 当前 |\n",
    )
    _write(
        root / "CHANGELOG.md",
        "# Changelog\n\n## [Unreleased]\n\n### Added\n\n- New feature.\n\n"
        "### Fixed\n\n- Bug fix.\n\n"
        f"## [{previous_tag}] - 2026-12-24\n\n### Added\n\n- Initial release.\n",
    )
    _write(
        root / "CHANGELOG.zh-CN.md",
        "# 更新日志\n\n## [Unreleased]\n\n### Added\n\n- 新功能。\n\n"
        "### Fixed\n\n- 问题修复。\n\n"
        f"## [{previous_tag}] - 2026-12-24\n\n### Added\n\n- 首次发布。\n",
    )
    en, zh = _release_notes(previous_tag, previous_version, "2026-12-24")
    _write(root / ".github" / "release-notes" / f"{previous_tag}.md", en)
    _write(root / ".github" / "release-notes" / f"{previous_tag}.zh-CN.md", zh)


class FakeGit:
    def __init__(
        self,
        *,
        branch: str = "main",
        head: str = "a" * 40,
        main_ref: str | None = "a" * 40,
        dirty: str = "",
        tag_exists: bool = False,
        tag_kind: str = "tag",
        tag_commit: str = "a" * 40,
        tag_verify_rc: int = 0,
        tag_verify_err: str = "",
        create_rc: int = 0,
        create_err: str = "",
    ) -> None:
        self.branch = branch
        self.head = head
        self.main_ref = main_ref
        self.dirty = dirty
        self.tag_exists = tag_exists
        self.tag_kind = tag_kind
        self.tag_commit = tag_commit
        self.tag_verify_rc = tag_verify_rc
        self.tag_verify_err = tag_verify_err
        self.create_rc = create_rc
        self.create_err = create_err
        self.calls: list[list[str]] = []

    def __call__(self, command, **kwargs):
        self.calls.append(list(command))
        args = (
            list(command[3:])
            if command[:2] == ["/fake/git", "-C"]
            else list(command)
        )
        if "--porcelain" in args:
            return SimpleNamespace(returncode=0, stdout=self.dirty, stderr="")
        if "--abbrev-ref" in args:
            return SimpleNamespace(
                returncode=0, stdout=f"{self.branch}\n", stderr=""
            )
        if args[:2] == ["rev-parse", "HEAD"]:
            return SimpleNamespace(
                returncode=0, stdout=f"{self.head}\n", stderr=""
            )
        if args[:3] == ["rev-parse", "--verify", "main"]:
            if self.main_ref is None:
                return SimpleNamespace(returncode=128, stdout="", stderr="")
            return SimpleNamespace(
                returncode=0, stdout=f"{self.main_ref}\n", stderr=""
            )
        if args[:3] == ["rev-parse", "-q", "--verify"] and len(args) >= 4:
            ref = args[3]
            if ref.startswith("refs/tags/"):
                if self.tag_exists:
                    return SimpleNamespace(
                        returncode=0, stdout="tag-object\n", stderr=""
                    )
                return SimpleNamespace(returncode=1, stdout="", stderr="")
        if args[:2] == ["cat-file", "-t"]:
            return SimpleNamespace(
                returncode=0,
                stdout=f"{self.tag_kind}\n",
                stderr="",
            )
        if args[:2] == ["tag", "-v"]:
            return SimpleNamespace(
                returncode=self.tag_verify_rc,
                stdout="",
                stderr=self.tag_verify_err,
            )
        if args and args[0] == "rev-parse" and args[1].endswith("^{commit}"):
            return SimpleNamespace(
                returncode=0, stdout=f"{self.tag_commit}\n", stderr=""
            )
        if args[:2] == ["tag", "-s"]:
            return SimpleNamespace(
                returncode=self.create_rc,
                stdout="",
                stderr=self.create_err,
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def test_verify_valid_repository_and_cli(tmp_path, capsys, monkeypatch) -> None:
    _write_minimal_repo(tmp_path)
    assert release_tool.verify_repository(tmp_path) == []
    code = release_tool.main(["--root", str(tmp_path), "verify"])
    assert code == 0
    out = capsys.readouterr().out
    assert "校验通过：qfs 0.1.0b0" in out
    assert "tag 0.1.0-beta" in out

    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "qfs"\nversion = "0.1.0b0"\n',
        encoding="utf-8",
    )
    errors = release_tool.verify_repository(tmp_path)
    joined = "\n".join(errors)
    assert "静态 version" in joined
    assert 'dynamic = ["version"]' in joined
    assert "tool.hatch.version" in joined
    code = release_tool.main(["--root", str(tmp_path), "verify"])
    assert code == 1
    captured = capsys.readouterr()
    assert "校验失败" in captured.err and "错误：" not in captured.out


def test_prepare_release_migrates_and_generates_notes(tmp_path, capsys) -> None:
    _write_prepare_repo(tmp_path)
    changed = release_tool.prepare_release(
        tmp_path, "0.2.0-beta", date_str="2026-12-25"
    )
    assert "CHANGELOG.md" in changed
    assert "CHANGELOG.zh-CN.md" in changed
    assert ".github/release-notes/0.2.0-beta.md" in changed
    assert ".github/release-notes/0.2.0-beta.zh-CN.md" in changed

    en_text = (tmp_path / "CHANGELOG.md").read_text(encoding="utf-8")
    zh_text = (tmp_path / "CHANGELOG.zh-CN.md").read_text(encoding="utf-8")
    assert "## [Unreleased]\n\nNothing yet.\n" in en_text
    assert "## [Unreleased]\n\n暂无。\n" in zh_text
    assert "## [0.2.0-beta] - 2026-12-25" in en_text
    assert "## [0.2.0-beta] - 2026-12-25" in zh_text
    assert "- New feature." in en_text and "- Bug fix." in en_text
    assert "- 新功能。" in zh_text and "- 问题修复。" in zh_text
    en_doc = parse_changelog(en_text, language="en")
    zh_doc = parse_changelog(zh_text, language="zh-CN")
    assert [s.tag for s in en_doc.releases] == ["0.2.0-beta", "0.1.0-beta"]
    assert [s.tag for s in zh_doc.releases] == ["0.2.0-beta", "0.1.0-beta"]
    assert en_doc.releases[0].categories == ("Added", "Fixed")
    assert zh_doc.releases[0].categories == ("Added", "Fixed")

    en_note_path = tmp_path / ".github/release-notes/0.2.0-beta.md"
    zh_note_path = tmp_path / ".github/release-notes/0.2.0-beta.zh-CN.md"
    en_note = en_note_path.read_text(encoding="utf-8")
    zh_note = zh_note_path.read_text(encoding="utf-8")
    assert "# Release Notes - qfs 0.2.0-beta" in en_note
    assert "# 发布说明 - qfs 0.2.0-beta" in zh_note
    assert "Release date: 2026-12-25" in en_note and "TODO" in en_note
    assert "## Highlights" in en_note and "## 要点" in zh_note
    before = en_text
    with pytest.raises(release_tool.ReleaseError, match="已存在目标版本节"):
        release_tool.prepare_release(
            tmp_path, "0.2.0-beta", date_str="2026-12-25"
        )
    assert (tmp_path / "CHANGELOG.md").read_text(encoding="utf-8") == before
    with pytest.raises(release_tool.ReleaseError, match="tag 与当前版本不一致"):
        release_tool.prepare_release(tmp_path, "0.2.1-beta")
    with pytest.raises(release_tool.ReleaseError, match="日期无效"):
        release_tool.prepare_release(
            tmp_path, "0.2.0-beta", date_str="bad"
        )

    # Fill skeleton notes and confirm the migrated repository verifies clean.
    en_filled, zh_filled = _release_notes(
        "0.2.0-beta", "0.2.0b0", "2026-12-25"
    )
    en_note_path.write_text(en_filled, encoding="utf-8")
    zh_note_path.write_text(zh_filled, encoding="utf-8")
    assert release_tool.verify_repository(tmp_path) == []

    code = release_tool.main(
        ["--root", str(tmp_path), "prepare", "0.3.0-beta"]
    )
    assert code == 1
    assert "tag 与当前版本不一致" in capsys.readouterr().err


def test_prepare_release_updates_compare_link_definitions(tmp_path) -> None:
    _write_prepare_repo(tmp_path)
    en_path = tmp_path / "CHANGELOG.md"
    zh_path = tmp_path / "CHANGELOG.zh-CN.md"
    links = (
        "\n[Unreleased]: https://github.com/Example/qfs/compare/0.1.0-beta...HEAD\n"
        "[0.1.0-beta]: https://github.com/Example/qfs/releases/tag/0.1.0-beta\n"
    )
    for path in (en_path, zh_path):
        path.write_text(
            path.read_text(encoding="utf-8").rstrip() + "\n" + links,
            encoding="utf-8",
        )
    release_tool.prepare_release(
        tmp_path, "0.2.0-beta", date_str="2026-12-25"
    )
    for path in (en_path, zh_path):
        text = path.read_text(encoding="utf-8")
        assert (
            "[Unreleased]: https://github.com/Example/qfs/compare/0.2.0-beta...HEAD"
            in text
        )
        assert (
            "[0.2.0-beta]: https://github.com/Example/qfs/compare/0.1.0-beta...0.2.0-beta"
            in text
        )
        assert text.count("[0.2.0-beta]:") == 1
        assert (
            "[0.1.0-beta]: https://github.com/Example/qfs/releases/tag/0.1.0-beta"
            in text
        )
    en_doc = parse_changelog(en_path.read_text(encoding="utf-8"), language="en")
    assert [section.tag for section in en_doc.releases] == [
        "0.2.0-beta",
        "0.1.0-beta",
    ]
    first_release = release_tool._update_changelog_links(
        "[Unreleased]: https://github.com/Example/qfs/compare/0.1.0-beta...HEAD\n",
        tag="0.2.0-beta",
        previous_tag=None,
    )
    assert (
        "[0.2.0-beta]: https://github.com/Example/qfs/releases/tag/0.2.0-beta"
        in first_release
    )


def test_prepare_release_rejects_empty_unreleased(tmp_path) -> None:
    _write_minimal_repo(tmp_path)
    (tmp_path / "src" / "qfs" / "__init__.py").write_text(
        '__version__ = "0.2.0b0"\n', encoding="utf-8"
    )
    with pytest.raises(release_tool.ReleaseError, match="没有可发布的变更"):
        release_tool.prepare_release(
            tmp_path, "0.2.0-beta", date_str="2026-12-25"
        )


def test_release_tag_preconditions_and_signed_command(
    tmp_path, monkeypatch, capsys
) -> None:
    _write_minimal_repo(tmp_path)
    monkeypatch.setattr(
        release_tool, "find_git_executable", lambda: "/fake/git"
    )
    runner = FakeGit(dirty="", tag_exists=False)
    release_tool.create_release_tag(
        tmp_path, "0.1.0-beta", git_runner=runner
    )
    assert runner.calls[-1] == [
        "/fake/git",
        "-C",
        str(tmp_path.resolve()),
        "tag",
        "-s",
        "0.1.0-beta",
        "-m",
        "qfs 0.1.0-beta",
    ]

    with pytest.raises(release_tool.ReleaseError, match="工作树不干净"):
        release_tool.create_release_tag(
            tmp_path,
            "0.1.0-beta",
            git_runner=FakeGit(dirty=" M file.txt\n"),
        )
    with pytest.raises(release_tool.ReleaseError, match="只能在 main"):
        release_tool.create_release_tag(
            tmp_path,
            "0.1.0-beta",
            git_runner=FakeGit(branch="feature/x", main_ref="b" * 40),
        )
    # Detached HEAD pointing at main is accepted.
    detached = FakeGit(branch="HEAD", head="b" * 40, main_ref="b" * 40)
    release_tool.create_release_tag(
        tmp_path, "0.1.0-beta", git_runner=detached
    )
    assert any("tag" in " ".join(call) for call in detached.calls)
    with pytest.raises(release_tool.ReleaseError, match="tag 已存在"):
        release_tool.create_release_tag(
            tmp_path,
            "0.1.0-beta",
            git_runner=FakeGit(tag_exists=True),
        )
    with pytest.raises(release_tool.ReleaseError, match="创建签名 tag 失败"):
        release_tool.create_release_tag(
            tmp_path,
            "0.1.0-beta",
            git_runner=FakeGit(create_rc=1, create_err="gpg failed"),
        )
    with pytest.raises(release_tool.ReleaseError, match="tag 与当前版本不一致"):
        release_tool.create_release_tag(
            tmp_path, "0.1.0-beta.1", git_runner=FakeGit()
        )

    def fail_tag(root: Path, tag: str) -> None:
        raise release_tool.ReleaseError(f"tag 已存在：{tag}")

    monkeypatch.setattr(release_tool, "create_release_tag", fail_tag)
    code = release_tool.main(
        ["--root", str(tmp_path), "tag", "0.1.0-beta"]
    )
    assert code == 1
    assert "tag 已存在" in capsys.readouterr().err


def test_verify_signed_tag_cases(tmp_path, monkeypatch) -> None:
    _write_minimal_repo(tmp_path)
    monkeypatch.setattr(
        release_tool, "find_git_executable", lambda: "/fake/git"
    )
    assert (
        release_tool.verify_repository(
            tmp_path, tag="0.1.0-beta", git_runner=FakeGit(tag_exists=True)
        )
        == []
    )

    cases = [
        (FakeGit(tag_exists=False), "tag 不存在"),
        (FakeGit(tag_exists=True, tag_kind="commit"), "不是 annotated tag"),
        (
            FakeGit(
                tag_exists=True,
                tag_verify_rc=1,
                tag_verify_err="gpg: signature bad",
            ),
            "tag 签名校验失败",
        ),
        (
            FakeGit(tag_exists=True, tag_commit="c" * 40),
            "未指向当前 HEAD",
        ),
        (
            FakeGit(tag_exists=True, dirty="?? untracked\n"),
            "工作树不干净",
        ),
    ]
    for runner, expected in cases:
        errors = release_tool.verify_repository(
            tmp_path, tag="0.1.0-beta", git_runner=runner
        )
        assert any(expected in item for item in errors), (expected, errors)
    errors = release_tool.verify_repository(
        tmp_path, tag="0.1.0-rc.1", git_runner=FakeGit(tag_exists=True)
    )
    assert any("tag 与当前版本不一致" in item for item in errors)
    assert any("tag 无效" in item or "不一致" in item for item in errors)


def _make_fake_wheel(path: Path, embedded_version: str) -> None:
    import zipfile

    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            f"qfs-{embedded_version}.dist-info/METADATA",
            "Metadata-Version: 2.1\n"
            "Name: qfs\n"
            f"Version: {embedded_version}\n",
        )


def _make_fake_sdist(path: Path, embedded_version: str) -> None:
    import io
    import tarfile

    data = (
        "Metadata-Version: 2.1\n"
        "Name: qfs\n"
        f"Version: {embedded_version}\n"
    ).encode("utf-8")
    with tarfile.open(path, "w:gz") as archive:
        info = tarfile.TarInfo(f"qfs-{embedded_version}/PKG-INFO")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))


def test_verify_dist_metadata_checks_wheels_and_sdists(tmp_path) -> None:
    from qfs import __version__

    dist = tmp_path / "dist"
    dist.mkdir()
    _make_fake_wheel(
        dist / f"qfs-{__version__}-py3-none-any.whl", __version__
    )
    _make_fake_sdist(dist / f"qfs-{__version__}.tar.gz", __version__)
    assert release_tool.verify_dist_metadata(dist, __version__) == []

    bad = tmp_path / "bad"
    bad.mkdir()
    _make_fake_wheel(
        bad / f"qfs-{__version__}-py3-none-any.whl", "9.9.9"
    )
    errors = release_tool.verify_dist_metadata(bad, __version__)
    assert any("元数据版本不一致" in item for item in errors)

    wrong_name = tmp_path / "wrong-name"
    wrong_name.mkdir()
    _make_fake_wheel(
        wrong_name / "qfs-9.9.9-py3-none-any.whl", __version__
    )
    errors = release_tool.verify_dist_metadata(wrong_name, __version__)
    assert any("wheel 文件名版本" in item for item in errors)

    bad_sdist = tmp_path / "bad-sdist"
    bad_sdist.mkdir()
    _make_fake_sdist(bad_sdist / f"qfs-{__version__}.tar.gz", "9.9.9")
    errors = release_tool.verify_dist_metadata(bad_sdist, __version__)
    assert any("sdist 元数据版本不一致" in item for item in errors)

    empty = tmp_path / "empty"
    empty.mkdir()
    assert "未找到" in release_tool.verify_dist_metadata(empty, __version__)[0]
    assert (
        "不存在"
        in release_tool.verify_dist_metadata(tmp_path / "nope", __version__)[0]
    )


def test_checksums_write_and_verify_cli(tmp_path, capsys) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "a.bin").write_bytes(b"alpha")
    (dist / "b.txt").write_text("beta\n", encoding="utf-8")

    entries = release_tool.compute_checksums(dist)
    assert [name for _digest, name in entries] == ["a.bin", "b.txt"]
    assert all(len(digest) == 64 for digest, _name in entries)

    code = release_tool.main(["checksums", "--dist", str(dist)])
    assert code == 0
    out = capsys.readouterr().out
    assert "a.bin" in out and "b.txt" in out

    code = release_tool.main(
        ["checksums", "--dist", str(dist), "--write"]
    )
    assert code == 0
    sums = (dist / "SHA256SUMS.txt").read_text(encoding="utf-8")
    assert "a.bin" in sums and "SHA256SUMS.txt" not in sums
    assert release_tool.verify_checksums(dist) == []

    code = release_tool.main(["checksums", "--dist", str(dist), "--check"])
    assert code == 0
    assert "校验和校验通过" in capsys.readouterr().out

    (dist / "a.bin").write_bytes(b"tampered")
    errors = release_tool.verify_checksums(dist)
    assert any("校验和不匹配" in item for item in errors)
    code = release_tool.main(["checksums", "--dist", str(dist), "--check"])
    assert code == 1
    assert "校验和不匹配" in capsys.readouterr().err

    (dist / "a.bin").unlink()
    assert any(
        "缺失" in item for item in release_tool.verify_checksums(dist)
    )


def test_checksums_reject_extra_files_directories_links_and_paths(
    tmp_path,
) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "a.bin").write_bytes(b"alpha")
    (dist / "b.txt").write_text("beta\n", encoding="utf-8")
    release_tool.write_checksums(dist)
    assert release_tool.verify_checksums(dist) == []

    extra = dist / "extra.bin"
    extra.write_bytes(b"extra")
    errors = release_tool.verify_checksums(dist)
    assert any("未列入校验和的额外文件" in item for item in errors)
    extra.unlink()

    subdir = dist / "nested"
    subdir.mkdir()
    (subdir / "inner.txt").write_text("inner\n", encoding="utf-8")
    errors = release_tool.verify_checksums(dist)
    assert any("子目录" in item for item in errors)
    with pytest.raises(release_tool.ReleaseError, match="子目录"):
        release_tool.compute_checksums(dist)
    (subdir / "inner.txt").unlink()
    subdir.rmdir()

    sums_target = dist / "SHA256SUMS.txt"
    sums_text = sums_target.read_text(encoding="utf-8")
    sums_target.write_text(
        sums_text + ("0" * 64) + "  nested/b.txt\n" + ("1" * 64) + "  a.bin\n",
        encoding="utf-8",
    )
    errors = release_tool.verify_checksums(dist)
    assert any("顶层普通文件名" in item for item in errors)
    assert any("重复条目" in item for item in errors)
    sums_target.write_text(sums_text, encoding="utf-8")
    assert release_tool.verify_checksums(dist) == []

    link = dist / "a.link"
    try:
        os.symlink(dist / "a.bin", link)
    except (OSError, NotImplementedError):
        return
    try:
        errors = release_tool.verify_checksums(dist)
        assert any("链接" in item for item in errors)
    finally:
        link.unlink()


def test_verify_repository_accepts_dist_dir(tmp_path, capsys) -> None:
    from qfs import __version__

    real = Path(__file__).resolve().parents[1]
    dist = tmp_path / "dist"
    dist.mkdir()
    _make_fake_wheel(
        dist / f"qfs-{__version__}-py3-none-any.whl", __version__
    )
    assert release_tool.verify_dist_metadata(dist, __version__) == []
    code = release_tool.main(
        ["verify", "--root", str(real), "--dist", str(dist)]
    )
    assert code == 0
    assert "已核对构建产物元数据" in capsys.readouterr().out

    bad = tmp_path / "bad"
    bad.mkdir()
    _make_fake_wheel(bad / f"qfs-{__version__}-py3-none-any.whl", "0.0.1")
    code = release_tool.main(
        ["verify", "--root", str(real), "--dist", str(bad)]
    )
    assert code == 1
    assert "元数据版本不一致" in capsys.readouterr().err
