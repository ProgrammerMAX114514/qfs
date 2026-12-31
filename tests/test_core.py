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
import sqlite3
from types import SimpleNamespace

import blake3
import pytest

from qfs import transfer as transfer_module
from qfs.control import TransferControl
from qfs.errors import PlanError, TableError, TableVersionError
from qfs.exclude import ExcludeRules
from qfs.fs import file_fingerprint
from qfs.hashing import _cache_entry_matches, hash_root
from qfs.models import Entry, EntryKind, Role
from qfs.planner import build_plan
from qfs.tables import load_snapshot, table_path, table_exists
from qfs.transfer import transfer_file
from tests.helpers import (
    entry,
    snapshot,
    transfer_item,
    write_file,
    write_v1_table,
)


def test_exclude_git_style_and_reserved_qfs() -> None:
    rules = ExcludeRules(("*.tmp", "!keep.tmp", "build/", "/root-only.log"))
    assert rules.is_excluded("cache/a.tmp", False)
    assert not rules.is_excluded("cache/keep.tmp", False)
    assert rules.is_excluded("build", True)
    assert rules.is_excluded("build/a.txt", False)
    assert rules.is_excluded("root-only.log", False)
    assert not rules.is_excluded("sub/root-only.log", False)
    forced = ExcludeRules(("!/.qfs/keep.txt", "!/.qfs/"))
    assert forced.is_excluded(".qfs", True)
    assert forced.is_excluded(".qfs/keep.txt", False)
    assert forced.is_excluded(".qfs/hashes-src.sqlite3", False)


def test_plan_compare_conflict_delete_and_special_protection() -> None:
    rules = ExcludeRules(())
    src_entries = [
        entry("same.txt", data=b"same"),
        entry("change.txt", data=b"new"),
        entry("new.txt", data=b"new"),
        entry("empty", kind=EntryKind.DIR),
        entry("link", kind=EntryKind.SPECIAL),
    ]
    dst_entries = [
        entry("same.txt", data=b"same", mtime_ns=123),
        entry("change.txt", data=b"old"),
        entry("extra.txt", data=b"extra"),
        entry("extra-dir", kind=EntryKind.DIR),
        entry("extra-dir/child.txt", data=b"child"),
        entry("link", kind=EntryKind.SPECIAL),
    ]
    src = snapshot(Role.SRC, rules, src_entries)
    dst = snapshot(Role.DST, rules, dst_entries)
    plan = build_plan(src, dst, delete=False)
    assert [item.entry.rel_path for item in plan.transfers] == [
        "change.txt",
        "new.txt",
    ]
    assert plan.transfers[0].overwrite is True
    assert plan.transfers[1].overwrite is False
    assert [item.rel_path for item in plan.mkdirs] == ["empty"]
    assert plan.noop_files == 1
    assert plan.deletions == []
    assert plan.conflicts == []
    assert [item.rel_path for item in plan.special_skips] == ["link"]

    deleting = build_plan(src, dst, delete=True)
    deleted = {item.rel_path for item in deleting.deletions}
    assert {"extra.txt", "extra-dir", "extra-dir/child.txt"} <= deleted
    assert "link" not in deleted

    conflict_src = snapshot(Role.SRC, rules, [entry("a", data=b"x")])
    conflict_dst = snapshot(
        Role.DST,
        rules,
        [entry("a", kind=EntryKind.DIR), entry("a/b", data=b"y")],
    )
    conflicted = build_plan(conflict_src, conflict_dst, delete=True)
    assert len(conflicted.conflicts) == 1
    assert conflicted.conflicts[0].path_key == "a"


def test_plan_rejects_different_rules_or_wrong_roles() -> None:
    first = ExcludeRules(("*.tmp",))
    second = ExcludeRules(("*.log",))
    src = snapshot(Role.SRC, first, [])
    dst = snapshot(Role.DST, second, [])
    with pytest.raises(PlanError):
        build_plan(src, dst)
    with pytest.raises(PlanError):
        build_plan(snapshot(Role.DST, first, []), dst)


