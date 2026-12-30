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
import subprocess
from pathlib import Path

import pytest

from tests.session_support import (
    TEST_DIR_ENV,
    TEST_DIR_ENV_ALIAS,
    SessionDirError,
    choose_test_root,
    cleanup_test_root,
)


def test_test_root_requires_env_or_manual_value(tmp_path) -> None:
    with pytest.raises(SessionDirError) as excinfo:
        choose_test_root(None, {}, cwd=tmp_path)
    message = str(excinfo.value)
    assert TEST_DIR_ENV in message
    assert "--basetemp" in message
    with pytest.raises(SessionDirError):
        choose_test_root("   ", {}, cwd=tmp_path)


def test_test_root_manual_value_overrides_environment(tmp_path) -> None:
    manual = tmp_path / "manual"
    env_dir = tmp_path / "env"
    result = choose_test_root(
        str(manual),
        {TEST_DIR_ENV: str(env_dir)},
        cwd=tmp_path,
        home=tmp_path / "home",
    )
    assert result == manual.resolve()
    assert result.is_absolute()


def test_test_root_environment_and_alias_work(tmp_path) -> None:
    primary = tmp_path / "primary"
    alias = tmp_path / "alias"
    assert choose_test_root(
        None,
        {TEST_DIR_ENV: str(primary), TEST_DIR_ENV_ALIAS: str(alias)},
        cwd=tmp_path,
        home=tmp_path / "home",
    ) == primary.resolve()
    assert choose_test_root(
        None,
        {TEST_DIR_ENV: " ", TEST_DIR_ENV_ALIAS: str(alias)},
        cwd=tmp_path,
        home=tmp_path / "home",
    ) == alias.resolve()


def test_test_root_rejects_dangerous_or_foreign_locations(tmp_path) -> None:
    cwd = tmp_path / "project"
    home = tmp_path / "home"
    cwd.mkdir()
    home.mkdir()

    for target in (cwd, tmp_path, home, Path(tmp_path.anchor)):
        with pytest.raises(SessionDirError):
            choose_test_root(str(target), {}, cwd=cwd, home=home)

    file_path = tmp_path / "not_dir.txt"
    file_path.write_text("x", encoding="utf-8")
    with pytest.raises(SessionDirError):
        choose_test_root(str(file_path), {}, cwd=cwd, home=home)

    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "important.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(SessionDirError):
        choose_test_root(str(foreign), {}, cwd=cwd, home=home)

    old_test_dir = tmp_path / "old-tests"
    (old_test_dir / "test_old_case0").mkdir(parents=True)
    assert choose_test_root(
        str(old_test_dir), {}, cwd=cwd, home=home
    ) == old_test_dir.resolve()


def test_cleanup_test_root_removes_tree_and_ignores_missing(tmp_path) -> None:
    root = tmp_path / "cleanup-root"
    nested = root / "case" / "nested"
    nested.mkdir(parents=True)
    (nested / "data.bin").write_bytes(b"abc")
    assert cleanup_test_root(root) is None
    assert not root.exists()
    assert cleanup_test_root(root) is None


def test_tmp_path_is_created_under_configured_root(tmp_path, pytestconfig) -> None:
    root = Path(str(pytestconfig.option.basetemp)).resolve()
    assert Path(tmp_path).resolve().is_relative_to(root)
    probe = tmp_path / "auto_created_probe.txt"
    probe.write_bytes(b"probe")
    assert probe.read_bytes() == b"probe"


def test_test_root_rejects_injected_reparse_ancestor(tmp_path, monkeypatch) -> None:
    cwd = tmp_path / "project"
    home = tmp_path / "home"
    cwd.mkdir()
    home.mkdir()
    base = tmp_path / "base"
    base.mkdir()
    root = base / "child"
    root.mkdir()
    (root / "test_old_case0").mkdir()

    real_lstat = os.lstat
    marked = os.path.normcase(os.path.abspath(str(base)))

    class _ReparseStat:
        def __init__(self, wrapped: os.stat_result) -> None:
            self._wrapped = wrapped

        @property
        def st_file_attributes(self) -> int:
            return getattr(self._wrapped, "st_file_attributes", 0) | 0x400

        def __getattr__(self, name: str):
            return getattr(self._wrapped, name)

    def fake_lstat(value):
        wrapped = real_lstat(value)
        path_text = os.path.normcase(
            os.path.abspath(os.fspath(value))
        )
        if path_text == marked:
            return _ReparseStat(wrapped)
        return wrapped

    monkeypatch.setattr(os, "lstat", fake_lstat)
    with pytest.raises(SessionDirError) as excinfo:
        choose_test_root(str(root), {}, cwd=cwd, home=home)
    assert "重解析" in str(excinfo.value)
    error = cleanup_test_root(root)
    assert error is not None
    assert "重解析" in error
    assert root.exists()


def test_test_root_rejects_symlink_ancestor_and_cleanup_refuses(tmp_path) -> None:
    cwd = tmp_path / "project"
    home = tmp_path / "home"
    cwd.mkdir()
    home.mkdir()
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_bytes(b"important")
    link = tmp_path / "link"
    try:
        link.symlink_to(victim, target_is_directory=True)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"cannot create directory symlink: {exc}")
    try:
        with pytest.raises(SessionDirError):
            choose_test_root(str(link), {}, cwd=cwd, home=home)
        child = victim / "child"
        child.mkdir()
        (child / "test_old_case0").mkdir()
        with pytest.raises(SessionDirError):
            choose_test_root(str(link / "child"), {}, cwd=cwd, home=home)

        assert cleanup_test_root(link) is not None
        error = cleanup_test_root(link / "child")
        assert error is not None
        assert "重解析" in error
        assert (victim / "keep.txt").read_bytes() == b"important"
        assert (child / "test_old_case0").is_dir()
    finally:
        if os.path.lexists(link):
            os.unlink(link)


@pytest.mark.skipif(os.name != "nt", reason="Windows junction test")
def test_test_root_rejects_junction_ancestor_and_cleanup_refuses(tmp_path) -> None:
    cwd = tmp_path / "project"
    home = tmp_path / "home"
    cwd.mkdir()
    home.mkdir()
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_bytes(b"important")
    junction = tmp_path / "junction"
    completed = subprocess.run(
        [
            os.environ.get("COMSPEC", "cmd.exe"),
            "/d",
            "/c",
            "mklink",
            "/J",
            str(junction),
            str(victim),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if completed.returncode != 0 or not os.path.lexists(junction):
        pytest.skip(
            f"cannot create junction (exit code {completed.returncode})"
        )
    try:
        with pytest.raises(SessionDirError):
            choose_test_root(str(junction), {}, cwd=cwd, home=home)
        child = victim / "child"
        child.mkdir()
        with pytest.raises(SessionDirError):
            choose_test_root(str(junction / "child"), {}, cwd=cwd, home=home)

        assert cleanup_test_root(junction) is not None
        error = cleanup_test_root(junction / "child")
        assert error is not None
        assert "重解析" in error
        assert (victim / "keep.txt").read_bytes() == b"important"
    finally:
        if os.path.lexists(junction):
            os.rmdir(junction)
