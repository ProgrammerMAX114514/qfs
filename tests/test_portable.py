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

import blake3
import pytest

from qfs.errors import PlanError, PortableError, TableError
from qfs.exclude import ExcludeRules
from qfs.models import Entry, EntryKind, HashSnapshot, Role
from qfs.pathprofiles import (
    POSIX,
    WINDOWS,
    compute_path_key,
    default_profile,
    resolve_profile,
)
from qfs.planner import build_plan
from qfs.portable import (
    PortableEntry,
    PortableSnapshot,
    decode_snapshot,
    encode_snapshot,
    from_hash_snapshot,
    to_hash_snapshot,
)
from qfs.tables import load_snapshot, write_snapshot
from tests.helpers import entry, snapshot


def _sample_snapshot() -> HashSnapshot:
    rules = ExcludeRules(("*.tmp", "!keep.tmp"))
    entries = [
        entry("alpha.txt", data=b"hello"),
        entry("dir", kind=EntryKind.DIR),
        entry("dir/sub.bin", data=b"world"),
    ]
    return snapshot(Role.DST, rules, entries)


def test_path_profiles_normalize_and_preserve_expected_case() -> None:
    assert WINDOWS.key("Dir/Ä.txt") == "dir/ä.txt"
    assert POSIX.key("Dir/Ä.txt") == "Dir/Ä.txt"
    # Decomposed and precomposed Unicode compare equal under NFC.
    assert WINDOWS.key("Cafe\u0301.TXT") == WINDOWS.key("Caf\u00e9.txt")
    assert compute_path_key("A/B.TXT", POSIX) == "A/B.TXT"
    assert default_profile().name in ("windows", "posix")
    assert resolve_profile("windows") is WINDOWS
    with pytest.raises(ValueError):
        resolve_profile("unknown")


def test_portable_snapshot_roundtrip_compressed_and_uncompressed() -> None:
    source = _sample_snapshot()
    portable = from_hash_snapshot(source, profile="windows")
    assert isinstance(portable, PortableSnapshot)
    assert [item.rel_path for item in portable.entries] == [
        "alpha.txt",
        "dir",
        "dir/sub.bin",
    ]
    for compress in (True, False):
        wire = encode_snapshot(portable, compress=compress)
        decoded = decode_snapshot(wire)
        assert decoded == portable

    rebuilt = to_hash_snapshot(portable, target_profile=WINDOWS)
    assert rebuilt.role is Role.DST
    assert rebuilt.profile == "windows"
    assert set(rebuilt.entries) == {"alpha.txt", "dir", "dir/sub.bin"}
    assert rebuilt.entries["alpha.txt"].digest == blake3.blake3(b"hello").digest()


def test_portable_snapshot_rejects_tampering_truncation_and_limits() -> None:
    portable = from_hash_snapshot(_sample_snapshot(), profile="posix")
    wire = encode_snapshot(portable)
    with pytest.raises(PortableError):
        decode_snapshot(wire[:-1])
    with pytest.raises(PortableError):
        decode_snapshot(b"BADMAGIC" + wire[8:])
    tampered = bytearray(wire)
    tampered[-1] ^= 0x01
    with pytest.raises(PortableError):
        decode_snapshot(bytes(tampered))
    with pytest.raises(PortableError):
        decode_snapshot(wire, max_bytes=8)
    with pytest.raises(PortableError):
        decode_snapshot(wire, max_entries=1)
    with pytest.raises(PortableError):
        encode_snapshot(portable, max_bytes=8)

    # A content digest that does not match the body is rejected on encode.
    broken = PortableSnapshot(
        role=portable.role,
        profile=portable.profile,
        rules=portable.rules,
        rules_json=portable.rules_json,
        rules_sha256=portable.rules_sha256,
        created_ns=portable.created_ns,
        entries=portable.entries,
        content_digest=b"\x00" * 32,
    )
    with pytest.raises(PortableError):
        encode_snapshot(broken)


