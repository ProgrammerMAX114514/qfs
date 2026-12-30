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

import hashlib
import os
import sqlite3
import struct
from types import SimpleNamespace

import blake3
import pytest

from qfs import hashing
from qfs.agent_config import AgentConfig, AgentRoot, resolve_target
from qfs.errors import (
    PlanError,
    PortableError,
    RemoteError,
    RootError,
    TableError,
    UsageError,
)
from qfs.exclude import ExcludeRules
from qfs.fs import scan_tree, validate_rel_path
from qfs.models import Entry, EntryKind, HashSnapshot, Role
from qfs.net.execution import AgentExecution
from qfs.net.permissions import RootMode
from qfs.net.uri import parse_remote_target, validate_subpath
from qfs.pathprofiles import (
    MAX_REL_PATH_BYTES,
    POSIX,
    WINDOWS,
    has_forbidden_controls,
    path_rule_violation,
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


def _entry(rel_path: str, data: bytes = b"x", profile=POSIX) -> Entry:
    key = profile.key(rel_path)
    return Entry(
        rel_path=rel_path,
        path_key=key,
        kind=EntryKind.FILE,
        size=len(data),
        mtime_ns=1,
        digest=blake3.blake3(data).digest(),
    )


def _snapshot(
    role: Role,
    entries: list[Entry],
    *,
    profile: str,
    rules: ExcludeRules | None = None,
) -> HashSnapshot:
    active_rules = rules or ExcludeRules(())
    return HashSnapshot(
        role=role,
        rules=active_rules.patterns,
        rules_json=active_rules.canonical_json,
        rules_sha256=active_rules.digest,
        created_ns=1,
        entries={item.path_key: item for item in entries},
        profile=profile,
    )


def _rule_violation(rel_path: object, profile=POSIX) -> str | None:
    return path_rule_violation(rel_path, profile)


@pytest.mark.parametrize("profile", [POSIX, WINDOWS])
def test_global_path_rules_apply_to_every_profile(profile) -> None:
    for bad in (
        "",
        "/absolute",
        "trailing/",
        "a//b",
        ".",
        "..",
        "a/./b",
        "a/../b",
        ".qfs",
        ".QFS",
        ".QFS/state",
        "dir/.qfs/file",
        "a/.QfS",
    ):
        assert _rule_violation(bad, profile) is not None, bad
        with pytest.raises(RootError):
            validate_rel_path(bad, profile)

    for bad in (
        "bad\x00name",
        "bad\x01name",
        "bad\nname",
        "bad\rname",
        "bad\tname",
        "bad\x1bname",
        "bad\x7fname",
        "bad\x85name",
        "bad\x9fname",
    ):
        assert _rule_violation(bad, profile) == "control", bad
        assert has_forbidden_controls(bad)
        with pytest.raises(RootError):
            validate_rel_path(bad, profile)

    assert not has_forbidden_controls("normal/路径.txt")
    assert _rule_violation("normal/路径.txt", profile) is None
    validate_rel_path("normal/路径.txt", profile)

    at_limit = "a" * MAX_REL_PATH_BYTES
    assert _rule_violation(at_limit, profile) is None
    validate_rel_path(at_limit, profile)
    assert _rule_violation("a" * (MAX_REL_PATH_BYTES + 1), profile) == "too_long"
    with pytest.raises(RootError):
        validate_rel_path("a" * (MAX_REL_PATH_BYTES + 1), profile)

    utf8_at_limit = "\u00e9" * (MAX_REL_PATH_BYTES // 2)
    assert _rule_violation(utf8_at_limit, profile) is None
    assert (
        _rule_violation(utf8_at_limit + "\u00e9", profile) == "too_long"
    )


def test_posix_special_names_pass_only_posix_profile() -> None:
    posix_names = (
        "CON",
        "NUL.txt",
        "COM1.log",
        "LPT9",
        "foo.",
        "trailing ",
        "a:b",
        "back\\slash",
        "a<b>c",
        'question?mark',
        "star*name",
        'pipe|x',
        'quote"x',
    )
    for name in posix_names:
        assert _rule_violation(name, POSIX) is None, name
        validate_rel_path(name, POSIX)
        assert _rule_violation(name, WINDOWS) is not None, name
        with pytest.raises(RootError):
            validate_rel_path(name, WINDOWS)

    assert _rule_violation("space name.txt", WINDOWS) is None
    assert _rule_violation("dir/ok name.txt", WINDOWS) is None
    assert _rule_violation("dir/CON.txt", WINDOWS) == "windows_reserved"
    assert _rule_violation("dir/a:b", WINDOWS) == "windows_chars"
    assert _rule_violation("dir/trailing.", WINDOWS) == "windows_trailing"


def test_uri_subpath_stays_strict_on_posix(monkeypatch) -> None:
    monkeypatch.setattr(
        "qfs.pathprofiles.default_profile", lambda: POSIX
    )
    assert validate_subpath("") == ""
    assert validate_subpath("photos/2026") == "photos/2026"

    for bad in (
        "a:b",
        "back\\slash",
        "CON",
        "foo.",
        "foo ",
        ".qfs",
        ".QFS/x",
        "dir/.qfs/file",
        "a//b",
        "..",
        "a/",
        "/a",
        "bad\x00name",
        "bad\x1bname",
        "bad\x7fname",
        "bad\x85name",
        "a" * (MAX_REL_PATH_BYTES + 1),
    ):
        with pytest.raises(UsageError):
            validate_subpath(bad)

    assert parse_remote_target("qfs://host/alias/photos/2026").subpath == (
        "photos/2026"
    )
    for bad_uri in (
        "qfs://host/alias/a:b",
        "qfs://host/alias/CON",
        "qfs://host/alias/foo.",
        "qfs://host/alias/bad\x85name",
        "qfs://host/alias/bad\nname",
        "qfs://host/alias/bad\tname",
        "qfs://host/alias/bad\rname",
        "qfs://host/alias/bad\x7fname",
        "qfs://host/alias/" + "a" * (MAX_REL_PATH_BYTES + 1),
    ):
        with pytest.raises(UsageError):
            parse_remote_target(bad_uri)


def _raw_snapshot_wire(profile: str, rel_path: str) -> bytes:
    def pack_str(value: str) -> bytes:
        raw = value.encode("utf-8")
        return struct.pack(">I", len(raw)) + raw

    rules_json = "[]"
    rules_sha = hashlib.sha256(rules_json.encode("utf-8")).hexdigest()
    body = b"".join(
        (
            bytes((1, 0)),
            pack_str(profile),
            pack_str(rules_json),
            pack_str(rules_sha),
            struct.pack(">Q", 1),
            struct.pack(">Q", 1),
            pack_str(rel_path),
            bytes((0,)),
            b"\x01" + struct.pack(">Q", 0),
            b"\x01" + struct.pack(">q", 0),
            b"\x01" + b"x" * 32,
        )
    )
    header = struct.pack(
        ">8sB3s32sQQ",
        b"QFSNAP01",
        0,
        b"\x00\x00\x00",
        blake3.blake3(body).digest(),
        len(body),
        len(body),
    )
    return header + body


def test_portable_snapshot_validates_by_declared_and_target_profile() -> None:
    rules = ExcludeRules(())
    posix_source = snapshot(
        Role.DST,
        rules,
        [entry("a:b", data=b"content")],
    )
    portable = from_hash_snapshot(posix_source, profile="posix")
    assert [item.rel_path for item in portable.entries] == ["a:b"]
    wire = encode_snapshot(portable, compress=True)
    decoded = decode_snapshot(wire)
    assert decoded.profile == "posix"
    assert [item.rel_path for item in decoded.entries] == ["a:b"]
    assert to_hash_snapshot(decoded).profile == "posix"

    with pytest.raises(PortableError):
        from_hash_snapshot(posix_source, profile="windows")
    with pytest.raises(PortableError):
        to_hash_snapshot(decoded, target_profile=WINDOWS)

    for bad in ("bad\x1bname", "dir/.QFS/file", "a" * (MAX_REL_PATH_BYTES + 1)):
        bad_source = snapshot(Role.DST, rules, [entry(bad, data=b"x")])
        with pytest.raises(PortableError):
            from_hash_snapshot(bad_source, profile="posix")

    with pytest.raises(PortableError):
        decode_snapshot(_raw_snapshot_wire("windows", "CON.txt"))
    with pytest.raises(PortableError):
        decode_snapshot(_raw_snapshot_wire("posix", "bad\x1bname"))
    decoded_posix = decode_snapshot(_raw_snapshot_wire("posix", "a:b"))
    assert decoded_posix.entries[0].rel_path == "a:b"

    for profile, rel_path in (
        ("windows", "CON.txt"),
        ("posix", "bad\x1bname"),
        ("posix", ".QFS/file"),
    ):
        bad_portable = PortableSnapshot(
            role=Role.SRC,
            profile=profile,
            rules=(),
            rules_json="[]",
            rules_sha256=hashlib.sha256(b"[]").hexdigest(),
            created_ns=1,
            entries=(
                PortableEntry(
                    rel_path=rel_path,
                    kind=EntryKind.FILE,
                    size=0,
                    mtime_ns=0,
                    digest=b"x" * 32,
                ),
            ),
            content_digest=b"\x00" * 32,
        )
        with pytest.raises(PortableError):
            encode_snapshot(bad_portable)


def test_tables_use_table_profile_and_reject_invalid_rows(tmp_path) -> None:
    rules = ExcludeRules(())
    root = tmp_path / "posix-table"
    root.mkdir()
    entries = [
        _entry(name, profile=POSIX)
        for name in ("CON", "foo.", "a:b", "back\\slash", "dir/ok.txt")
    ]
    write_snapshot(
        root,
        Role.SRC,
        rules,
        {item.path_key: item for item in entries},
        profile=POSIX,
    )
    loaded = load_snapshot(root, Role.SRC)
    assert loaded.profile == "posix"
    assert {item.rel_path for item in loaded.entries.values()} == {
        "CON",
        "foo.",
        "a:b",
        "back\\slash",
        "dir/ok.txt",
    }
    with pytest.raises(TableError):
        write_snapshot(
            tmp_path / "windows-table-reject",
            Role.SRC,
            rules,
            {item.path_key: item for item in entries},
            profile=WINDOWS,
        )

    table_root = tmp_path / "windows-table"
    table_root.mkdir()
    write_snapshot(table_root, Role.SRC, rules, {}, profile=WINDOWS)
    table_file = table_root / ".qfs" / "hashes-src.sqlite3"
    for bad in (
        "CON.txt",
        "a:b",
        "bad\x1bname",
        "bad\x85name",
        ".QFS/data",
        "dir/.qfs/file",
        "a" * (MAX_REL_PATH_BYTES + 1),
    ):
        conn = sqlite3.connect(table_file)
        try:
            conn.execute(
                "INSERT INTO entries (path_key, rel_path, kind, size, mtime_ns, digest)"
                " VALUES (?, ?, 'file', 1, 1, ?)",
                (bad.lower(), bad, b"x" * 32),
            )
            conn.commit()
        finally:
            conn.close()
        try:
            with pytest.raises(TableError):
                load_snapshot(table_root, Role.SRC)
        finally:
            conn = sqlite3.connect(table_file)
            try:
                conn.execute(
                    "DELETE FROM entries WHERE rel_path = ?", (bad,)
                )
                conn.commit()
            finally:
                conn.close()


def test_planner_rejects_paths_invalid_for_target_profile() -> None:
    posix_src = _snapshot(
        Role.SRC,
        [_entry("a:b", profile=POSIX)],
        profile="posix",
    )
    windows_dst = _snapshot(Role.DST, [], profile="windows")
    posix_dst = _snapshot(Role.DST, [], profile="posix")

    with pytest.raises(PlanError):
        build_plan(posix_src, windows_dst, target_profile=WINDOWS)
    plan = build_plan(posix_src, posix_dst, target_profile=POSIX)
    assert [item.target_rel_path for item in plan.transfers] == ["a:b"]

    for bad in ("bad\x1bname", "a/.QFS/file", "a" * (MAX_REL_PATH_BYTES + 1)):
        bad_src = _snapshot(
            Role.SRC,
            [_entry(bad, profile=POSIX)],
            profile="posix",
        )
        with pytest.raises(PlanError):
            build_plan(bad_src, posix_dst, target_profile=POSIX)

    bad_dst = _snapshot(
        Role.DST,
        [_entry("CON.txt", profile=WINDOWS)],
        profile="windows",
    )
    with pytest.raises(PlanError):
        build_plan(_snapshot(Role.SRC, [], profile="posix"), bad_dst, target_profile=WINDOWS)


def test_agent_resolve_target_uses_local_profile(tmp_path, monkeypatch) -> None:
    root = tmp_path / "root"
    root.mkdir()
    config = AgentConfig(
        roots=[AgentRoot(alias="backup", path=str(root), mode=RootMode.FULL)]
    )
    monkeypatch.setattr(
        "qfs.pathprofiles.default_profile", lambda: WINDOWS
    )
    with pytest.raises(RemoteError) as excinfo:
        resolve_target(config, "backup", "a:b")
    assert excinfo.value.code == "invalid_path"

    monkeypatch.setattr(
        "qfs.pathprofiles.default_profile", lambda: POSIX
    )
    monkeypatch.setattr(
        "qfs.agent_config._check_real_dir_chain",
        lambda _root, _target: None,
    )
    resolved = resolve_target(config, "backup", "a:b")
    assert resolved.subpath == "a:b"


def test_agent_execution_rejects_source_paths_for_windows_target(
    tmp_path, monkeypatch
) -> None:
    rules = ExcludeRules(())
    root = tmp_path / "dst"
    root.mkdir()
    write_snapshot(root, Role.DST, rules, {}, profile=WINDOWS)
    dst_snapshot = load_snapshot(root, Role.DST)
    baseline = from_hash_snapshot(dst_snapshot).content_digest.hex()

    src_snapshot = _snapshot(
        Role.SRC,
        [_entry("a:b", profile=POSIX)],
        profile="posix",
        rules=rules,
    )
    body = encode_snapshot(from_hash_snapshot(src_snapshot), compress=True)
    config = AgentConfig(
        roots=[AgentRoot(alias="backup", path=str(root), mode=RootMode.FULL)]
    )

    class _Trusted:
        def verify(self, _client_id: str) -> None:
            pass

    server = SimpleNamespace(
        trusted=_Trusted(),
        config=config,
        checkpoint_bytes=1024,
        checkpoint_seconds=1.0,
        audit=SimpleNamespace(write=lambda **_kwargs: None),
    )
    params = {
        "alias": "backup",
        "subpath": "",
        "options": {},
        "use_existing_tables": False,
        "baseline_digest": baseline,
        "plan_digest": "0" * 64,
    }
    with pytest.raises(RemoteError) as excinfo:
        AgentExecution.begin(
            server,
            client_id="a" * 64,
            params=params,
            body=body,
        )
    assert excinfo.value.code == "invalid_path"


@pytest.mark.skipif(
    os.name == "nt",
    reason="requires POSIX filename rules on the local filesystem",
)
def test_posix_scan_accepts_special_names(tmp_path) -> None:
    root = tmp_path / "posix-root"
    root.mkdir()
    names = ("CON", "NUL.txt", "foo.", "a:b", "back\\slash", "trailing ")
    for name in names:
        (root / name).write_bytes(b"x")
    build = hashing.hash_root(root, Role.SRC, ExcludeRules(()))
    assert {item.rel_path for item in build.snapshot.entries.values()} == set(
        names
    )


def test_scan_skips_nested_reserved_qfs_segments(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "keep.txt").write_bytes(b"ok")
    nested = root / "sub" / ".qfs"
    nested.mkdir(parents=True)
    (nested / "payload.bin").write_bytes(b"secret")
    nested_upper = root / "other" / ".QFS"
    nested_upper.mkdir(parents=True)
    (nested_upper / "payload.bin").write_bytes(b"secret")

    scanned = scan_tree(root, ExcludeRules(()))
    assert scanned.errors == []
    assert len(scanned.warnings) == 2
    assert all(".qfs" in warning.lower() for warning in scanned.warnings)
    assert {entry.rel_path for entry in scanned.entries.values()} == {
        "keep.txt",
        "sub",
        "other",
    }

    build = hashing.hash_root(root, Role.SRC, ExcludeRules(()))
    assert build.snapshot.entries
    assert {entry.rel_path for entry in build.snapshot.entries.values()} == {
        "keep.txt",
        "sub",
        "other",
    }
    assert len(build.warnings) == 2
    assert not any(
        ".qfs" in entry.rel_path.lower()
        for entry in build.snapshot.entries.values()
    )
