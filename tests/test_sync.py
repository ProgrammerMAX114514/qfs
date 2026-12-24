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

import io
from pathlib import Path

import pytest

import qfs.sync as sync_module
from qfs.errors import CancelledError, PlanError, TransferError, UsageError
from qfs.exclude import ExcludeRules
from qfs.output import ColorMode, Console
from qfs.sync import sync_roots
from tests.helpers import write_file


def _console():
    out = io.StringIO()
    err = io.StringIO()
    console = Console(
        out=out,
        err=err,
        inp=io.StringIO(),
        color_mode=ColorMode.NEVER,
    )
    return console, out, err


def _sync(src: Path, dst: Path, rules: ExcludeRules, **kwargs):
    console, _out, _err = _console()
    return sync_roots(
        src,
        dst,
        rules,
        emit=console.message,
        console=console,
        **kwargs,
    )


def _source_view(root: Path) -> dict[str, tuple[bytes, int]]:
    result = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel == ".qfs" or rel.startswith(".qfs/"):
            continue
        st = path.stat()
        result[rel] = (path.read_bytes(), st.st_mtime_ns)
    return result


def test_sync_incremental_excludes_content_only_and_source_read_only(tmp_path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    write_file(src, "keep.txt", b"source", mtime_ns=1_600_000_000_000_000_000)
    write_file(src, "change.txt", b"new-content", mtime_ns=1_600_000_000_000_000_000)
    write_file(src, "sub/deep.txt", b"deep", mtime_ns=1_600_000_000_000_000_000)
    write_file(src, "ignored.tmp", b"ignored", mtime_ns=1_600_000_000_000_000_000)
    write_file(dst, "keep.txt", b"source", mtime_ns=1_500_000_000_000_000_000)
    write_file(dst, "change.txt", b"old-content", mtime_ns=1_500_000_000_000_000_000)
    write_file(dst, "extra.txt", b"extra", mtime_ns=1_500_000_000_000_000_000)
    old_dst_mtime = (dst / "keep.txt").stat().st_mtime_ns
    before = _source_view(src)
    rules = ExcludeRules(("*.tmp",))

    result = _sync(src, dst, rules, retries=0)
    assert result.exit_code == 0
    assert result.transferred == 2
    assert (dst / "change.txt").read_bytes() == b"new-content"
    assert (dst / "sub/deep.txt").read_bytes() == b"deep"
    assert (dst / "extra.txt").read_bytes() == b"extra"
    assert not (dst / "ignored.tmp").exists()
    assert (dst / "keep.txt").stat().st_mtime_ns == old_dst_mtime
    assert (dst / ".qfs" / "hashes-dst.sqlite3").exists()
    assert (src / ".qfs" / "hashes-src.sqlite3").exists()
    assert _source_view(src) == before


def test_mirror_delete_requires_confirmation_and_preserves_excluded(tmp_path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    write_file(src, "a.txt", b"a")
    write_file(dst, "a.txt", b"a")
    write_file(dst, "extra.txt", b"extra")
    write_file(dst, "keep.tmp", b"excluded")
    write_file(dst, "extra-dir/excluded.tmp", b"excluded")
    rules = ExcludeRules(("*.tmp",))

    with pytest.raises(PlanError):
        _sync(src, dst, rules, delete=True, yes=False, confirm=None)
    assert (dst / "extra.txt").exists()

    def refuse(_message: str) -> bool:
        return False

    with pytest.raises(CancelledError):
        _sync(src, dst, rules, delete=True, yes=False, confirm=refuse)
    assert (dst / "extra.txt").exists()

    result = _sync(src, dst, rules, delete=True, yes=True, retries=0)
    assert result.exit_code == 0
    assert not (dst / "extra.txt").exists()
    assert (dst / "keep.tmp").read_bytes() == b"excluded"
    assert (dst / "extra-dir/excluded.tmp").read_bytes() == b"excluded"


def test_type_conflict_aborts_then_force_quarantines_and_replaces(tmp_path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    write_file(src, "node", b"i am a file")
    write_file(dst, "node/old.txt", b"old directory content")
    rules = ExcludeRules(())

    with pytest.raises(PlanError):
        _sync(src, dst, rules, retries=0)
    assert (dst / "node" / "old.txt").read_bytes() == b"old directory content"

    result = _sync(
        src,
        dst,
        rules,
        delete=True,
        force=True,
        yes=True,
        retries=0,
    )
    assert result.exit_code == 0
    assert (dst / "node").is_file()
    assert (dst / "node").read_bytes() == b"i am a file"
    quarantine = dst / ".qfs" / "quarantine"
    assert not quarantine.exists() or not any(quarantine.iterdir())


def test_type_conflict_dir_over_file_force_replaces_with_dir(tmp_path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    write_file(src, "node/child.txt", b"child")
    write_file(dst, "node", b"old file")
    rules = ExcludeRules(())

    with pytest.raises(PlanError):
        _sync(src, dst, rules, retries=0)
    assert (dst / "node").is_file()

    result = _sync(
        src,
        dst,
        rules,
        delete=True,
        force=True,
        yes=True,
        retries=0,
    )
    assert result.exit_code == 0
    assert (dst / "node").is_dir()
    assert (dst / "node" / "child.txt").read_bytes() == b"child"
    quarantine = dst / ".qfs" / "quarantine"
    assert not quarantine.exists() or not any(quarantine.iterdir())


def test_no_quarantine_deletes_conflict_tree_directly(tmp_path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    write_file(src, "node", b"new file")
    write_file(dst, "node/a.txt", b"a")
    write_file(dst, "node/sub/b.txt", b"b")
    rules = ExcludeRules(())
    result = _sync(
        src,
        dst,
        rules,
        delete=True,
        force=True,
        no_quarantine=True,
        yes=True,
        retries=0,
    )
    assert result.exit_code == 0
    assert (dst / "node").is_file()
    assert (dst / "node").read_bytes() == b"new file"
    quarantine = dst / ".qfs" / "quarantine"
    assert not quarantine.exists() or not any(quarantine.iterdir())


def test_no_quarantine_dir_over_file_replaces_without_quarantine(tmp_path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    write_file(src, "node/child.txt", b"child")
    write_file(dst, "node", b"old file")
    rules = ExcludeRules(())
    result = _sync(
        src,
        dst,
        rules,
        delete=True,
        force=True,
        no_quarantine=True,
        yes=True,
        retries=0,
    )
    assert result.exit_code == 0
    assert (dst / "node").is_dir()
    assert (dst / "node" / "child.txt").read_bytes() == b"child"
    quarantine = dst / ".qfs" / "quarantine"
    assert not quarantine.exists() or not any(quarantine.iterdir())


def test_no_quarantine_requires_delete_and_force(tmp_path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    write_file(src, "a.txt", b"a")
    rules = ExcludeRules(())
    with pytest.raises(UsageError):
        _sync(src, dst, rules, no_quarantine=True, yes=True)
    with pytest.raises(UsageError):
        _sync(src, dst, rules, delete=True, no_quarantine=True, yes=True)
    with pytest.raises(UsageError):
        _sync(src, dst, rules, force=True, no_quarantine=True, yes=True)


def test_no_quarantine_keeps_excluded_conflict_content(tmp_path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    write_file(src, "node", b"new file")
    write_file(dst, "node/keep.keep", b"excluded")
    rules = ExcludeRules(("*.keep",))
    with pytest.raises(PlanError):
        _sync(
            src,
            dst,
            rules,
            delete=True,
            force=True,
            no_quarantine=True,
            yes=True,
            retries=0,
        )
    assert (dst / "node" / "keep.keep").read_bytes() == b"excluded"


def test_no_quarantine_confirmation_warns_unrecoverable(tmp_path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    write_file(src, "node", b"new file")
    write_file(dst, "node/old.txt", b"old")
    rules = ExcludeRules(())
    messages: list[str] = []

    def decline(message: str) -> bool:
        messages.append(message)
        return False

    with pytest.raises(CancelledError):
        _sync(
            src,
            dst,
            rules,
            delete=True,
            force=True,
            no_quarantine=True,
            confirm=decline,
            retries=0,
        )
    assert messages
    assert "直接删除 1 个路径类型冲突项" in messages[0]
    assert "不会保留隔离副本" in messages[0]
    assert (dst / "node" / "old.txt").read_bytes() == b"old"


def test_transfer_failure_skips_mirror_delete_and_keeps_extra(tmp_path, monkeypatch) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    write_file(src, "good.txt", b"good")
    write_file(src, "bad.txt", b"bad")
    write_file(dst, "extra.txt", b"keep me")
    rules = ExcludeRules(())
    original = sync_module.transfer_file

    def failing_transfer(src_root, dst_root, item, **kwargs):
        if item.entry.rel_path == "bad.txt":
            raise TransferError("模拟失败")
        return original(src_root, dst_root, item, **kwargs)

    monkeypatch.setattr(sync_module, "transfer_file", failing_transfer)
    result = _sync(
        src,
        dst,
        rules,
        delete=True,
        yes=True,
        retries=0,
    )
    assert result.exit_code == 1
    assert (dst / "good.txt").read_bytes() == b"good"
    assert not (dst / "bad.txt").exists()
    assert (dst / "extra.txt").read_bytes() == b"keep me"
    assert any("bad.txt" in item for item in result.failed)


def test_dry_run_writes_no_target_files_and_overlap_is_rejected(tmp_path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    write_file(src, "a.txt", b"new")
    write_file(dst, "a.txt", b"old")
    write_file(dst, "extra.txt", b"extra")
    rules = ExcludeRules(())

    result = _sync(src, dst, rules, dry_run=True, delete=True, yes=True)
    assert result.exit_code == 0
    assert result.dry_run is True
    assert (dst / "a.txt").read_bytes() == b"old"
    assert (dst / "extra.txt").exists()
    assert (src / ".qfs" / "hashes-src.sqlite3").exists()
    assert (dst / ".qfs" / "hashes-dst.sqlite3").exists()

    with pytest.raises(Exception):
        _sync(src, src, rules)
    nested = src / "nested"
    nested.mkdir()
    with pytest.raises(Exception):
        _sync(src, nested, rules)