def test_portable_snapshot_rejects_reserved_and_invalid_entries() -> None:
    rules = ExcludeRules(())
    with pytest.raises(PortableError):
        from_hash_snapshot(
            snapshot(
                Role.DST,
                rules,
                [entry(".qfs/hashes-dst.sqlite3", data=b"x")],
            )
        )
    with pytest.raises(PortableError):
        from_hash_snapshot(
            snapshot(
                Role.DST,
                rules,
                [Entry(rel_path="bad.txt", path_key="bad.txt", kind=EntryKind.FILE)],
            )
        )
    bad = PortableSnapshot(
        role=Role.DST,
        profile="posix",
        rules=(),
        rules_json="[]",
        rules_sha256="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        created_ns=1,
        entries=(PortableEntry(rel_path="b", kind=EntryKind.FILE, size=1, mtime_ns=1, digest=b"x" * 32), PortableEntry(rel_path="a", kind=EntryKind.DIR)),
        content_digest=b"\x00" * 32,
    )
    with pytest.raises(PortableError):
        encode_snapshot(bad)


def test_planner_uses_target_profile_and_reports_source_collisions() -> None:
    rules = ExcludeRules(())
    data = b"same"
    src_entries = [
        Entry(
            rel_path="Dir/File.TXT",
            path_key="Dir/File.TXT",
            kind=EntryKind.FILE,
            size=len(data),
            mtime_ns=1,
            digest=blake3.blake3(data).digest(),
        )
    ]
    src = HashSnapshot(
        role=Role.SRC,
        rules=rules.patterns,
        rules_json=rules.canonical_json,
        rules_sha256=rules.digest,
        created_ns=1,
        entries={item.path_key: item for item in src_entries},
        profile="posix",
    )
    dst_entry = Entry(
        rel_path="dir/file.txt",
        path_key="dir/file.txt",
        kind=EntryKind.FILE,
        size=len(data),
        mtime_ns=1,
        digest=blake3.blake3(data).digest(),
    )
    dst = HashSnapshot(
        role=Role.DST,
        rules=rules.patterns,
        rules_json=rules.canonical_json,
        rules_sha256=rules.digest,
        created_ns=1,
        entries={dst_entry.path_key: dst_entry},
        profile="windows",
    )
    plan = build_plan(src, dst, target_profile=WINDOWS)
    assert plan.noop_files == 1
    assert plan.transfers == []

    colliding_entries = [
        Entry(
            rel_path="Dir/File.TXT",
            path_key="Dir/File.TXT",
            kind=EntryKind.FILE,
            size=len(data),
            mtime_ns=1,
            digest=blake3.blake3(data).digest(),
        ),
        Entry(
            rel_path="dir/file.txt",
            path_key="dir/file.txt",
            kind=EntryKind.FILE,
            size=len(data),
            mtime_ns=1,
            digest=blake3.blake3(data).digest(),
        ),
    ]
    colliding = HashSnapshot(
        role=Role.SRC,
        rules=rules.patterns,
        rules_json=rules.canonical_json,
        rules_sha256=rules.digest,
        created_ns=1,
        entries={item.path_key: item for item in colliding_entries},
        profile="posix",
    )
    with pytest.raises(PlanError):
        build_plan(colliding, dst, target_profile=WINDOWS)


def test_table_roundtrip_records_profile(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    rules = ExcludeRules(("*.tmp",))
    source = _sample_snapshot()
    write_snapshot(root, Role.DST, rules, source.entries)
    loaded = load_snapshot(root, Role.DST)
    assert loaded.profile == default_profile().name
    rebuilt = to_hash_snapshot(
        from_hash_snapshot(loaded), target_profile=default_profile()
    )
    assert set(rebuilt.entries) == set(loaded.entries)


def test_table_rejects_unknown_profile(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    rules = ExcludeRules(())
    write_snapshot(root, Role.SRC, rules, {})
    path = root / ".qfs" / "hashes-src.sqlite3"
    import sqlite3

    conn = sqlite3.connect(path)
    conn.execute("UPDATE meta SET value='weird' WHERE key='path_profile'")
    conn.commit()
    conn.close()
    with pytest.raises(TableError):
        load_snapshot(root, Role.SRC)
