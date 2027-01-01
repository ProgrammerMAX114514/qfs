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
from qfs.errors import PlanError, ScanError, SourceChangedError
from qfs.exclude import ExcludeRules
from qfs.fs import make_path_key
from qfs.hashing import hash_file_stable, hash_root
from qfs.models import Entry, EntryKind, Role
from qfs.net.audit import AuditLog
from qfs.sink import LocalFileSink, PermanentTransferError
from qfs.sync import _create_directories
from qfs.transfer import transfer_file
from tests.helpers import transfer_item


def _remove_link(link: Path) -> None:
    try:
        os.unlink(link)
    except OSError:
        try:
            os.rmdir(link)
        except OSError:
            pass


def _require_dir_symlink(target: Path, link: Path) -> None:
    probe = link.with_name(link.name + "-probe")
    try:
        probe.symlink_to(target, target_is_directory=True)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"cannot create directory symlink: {exc}")
    finally:
        if os.path.lexists(probe):
            _remove_link(probe)


def test_open_beneath_reads_and_validates_identity(tmp_path) -> None:
    root = tmp_path / "root"
    target = root / "sub" / "a.bin"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"payload")
    other = root / "other.bin"
    other.write_bytes(b"other")
    expected = os.lstat(target)
    fd = safeio.open_beneath(root, "sub/a.bin", expected=expected)
    try:
        assert safeio.read_all_fd(fd) == b"payload"
    finally:
        os.close(fd)

    if expected.st_ino and os.lstat(other).st_ino:
        with pytest.raises(OSError):
            safeio.open_beneath(
                root, "sub/a.bin", expected=os.lstat(other)
            )
    with pytest.raises(OSError):
        safeio.open_beneath(root, "../escape.bin")


def test_open_beneath_rejects_symlinked_components(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.bin").write_bytes(b"secret")
    link_dir = root / "linkdir"
    _require_dir_symlink(outside, tmp_path / "probe-link")
    link_dir.symlink_to(outside, target_is_directory=True)
    try:
        with pytest.raises(OSError):
            safeio.open_beneath(root, "linkdir/secret.bin")
    finally:
        _remove_link(link_dir)

    local = root / "local.bin"
    local.write_bytes(b"local")
    link_file = root / "link.bin"
    try:
        link_file.symlink_to(outside / "secret.bin")
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"cannot create file symlink: {exc}")
    try:
        with pytest.raises(OSError):
            safeio.open_beneath(root, "link.bin")
    finally:
        _remove_link(link_file)


@pytest.mark.skipif(os.name != "nt", reason="Windows 8.3 short paths")
def test_windows_short_path_handles_resolve_to_long_names(tmp_path) -> None:
    import blake3
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    def short_path(path: Path) -> Path:
        buffer = ctypes.create_unicode_buffer(32768)
        length = kernel32.GetShortPathNameW(
            ctypes.c_wchar_p(str(path)), buffer, len(buffer)
        )
        if length == 0 or length >= len(buffer):
            return path
        return Path(buffer.value)

    root = tmp_path / "short-root"
    root.mkdir()
    data = b"short path payload"
    target = root / "payload.bin"
    target.write_bytes(data)
    short_root = short_path(root)
    short_target = short_path(target)
    if short_root == root and short_target == target:
        pytest.skip("8.3 short names are unavailable on this volume")
    expected = os.lstat(target)

    fd = safeio.open_regular_readonly(short_target, expected=expected)
    try:
        assert safeio.read_all_fd(fd) == data
    finally:
        os.close(fd)
    os.close(safeio.open_regular_update(short_target, expected=expected))
    fd = safeio.open_beneath(short_root, "payload.bin", expected=expected)
    try:
        assert safeio.read_all_fd(fd) == data
    finally:
        os.close(fd)
    assert safeio.windows_long_path(short_target) == os.path.normcase(
        os.path.normpath(os.path.realpath(target))
    )

    digest, _st = hash_file_stable(
        short_target, root=short_root, rel_path="payload.bin"
    )
    assert digest == blake3.blake3(data).digest()
    build = hash_root(short_root, Role.SRC, ExcludeRules(()))
    assert list(build.snapshot.entries) == ["payload.bin"]

    state = short_root / "audit-state"
    audit = AuditLog(state)
    audit.write(operation="short_path", result="ok")
    verification = AuditLog.verify_existing(state)
    assert verification.current_records == 1
    assert verification.last_seq == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows handle validation")
