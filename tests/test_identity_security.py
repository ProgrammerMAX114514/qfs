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
from types import SimpleNamespace

import pytest

from qfs import safeio
from qfs.errors import RemoteError
from qfs.net.identity import (
    ensure_private_dir,
    load_or_create_identity,
    read_private_file,
    write_private_file,
)


class _Backend:
    def __init__(
        self,
        *,
        accepted: bool = True,
        directory_error: Exception | None = None,
        file_error: Exception | None = None,
    ) -> None:
        self.accepted = accepted
        self.directory_error = directory_error
        self.file_error = file_error
        self.calls: list[tuple[Path, bool]] = []

    def volume_supports_acls(self, path: Path) -> bool:
        return self.accepted

    def restrict(self, path: Path, *, directory: bool) -> None:
        self.calls.append((path, directory))
        error = self.directory_error if directory else self.file_error
        if error is not None:
            raise error


def _install_backend(monkeypatch, backend: _Backend) -> _Backend:
    monkeypatch.setattr(safeio, "_PERMISSION_BACKEND", backend)
    return backend


def _make_junction_or_skip(link: Path, target: Path) -> None:
    completed = subprocess.run(
        [
            os.environ.get("COMSPEC", "cmd.exe"),
            "/d",
            "/c",
            "mklink",
            "/J",
            str(link),
            str(target),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if completed.returncode != 0 or not os.path.lexists(link):
        pytest.skip(f"cannot create junction (exit code {completed.returncode})")


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL backend behavior")
def test_non_acl_volume_and_icacls_failures_fail_closed(tmp_path, monkeypatch) -> None:
    state = tmp_path / "state"
    backend = _install_backend(monkeypatch, _Backend(accepted=False))
    with pytest.raises(RemoteError) as excinfo:
        ensure_private_dir(state)
    message = str(excinfo.value)
    assert "ACL" in message
    assert "NTFS" in message
    assert "QFS_AGENT_STATE_DIR" in message
    assert not state.exists()
    assert backend.calls == []

    reject_dir = _install_backend(
        monkeypatch,
        _Backend(directory_error=PermissionError("icacls exited with code 5")),
    )
    with pytest.raises(RemoteError) as excinfo:
        ensure_private_dir(state)
    assert "icacls" in str(excinfo.value)
    assert not state.exists()
    assert reject_dir.calls

    reject_file = _install_backend(
        monkeypatch,
        _Backend(file_error=PermissionError("icacls was not found")),
    )
    target = tmp_path / "private" / "secret.bin"
    with pytest.raises(RemoteError) as excinfo:
        write_private_file(target, b"secret")
    assert "icacls" in str(excinfo.value)
    assert reject_file.calls


@pytest.mark.skipif(os.name != "nt", reason="Windows icacls behavior")
def test_windows_permission_backend_checks_icacls_result(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "dir"
    path.mkdir()
    monkeypatch.setattr(
        safeio.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=5, stdout=b"", stderr=b"access denied"
        ),
    )
    with pytest.raises(PermissionError) as excinfo:
        safeio.WindowsPermissionBackend().restrict(path, directory=True)
    assert "code 5" in str(excinfo.value)

    def missing(*_args, **_kwargs):
        raise FileNotFoundError("icacls")

    monkeypatch.setattr(safeio.subprocess, "run", missing)
    with pytest.raises(PermissionError) as excinfo:
        safeio.WindowsPermissionBackend().restrict(path, directory=False)
    assert "not found" in str(excinfo.value)


@pytest.mark.skipif(os.name != "nt", reason="Windows junction behavior")
def test_state_directory_rejects_junction_ancestor(tmp_path) -> None:
    victim = tmp_path / "victim"
    victim.mkdir()
    junction = tmp_path / "junction"
    _make_junction_or_skip(junction, victim)
    try:
        with pytest.raises(RemoteError) as excinfo:
            ensure_private_dir(junction / "state")
        assert "真实目录" in str(excinfo.value)
        assert not (victim / "state").exists()
        with pytest.raises(RemoteError):
            load_or_create_identity(junction / "state")
        assert not (victim / "state" / "identity" / "key.pem").exists()
    finally:
        if os.path.lexists(junction):
            os.rmdir(junction)


def test_private_file_rejects_symlinks_and_non_regular(tmp_path) -> None:
    parent = tmp_path / "private"
    target = parent / "real.txt"
    write_private_file(target, b"keep")
    link = parent / "link.txt"
    try:
        link.symlink_to(target)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"cannot create file symlink: {exc}")
    with pytest.raises(RemoteError):
        read_private_file(link)
    with pytest.raises(RemoteError):
        write_private_file(link, b"overwrite")
    assert target.read_bytes() == b"keep"

    dangling = parent / "dangling.txt"
    dangling.symlink_to(parent / "missing.txt")
    with pytest.raises(RemoteError):
        read_private_file(dangling)

    directory = parent / "not-a-file"
    directory.mkdir()
    with pytest.raises(RemoteError):
        read_private_file(directory)


@pytest.mark.skipif(os.name == "nt", reason="POSIX parent symlink semantics")
def test_posix_state_parent_symlink_is_not_rejected(tmp_path) -> None:
    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    link_parent = tmp_path / "link-parent"
    link_parent.symlink_to(real_parent, target_is_directory=True)
    state = ensure_private_dir(link_parent / "state")
    assert state == link_parent / "state"
    assert state.is_dir()
    target = state / "secret.bin"
    write_private_file(target, b"secret")
    assert read_private_file(target) == b"secret"
