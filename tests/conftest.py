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

import pytest

from qfs import safeio
from qfs.i18n import Language, current_language, set_language
from tests.session_support import (
    SessionDirError,
    choose_test_root,
    cleanup_test_root,
)

_TEST_ROOT_KEY = pytest.StashKey[Path]()
_SESSION_KEY = pytest.StashKey[object]()


class _TestPermissionBackend:
    """In-process stub used only when the test volume lacks persistent ACLs."""

    def volume_supports_acls(self, path: Path) -> bool:
        return True

    def restrict(self, path: Path, *, directory: bool) -> None:
        return None


@pytest.fixture(scope="session", autouse=True)
def _test_volume_permission_backend(pytestconfig: pytest.Config):
    """Stub the Windows permission backend only for non-ACL test volumes."""
    if os.name != "nt":
        yield
        return
    try:
        root = pytestconfig.stash[_TEST_ROOT_KEY]
    except KeyError:
        yield
        return
    if safeio.windows_volume_supports_acls(root):
        yield
        return
    previous = safeio.get_permission_backend()
    safeio.set_permission_backend(_TestPermissionBackend())
    try:
        yield
    finally:
        safeio.set_permission_backend(previous)


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    """Require an explicit test directory and point tmp_path at it."""
    raw_basetemp = config.getoption("basetemp")
    try:
        root = choose_test_root(raw_basetemp, os.environ)
    except SessionDirError as exc:
        raise pytest.UsageError(str(exc)) from None
    root.mkdir(parents=True, exist_ok=True)
    config.option.basetemp = str(root)
    config.stash[_TEST_ROOT_KEY] = root


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    try:
        session.config.stash[_TEST_ROOT_KEY]
    except KeyError:
        return
    session.config.stash[_SESSION_KEY] = session


def pytest_unconfigure(config: pytest.Config) -> None:
    try:
        root = config.stash[_TEST_ROOT_KEY]
        session = config.stash[_SESSION_KEY]
    except KeyError:
        return
    all_passed = (
        int(getattr(session, "exitstatus", 1)) == 0
        and int(getattr(session, "testsfailed", 0)) == 0
    )
    if all_passed:
        error = cleanup_test_root(root)
        if error is None:
            print(f"测试全部通过，已自动清理测试目录：{root}", flush=True)
        else:
            print(f"警告：清理测试目录失败：{root}：{error}", flush=True)
    else:
        print(f"测试未全部通过，测试文件保留在：{root}", flush=True)


@pytest.fixture(autouse=True)
def _fixed_test_language():
    """Keep existing assertions deterministic regardless of host locale."""
    previous = current_language()
    set_language(Language.ZH_CN)
    try:
        yield
    finally:
        set_language(previous)
