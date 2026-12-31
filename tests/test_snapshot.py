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

import re
import struct
import time
from pathlib import Path

import pytest

from qfs import cli, hashing
from qfs.errors import SnapshotError
from qfs.exclude import ExcludeRules
from qfs.models import Role
from qfs.net.identity import PeerStore, load_or_create_identity
from qfs.snapshot_store import (
    MAGIC,
    SnapshotStore,
    export_snapshot,
    parse_snapshot_ref,
)

_REF_RE = re.compile(r"snap-[0-9a-f]{16}")


def _cli(args: list[str], capsys) -> tuple[int, str, str]:
    code = cli.main([*args, "--lang", "zh_CN", "--color", "never"])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _write_tree(root: Path, files: dict[str, bytes]) -> None:
    for rel, data in files.items():
        path = root.joinpath(*rel.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def _setup_states(tmp_path: Path, monkeypatch, name: str = "client") -> tuple[Path, Path]:
    state = tmp_path / f"{name}-state"
    store = tmp_path / f"{name}-snapshot-store"
    monkeypatch.setenv("QFS_CLIENT_STATE_DIR", str(state))
    monkeypatch.setenv("QFS_SNAPSHOT_STORE_DIR", str(store))
    return state, store


def _ref_from_output(text: str) -> str:
    match = _REF_RE.search(text)
    assert match is not None, text
    return match.group(0)


def test_snapshot_export_import_list_remove_and_offline_plan(
    tmp_path, monkeypatch, capsys
) -> None:
    state, store_dir = _setup_states(tmp_path, monkeypatch, "alice")
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    _write_tree(
        src,
        {"a.txt": b"new a", "b.txt": b"only src", "same.txt": b"same"},
    )
    _write_tree(
        dst,
        {"a.txt": b"old a", "same.txt": b"same", "extra.txt": b"extra"},
    )
    rules = ExcludeRules(())
    hashing.hash_root(src, Role.SRC, rules)
    hashing.hash_root(dst, Role.DST, rules)
    src_table = (src / ".qfs" / "hashes-src.sqlite3").read_bytes()
    dst_table = (dst / ".qfs" / "hashes-dst.sqlite3").read_bytes()

    src_file = tmp_path / "src.qfsnap"
    dst_file = tmp_path / "dst.qfsnap"
    code, out, err = _cli(
        [
            "snapshot",
            "export",
            str(src),
            "--role",
            "src",
            "--output",
            str(src_file),
            "--valid-for-hours",
            "24",
        ],
        capsys,
    )
    assert code == 0, out + err
    assert "已导出签名快照" in out
    assert "角色：src，3 个条目" in out
    assert "过期时间：" in out and "未设置" not in out
    assert "不加密文件名或路径" in out
    assert src_file.is_file() and src_file.read_bytes().startswith(MAGIC)

    code, out, err = _cli(
        [
            "snapshot",
            "export",
            str(dst),
            "--role",
            "dst",
            "--output",
            str(dst_file),
        ],
        capsys,
    )
    assert code == 0, out + err
    assert "过期时间：未设置" in out

    code, out, err = _cli(
        ["snapshot", "import", str(src_file)], capsys
    )
    assert code == 0, out + err
    src_ref = _ref_from_output(out)
    assert "已导入签名快照" in out
    assert "本机设备" in out
    code, out, err = _cli(
        ["snapshot", "import", str(dst_file)], capsys
    )
    assert code == 0, out + err
    dst_ref = _ref_from_output(out)
    assert src_ref != dst_ref

    # Duplicate import of the same file is rejected with its existing ref.
    code, out, err = _cli(
        ["snapshot", "import", str(src_file)], capsys
    )
    assert code == 2
    assert "该快照已导入" in err and src_ref in err

    # Imported snapshots live only in the import area; role tables untouched.
    assert (src / ".qfs" / "hashes-src.sqlite3").read_bytes() == src_table
    assert (dst / ".qfs" / "hashes-dst.sqlite3").read_bytes() == dst_table
    store = SnapshotStore(store_dir)
    assert {record.ref for record in store.list_records()} == {src_ref, dst_ref}
    assert not (src / ".qfs" / "imported").exists()

    code, out, err = _cli(["snapshot", "list"], capsys)
    assert code == 0
    assert src_ref in out and dst_ref in out
    assert "角色 src" in out and "角色 dst" in out
    assert "本机设备" in out

    # Offline planning using two imported refs.
    code, out, err = _cli(
        [
            "plan",
            f"snapshot:{src_ref}",
            f"snapshot:{dst_ref}",
            "--delete",
            "--no-pager",
        ],
        capsys,
    )
    assert code == 0, out + err
    assert "同步计划" in out
    assert "传输文件：2 个（新增 1，覆盖 1）" in out
    assert "删除 extra.txt" in out
    assert "使用导入快照进行离线规划" in out
    assert "真正执行仍需连接目标端并核对基线" in out
    # Offline planning did not modify target files.
    assert (dst / "a.txt").read_bytes() == b"old a"
    assert (dst / "extra.txt").read_bytes() == b"extra"

    # Either side can be an imported ref; the other uses a local table.
    code, out, err = _cli(
        ["plan", str(src), f"snapshot:{dst_ref}", "--no-pager"], capsys
    )
    assert code == 0, out + err
    assert "同步计划" in out
    code, out, err = _cli(
        ["plan", f"snapshot:{src_ref}", str(dst), "--no-pager"], capsys
    )
    assert code == 0, out + err
    assert "同步计划" in out

    # Role mismatch is rejected.
    code, out, err = _cli(
        ["plan", f"snapshot:{dst_ref}", str(src), "--no-pager"], capsys
    )
    assert code == 2
    assert "需要 src 角色" in err and "角色为 dst" in err

    # Invalid reference syntax and missing snapshot.
    code, out, err = _cli(
        ["plan", "snapshot:bad", f"snapshot:{dst_ref}", "--no-pager"],
        capsys,
    )
    assert code == 2
    assert "无效的导入快照引用" in err
    code, out, err = _cli(
        [
            "plan",
            "snapshot:snap-0000000000000000",
            f"snapshot:{dst_ref}",
            "--no-pager",
        ],
        capsys,
    )
    assert code == 2
    assert "找不到导入快照" in err

    code, out, err = _cli(["snapshot", "remove", src_ref], capsys)
    assert code == 0, out + err
    assert "已移除导入快照" in out and src_ref in out
    assert not (store_dir / f"{src_ref}.qfsnap").exists()
    code, out, err = _cli(["snapshot", "list"], capsys)
    assert src_ref not in out and dst_ref in out
    code, out, err = _cli(["snapshot", "remove", src_ref], capsys)
    assert code == 2 and "找不到导入快照" in err


def test_snapshot_export_requires_existing_role_table(tmp_path, monkeypatch, capsys) -> None:
    _setup_states(tmp_path, monkeypatch, "missing")
    root = tmp_path / "root"
    root.mkdir()
    code, out, err = _cli(
        [
            "snapshot",
            "export",
            str(root),
            "--role",
            "dst",
            "--output",
            str(tmp_path / "x.qfsnap"),
        ],
        capsys,
    )
    assert code == 2
    assert "缺少 dst 角色哈希表" in err


def test_snapshot_tamper_rejected_and_store_unchanged(
    tmp_path, monkeypatch, capsys
) -> None:
    _setup_states(tmp_path, monkeypatch, "tamper")
    src = tmp_path / "src"
    src.mkdir()
    _write_tree(src, {"a.txt": b"content"})
    hashing.hash_root(src, Role.SRC, ExcludeRules(()))
    good = tmp_path / "good.qfsnap"
    code, out, err = _cli(
        [
            "snapshot",
            "export",
            str(src),
            "--role",
            "src",
            "--output",
            str(good),
        ],
        capsys,
    )
    assert code == 0, out + err
    raw = bytearray(good.read_bytes())

    tampered = bytearray(raw)
    tampered[-1] ^= 0x01
    tampered_path = tmp_path / "tampered-payload.qfsnap"
    tampered_path.write_bytes(bytes(tampered))
    code, out, err = _cli(
        ["snapshot", "import", str(tampered_path)], capsys
    )
    assert code == 2
    assert "签名无效" in err

    sig_tampered = bytearray(raw)
    header_len, sig_len = struct.unpack_from(">HH", raw, len(MAGIC))
    sig_start = len(MAGIC) + 4 + header_len
    assert sig_len == 64
    sig_tampered[sig_start + 3] ^= 0x01
    sig_path = tmp_path / "tampered-signature.qfsnap"
    sig_path.write_bytes(bytes(sig_tampered))
    code, out, err = _cli(["snapshot", "import", str(sig_path)], capsys)
    assert code == 2
    assert "签名无效" in err

    header_tampered = bytearray(raw)
    header_tampered[len(MAGIC) + 4 + 5] ^= 0x01
    header_path = tmp_path / "tampered-header.qfsnap"
    header_path.write_bytes(bytes(header_tampered))
    code, out, err = _cli(["snapshot", "import", str(header_path)], capsys)
    assert code == 2

    bad_magic = tmp_path / "bad.qfsnap"
    bad_magic.write_bytes(b"NOTQFSNAPSHOT")
    code, out, err = _cli(["snapshot", "import", str(bad_magic)], capsys)
    assert code == 2
    assert "标识或版本无效" in err

    truncated = tmp_path / "truncated.qfsnap"
    truncated.write_bytes(bytes(raw[:20]))
    code, out, err = _cli(["snapshot", "import", str(truncated)], capsys)
    assert code == 2
    assert "被截断" in err

    code, out, err = _cli(["snapshot", "list"], capsys)
    assert code == 0 and "导入区为空" in out
    assert SnapshotStore().list_records() == []


def test_snapshot_unknown_device_warning_and_expiry_prompt(
    tmp_path, monkeypatch, capsys
) -> None:
    _setup_states(tmp_path, monkeypatch, "alice")
    src = tmp_path / "src"
    src.mkdir()
    _write_tree(src, {"a.txt": b"content"})
    hashing.hash_root(src, Role.SRC, ExcludeRules(()))
    exported = tmp_path / "alice-src.qfsnap"
    result = export_snapshot(
        src,
        Role.SRC,
        exported,
        valid_for_hours=1,
        now_ns=time.time_ns() - 3 * 3600 * 1_000_000_000,
    )
    assert result.expires_at_ns is not None

    # Switch to a different device with no trust records: signer is unknown
    # and the snapshot is already expired.
    _setup_states(tmp_path, monkeypatch, "bob")
    code, out, err = _cli(
        ["snapshot", "import", str(exported)], capsys
    )
    assert code == 0, out + err
    ref = _ref_from_output(out)
    assert "未知设备（请人工核对设备指纹）" in out
    assert result.device_id in out
    assert "警告：该快照已过期" in out

    code, out, err = _cli(["snapshot", "list"], capsys)
    assert code == 0
    assert ref in out and "未知设备" in out and "已过期" in out

    # Offline plan repeats unknown-device and expiry warnings.
    dst_file = tmp_path / "bob-dst.qfsnap"
    dst = tmp_path / "dst"
    dst.mkdir()
    _write_tree(dst, {"a.txt": b"old"})
    hashing.hash_root(dst, Role.DST, ExcludeRules(()))
    code, out, err = _cli(
        [
            "snapshot",
            "export",
            str(dst),
            "--role",
            "dst",
            "--output",
            str(dst_file),
        ],
        capsys,
    )
    assert code == 0, out + err
    code, out, err = _cli(
        ["snapshot", "import", str(dst_file)], capsys
    )
    assert code == 0, out + err
    dst_ref = _ref_from_output(out)
    code, out, err = _cli(
        [
            "plan",
            f"snapshot:{ref}",
            f"snapshot:{dst_ref}",
            "--no-pager",
        ],
        capsys,
    )
    assert code == 0, out + err
    assert "导入快照已过期" in out
    assert "签名设备不在本机已知设备中" in out
    assert result.device_id in out
    assert "同步计划" in out


def test_snapshot_rules_mismatch_blocks_offline_plan(
    tmp_path, monkeypatch, capsys
) -> None:
    _setup_states(tmp_path, monkeypatch, "rules")
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    _write_tree(src, {"a.txt": b"a", "skip.log": b"log"})
    _write_tree(dst, {})
    hashing.hash_root(src, Role.SRC, ExcludeRules(("*.log",)))
    hashing.hash_root(dst, Role.DST, ExcludeRules(()))
    src_file = tmp_path / "src.qfsnap"
    dst_file = tmp_path / "dst.qfsnap"
    for root, role, output in (
        (src, "src", src_file),
        (dst, "dst", dst_file),
    ):
        code, out, err = _cli(
            [
                "snapshot",
                "export",
                str(root),
                "--role",
                role,
                "--output",
                str(output),
            ],
            capsys,
        )
        assert code == 0, out + err
    code, out, err = _cli(["snapshot", "import", str(src_file)], capsys)
    assert code == 0, out + err
    src_ref = _ref_from_output(out)
    code, out, err = _cli(["snapshot", "import", str(dst_file)], capsys)
    assert code == 0, out + err
    dst_ref = _ref_from_output(out)

    code, out, err = _cli(
        [
            "plan",
            f"snapshot:{src_ref}",
            f"snapshot:{dst_ref}",
            "--no-pager",
        ],
        capsys,
    )
    assert code == 2
    assert "排除规则不一致" in err

    assert parse_snapshot_ref(f"snapshot:{src_ref}") == src_ref
    assert parse_snapshot_ref(f"snap:{src_ref}") == src_ref
    assert parse_snapshot_ref("some/local/path") is None


def test_snapshot_strict_trust_and_expiry_flags(
    tmp_path, monkeypatch, capsys
) -> None:
    _setup_states(tmp_path, monkeypatch, "alice")
    src = tmp_path / "src"
    src.mkdir()
    _write_tree(src, {"a.txt": b"content"})
    hashing.hash_root(src, Role.SRC, ExcludeRules(()))
    expired = tmp_path / "expired.qfsnap"
    export_snapshot(
        src,
        Role.SRC,
        expired,
        valid_for_hours=1,
        now_ns=time.time_ns() - 3 * 3600 * 1_000_000_000,
    )

    # A snapshot signed by the local device is trusted under strict mode.
    code, out, err = _cli(
        [
            "snapshot",
            "import",
            str(expired),
            "--require-trusted-snapshot",
        ],
        capsys,
    )
    assert code == 0, out + err

    # Under a fresh device (bob) the snapshot is unknown and expired.
    _setup_states(tmp_path, monkeypatch, "bob")
    code, out, err = _cli(
        [
            "snapshot",
            "import",
            str(expired),
            "--reject-expired-snapshot",
        ],
        capsys,
    )
    assert code == 2
    assert "已过期" in err and "拒绝" in err
    code, out, err = _cli(
        [
            "snapshot",
            "import",
            str(expired),
            "--require-trusted-snapshot",
        ],
        capsys,
    )
    assert code == 2
    assert "可信设备" in err
    code, out, err = _cli(["snapshot", "list"], capsys)
    assert code == 0 and "导入区为空" in out

    # Default import and planning remain lenient (warnings only).
    code, out, err = _cli(
        ["snapshot", "import", str(expired)], capsys
    )
    assert code == 0, out + err
    ref = _ref_from_output(out)
    dst = tmp_path / "dst"
    dst.mkdir()
    _write_tree(dst, {"a.txt": b"old"})
    hashing.hash_root(dst, Role.DST, ExcludeRules(()))
    code, out, err = _cli(
        ["plan", f"snapshot:{ref}", str(dst), "--no-pager"], capsys
    )
    assert code == 0, out + err
    assert "导入快照已过期" in out

    code, out, err = _cli(
        [
            "plan",
            f"snapshot:{ref}",
            str(dst),
            "--no-pager",
            "--reject-expired-snapshot",
        ],
        capsys,
    )
    assert code == 2
    assert "已过期" in err and "拒绝" in err
    code, out, err = _cli(
        [
            "plan",
            f"snapshot:{ref}",
            str(dst),
            "--no-pager",
            "--require-trusted-snapshot",
        ],
        capsys,
    )
    assert code == 2
    assert "可信设备" in err


def test_snapshot_strict_trust_recomputes_and_fails_closed(
    tmp_path, monkeypatch, capsys
) -> None:
    state, _store_dir = _setup_states(tmp_path, monkeypatch, "main")
    load_or_create_identity(state)
    peer_state = tmp_path / "peer-state"
    peer_identity = load_or_create_identity(peer_state)
    PeerStore(state).add(
        cert_pem=peer_identity.cert_pem,
        host="127.0.0.1",
        port=7443,
        name="peer",
    )
    src = tmp_path / "src"
    src.mkdir()
    _write_tree(src, {"a.txt": b"content"})
    hashing.hash_root(src, Role.SRC, ExcludeRules(()))
    snapshot = tmp_path / "peer.qfsnap"
    export_snapshot(src, Role.SRC, snapshot, identity=peer_identity)

    code, out, err = _cli(
        [
            "snapshot",
            "import",
            str(snapshot),
            "--require-trusted-snapshot",
        ],
        capsys,
    )
    assert code == 0, out + err
    ref = _ref_from_output(out)
    dst = tmp_path / "dst"
    dst.mkdir()
    _write_tree(dst, {"a.txt": b"old"})
    hashing.hash_root(dst, Role.DST, ExcludeRules(()))
    code, out, err = _cli(
        [
            "plan",
            f"snapshot:{ref}",
            str(dst),
            "--no-pager",
            "--require-trusted-snapshot",
        ],
        capsys,
    )
    assert code == 0, out + err

    # Revoking the peer rejects under strict mode even though the stored
    # ImportedSnapshot.trusted flag is still true.
    assert SnapshotStore().get(ref).trusted is True
    PeerStore(state).remove(peer_identity.device_id)
    assert SnapshotStore().get(ref).trusted is True
    code, out, err = _cli(
        [
            "plan",
            f"snapshot:{ref}",
            str(dst),
            "--no-pager",
            "--require-trusted-snapshot",
        ],
        capsys,
    )
    assert code == 2
    assert "可信设备" in err

    # Corrupt trust state fails closed at load and import time.
    (state / "peers.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(SnapshotError) as excinfo:
        SnapshotStore().load_verified(
            ref, expected_role=Role.SRC, require_trusted=True
        )
    assert "信任状态" in str(excinfo.value)
    code, out, err = _cli(
        [
            "snapshot",
            "import",
            str(snapshot),
            "--require-trusted-snapshot",
        ],
        capsys,
    )
    assert code == 2
    assert "信任状态" in err
