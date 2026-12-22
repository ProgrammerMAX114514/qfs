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