def test_hash_table_roles_incremental_cache_and_rehash(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    write_file(root, "a.bin", b"alpha", mtime_ns=1_600_000_000_000_000_000)
    write_file(root, "sub/b.txt", b"beta", mtime_ns=1_600_000_100_000_000_000)
    rules = ExcludeRules(("*.tmp",))
    first = hash_root(root, Role.SRC, rules)
    assert first.hashed_files == 2
    assert first.cache_hits == 0
    assert first.snapshot.entries["a.bin"].digest == blake3.blake3(b"alpha").digest()
    assert first.snapshot.entries["sub"].kind is EntryKind.DIR
    assert table_exists(root, Role.SRC)
    assert table_path(root, Role.SRC).exists()
    loaded = load_snapshot(root, Role.SRC)
    assert loaded.rules == ("*.tmp",)
    assert loaded.entries["a.bin"].size == 5
    with pytest.raises(TableError):
        load_snapshot(root, Role.DST)

    second = hash_root(root, Role.SRC, rules)
    assert second.hashed_files == 0
    assert second.cache_hits == 2

    original_mtime = (root / "a.bin").stat().st_mtime_ns
    (root / "a.bin").write_bytes(b"ALPHA")
    os.utime(root / "a.bin", ns=(original_mtime, original_mtime))
    cached = hash_root(root, Role.SRC, rules)
    if os.name == "nt":
        # Windows st_ctime is creation time and the inode is unchanged, so an
        # in-place rewrite preserving size and mtime still hits the cache.
        assert cached.hashed_files == 0
        assert (
            cached.snapshot.entries["a.bin"].digest
            == blake3.blake3(b"alpha").digest()
        )
    else:
        # POSIX updates ctime on write, so the fingerprint changes.
        assert cached.hashed_files == 1
        assert (
            cached.snapshot.entries["a.bin"].digest
            == blake3.blake3(b"ALPHA").digest()
        )
    forced = hash_root(root, Role.SRC, rules, rehash=True)
    assert forced.hashed_files == 2
    assert forced.snapshot.entries["a.bin"].digest == blake3.blake3(b"ALPHA").digest()

    # Replacing the file changes its file id even when size and mtime match.
    replacement = root / "a.replacement"
    replacement.write_bytes(b"OMEGA")
    os.utime(replacement, ns=(original_mtime, original_mtime))
    os.replace(replacement, root / "a.bin")
    replaced = hash_root(root, Role.SRC, rules)
    assert replaced.hashed_files == 1
    assert (
        replaced.snapshot.entries["a.bin"].digest
        == blake3.blake3(b"OMEGA").digest()
    )

    shutil.copyfile(table_path(root, Role.SRC), table_path(root, Role.DST))
    with pytest.raises(TableError):
        load_snapshot(root, Role.DST)


def test_hash_cache_fingerprint_matching_and_fallback() -> None:
    digest = b"\x01" * 32
    base = dict(
        rel_path="a.bin",
        path_key="a.bin",
        kind=EntryKind.FILE,
        size=5,
        mtime_ns=100,
        digest=digest,
        ctime_ns=200,
        file_id="7:8",
    )
    cached = Entry(**base)
    current = Entry(**base)
    assert _cache_entry_matches(cached, current)

    assert not _cache_entry_matches(
        cached, Entry(**{**base, "ctime_ns": 201})
    )
    assert not _cache_entry_matches(
        cached, Entry(**{**base, "file_id": "7:9"})
    )
    assert not _cache_entry_matches(
        Entry(**{**base, "digest": None}), current
    )
    # A freshly scanned entry has no digest yet; the cached digest is used.
    assert _cache_entry_matches(cached, Entry(**{**base, "digest": None}))
    assert not _cache_entry_matches(
        cached, Entry(**{**base, "kind": EntryKind.DIR})
    )

    # When either side lacks a file id, fall back to kind/size/mtime/digest.
    assert _cache_entry_matches(
        Entry(**{**base, "file_id": None}),
        Entry(**{**base, "ctime_ns": 999, "file_id": "7:9"}),
    )
    assert _cache_entry_matches(
        cached,
        Entry(**{**base, "ctime_ns": 999, "file_id": None}),
    )
    assert not _cache_entry_matches(
        Entry(**{**base, "file_id": None}),
        Entry(**{**base, "size": 6, "file_id": None}),
    )

    # st_ino == 0 means no stable file id is available.
    assert file_fingerprint(
        SimpleNamespace(st_ctime_ns=123, st_ino=0, st_dev=5)
    ) == (123, None)
    assert file_fingerprint(
        SimpleNamespace(st_ctime_ns=123, st_ino=16, st_dev=5)
    ) == (123, "5:10")


def test_legacy_v1_table_requires_rebuild_and_hash_rebuilds(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    write_file(root, "a.bin", b"alpha", mtime_ns=1_600_000_000_000_000_000)
    old_entry = entry(
        "a.bin", data=b"alpha", mtime_ns=1_600_000_000_000_000_000
    )
    table = write_v1_table(root, Role.SRC, [old_entry])
    assert table.exists()

    with pytest.raises(TableVersionError) as excinfo:
        load_snapshot(root, Role.SRC)
    assert excinfo.value.found == 1
    assert excinfo.value.current == 2
    assert "qfs hash" in str(excinfo.value)

    rules = ExcludeRules(())
    rebuilt = hash_root(root, Role.SRC, rules)
    assert rebuilt.cache_hits == 0
    assert rebuilt.hashed_files == 1
    assert any("旧版哈希表" in warning for warning in rebuilt.warnings)
    loaded = load_snapshot(root, Role.SRC)
    assert loaded.entries["a.bin"].digest == blake3.blake3(b"alpha").digest()
    assert loaded.entries["a.bin"].ctime_ns is not None
    stat = os.lstat(root / "a.bin")
    if stat.st_ino:
        assert loaded.entries["a.bin"].file_id == file_fingerprint(stat)[1]
    conn = sqlite3.connect(str(table_path(root, Role.SRC)))
    try:
        version = conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
    finally:
        conn.close()
    assert version == ("2",)

    cached = hash_root(root, Role.SRC, rules)
    assert cached.cache_hits == 1
    assert cached.hashed_files == 0


def test_transfer_verified_mtime_and_empty_file(tmp_path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    mtime = 1_600_000_000_000_000_000
    write_file(src, "nested/data.bin", b"0123456789abcdef", mtime_ns=mtime)
    write_file(src, "empty.bin", b"", mtime_ns=mtime)
    items = [
        transfer_item("nested/data.bin", b"0123456789abcdef", mtime_ns=mtime),
        transfer_item("empty.bin", b"", mtime_ns=mtime),
    ]
    (dst / "nested").mkdir()
    control = TransferControl(items, {}, maximum=1, initial=1)
    for item in items:
        token = control.begin_file(item)
        try:
            result = transfer_file(
                src,
                dst,
                item,
                retries=0,
                control=control,
                token=token,
            )
        finally:
            control.end_file(token)
        assert result.digest == item.entry.digest
    assert (dst / "nested/data.bin").read_bytes() == b"0123456789abcdef"
    assert (dst / "empty.bin").read_bytes() == b""
    assert (dst / "nested/data.bin").stat().st_mtime_ns == mtime
    assert (dst / "empty.bin").stat().st_mtime_ns == mtime
    assert not list((dst / ".qfs" / "partial").iterdir())


def test_transfer_rejects_modified_source_without_replacing_target(tmp_path, monkeypatch) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    write_file(src, "a.bin", b"planned")
    write_file(dst, "a.bin", b"existing")
    item = transfer_item("a.bin", b"planned")
    monkeypatch.setattr(transfer_module, "COPY_CHUNK", 2)
    control = TransferControl([item], {}, maximum=1, initial=1)
    token = control.begin_file(item)
    try:
        (src / "a.bin").write_bytes(b"changed")
        with pytest.raises(Exception) as excinfo:
            transfer_file(src, dst, item, retries=0, control=control, token=token)
        assert "源" in str(excinfo.value) or "BLAKE3" in str(excinfo.value)
    finally:
        control.end_file(token)
    assert (dst / "a.bin").read_bytes() == b"existing"