def test_windows_handle_validation_rejects_mismatch_and_reparse(
    tmp_path, monkeypatch
) -> None:
    target = tmp_path / "file.bin"
    target.write_bytes(b"x")
    expected_path = os.path.normcase(os.path.normpath(os.path.abspath(target)))
    monkeypatch.setattr(
        safeio, "windows_handle_path", lambda _fd: expected_path + ".other"
    )
    with pytest.raises(OSError):
        safeio.open_regular_readonly(target)

    monkeypatch.setattr(
        safeio, "windows_handle_path", lambda _fd: expected_path
    )
    monkeypatch.setattr(safeio, "windows_handle_reparse", lambda _fd: True)
    with pytest.raises(OSError):
        safeio.open_regular_readonly(target)


def test_hashing_rejects_symlink_swap_during_open(
    tmp_path, monkeypatch
) -> None:
    src = tmp_path / "src"
    src.mkdir()
    _require_dir_symlink(src, tmp_path / "probe-link")
    target = src / "a.bin"
    target.write_bytes(b"inside")
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"outside-secret")
    original = safeio.open_beneath
    swapped = {"done": False}

    def racing_open(root, rel_path, *, expected=None):
        if rel_path == "a.bin" and not swapped["done"]:
            swapped["done"] = True
            target.unlink()
            target.symlink_to(outside)
        return original(root, rel_path, expected=expected)

    monkeypatch.setattr(safeio, "open_beneath", racing_open)
    with pytest.raises(ScanError):
        hash_file_stable(
            target,
            root=src,
            rel_path="a.bin",
        )


def test_transfer_rejects_source_symlink_swap(
    tmp_path, monkeypatch
) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    _require_dir_symlink(src, tmp_path / "probe-link")
    source = src / "a.bin"
    source.write_bytes(b"new-data")
    existing = dst / "a.bin"
    existing.write_bytes(b"old-data")
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"new-data")
    item = transfer_item("a.bin", b"new-data")
    original = safeio.open_beneath
    swapped = {"done": False}

    def racing_open(root, rel_path, *, expected=None):
        if rel_path == "a.bin" and not swapped["done"]:
            swapped["done"] = True
            source.unlink()
            source.symlink_to(outside)
        return original(root, rel_path, expected=expected)

    monkeypatch.setattr(safeio, "open_beneath", racing_open)
    with pytest.raises(SourceChangedError):
        transfer_file(src, dst, item, retries=0)
    assert existing.read_bytes() == b"old-data"


def test_sink_revalidates_parent_before_replace(tmp_path) -> None:
    dst = tmp_path / "dst"
    sub = dst / "sub"
    sub.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    _require_dir_symlink(outside, tmp_path / "probe-link")
    data = b"payload"
    item = transfer_item("sub/a.bin", data)
    sink = LocalFileSink(dst, item, resume=False)
    sink.prepare()
    sink.write_chunk(data)
    old = dst / "sub-old"
    sub.rename(old)
    sub.symlink_to(outside, target_is_directory=True)
    try:
        with pytest.raises((PermanentTransferError, OSError)):
            sink.finish()
        assert not (outside / "a.bin").exists()
    finally:
        if os.path.lexists(sub):
            _remove_link(sub)
        if old.exists() and not sub.exists():
            old.rename(sub)


def test_sink_rejects_replaced_parent_identity(tmp_path) -> None:
    dst = tmp_path / "dst"
    sub = dst / "sub"
    sub.mkdir(parents=True)
    item = transfer_item("sub/a.bin", b"payload")
    sink = LocalFileSink(dst, item, resume=False)
    sink.prepare()
    sink.write_chunk(b"payload")
    old = dst / "sub-old"
    sub.rename(old)
    sub.mkdir()
    with pytest.raises(PermanentTransferError):
        sink.finish()
    assert not (sub / "a.bin").exists()
    assert old.is_dir()


def test_create_directories_revalidates_parent_chain(tmp_path) -> None:
    dst = tmp_path / "dst"
    sub = dst / "sub"
    sub.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    _require_dir_symlink(outside, tmp_path / "probe-link")
    old = dst / "sub-old"
    sub.rename(old)
    sub.symlink_to(outside, target_is_directory=True)
    entry = Entry(
        rel_path="sub/newdir",
        path_key=make_path_key("sub/newdir"),
        kind=EntryKind.DIR,
        mtime_ns=1,
    )
    try:
        with pytest.raises(PlanError):
            _create_directories(dst, [entry])
        assert not (outside / "newdir").exists()
    finally:
        if os.path.lexists(sub):
            _remove_link(sub)
        if old.exists() and not sub.exists():
            old.rename(sub)


@pytest.mark.skipif(os.name != "nt", reason="Windows long-path normalization")
def test_windows_long_path_missing_path_raises(tmp_path) -> None:
    with pytest.raises(FileNotFoundError):
        safeio.windows_long_path(tmp_path / "missing" / "payload.bin")
