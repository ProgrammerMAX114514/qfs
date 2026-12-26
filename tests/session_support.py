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
import shutil
import stat
from collections.abc import Mapping
from pathlib import Path

TEST_DIR_ENV = "QFS_TEST_DIR"
TEST_DIR_ENV_ALIAS = "QFS_TEST_TMP"


class SessionDirError(ValueError):
    """Test directory selection or safety validation failed."""


def _is_reparse(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & 0x400)


def _validate_test_root(
    path: Path,
    *,
    cwd: Path,
    home: Path,
) -> Path:
    resolved = path.resolve(strict=False)
    if resolved.parent == resolved:
        raise SessionDirError(f"测试目录不能是磁盘根目录：{resolved}")
    if resolved == home or resolved in home.parents:
        raise SessionDirError(f"测试目录不能是用户主目录或其上级目录：{resolved}")
    if resolved == cwd or resolved in cwd.parents:
        raise SessionDirError(f"测试目录不能是当前工作目录或其上级目录：{resolved}")
    if resolved.exists():
        st = os.lstat(resolved)
        if _is_reparse(st):
            raise SessionDirError(f"测试目录不能是符号链接、联接或重解析点：{resolved}")
        if not stat.S_ISDIR(st.st_mode):
            raise SessionDirError(f"测试目录路径不是目录：{resolved}")
        entries = list(resolved.iterdir())
        for entry in entries:
            if entry.name.startswith("test_"):
                continue
            raise SessionDirError(
                "测试目录已存在且包含非测试文件或目录（"
                f"{entry.name}）；为避免误删，请指定空目录、新的专用目录，"
                f"或只包含 test_* 项目的旧测试目录：{resolved}"
            )
    return resolved


def choose_test_root(
    cli_basetemp: str | os.PathLike[str] | None,
    env: Mapping[str, str],
    *,
    cwd: Path | None = None,
    home: Path | None = None,
) -> Path:
    """Resolve the test root from --basetemp or the environment."""
    raw: str | None = None
    if cli_basetemp is not None and str(cli_basetemp).strip():
        raw = str(cli_basetemp).strip()
    else:
        for name in (TEST_DIR_ENV, TEST_DIR_ENV_ALIAS):
            value = env.get(name)
            if value and value.strip():
                raw = value.strip()
                break
    if raw is None:
        raise SessionDirError(
            "未指定测试目录：请设置环境变量 "
            f"{TEST_DIR_ENV}（或 {TEST_DIR_ENV_ALIAS}），"
            "或通过 --basetemp=目录 手动指定。测试已终止。"
        )
    expanded = Path(os.path.abspath(os.path.expanduser(raw)))
    return _validate_test_root(
        expanded,
        cwd=(cwd or Path.cwd()).resolve(),
        home=(home or Path.home()).resolve(),
    )


def _remove_readonly(function, path, _exc):
    """Retry deletions after clearing the Windows read-only attribute."""
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        pass
    function(path)


def cleanup_test_root(root: Path) -> str | None:
    """Remove the test root; return an error message instead of raising."""
    root = Path(root)
    try:
        if not root.exists() and not root.is_symlink():
            return None
        st = os.lstat(root)
        if _is_reparse(st):
            return "测试目录是符号链接、联接或重解析点，拒绝清理"
        if not stat.S_ISDIR(st.st_mode):
            return "测试目录路径不是目录，拒绝清理"
        # Temporary Git repositories create read-only object files on Windows.
        shutil.rmtree(root, onexc=_remove_readonly)
        return None
    except (OSError, TypeError) as exc:
        return str(exc)
