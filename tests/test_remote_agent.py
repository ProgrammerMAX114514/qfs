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

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from qfs import cli
from qfs.agent_cli import run_pair_command
from qfs.agent_config import (
    AgentConfigStore,
    effective_config,
    parse_root_override,
)
from qfs.net.client import (
    RemoteSession,
    remote_list_dir,
    remote_table_snapshot,
)
from qfs.net.identity import (
    PeerStore,
    TrustedClients,
    client_state_dir,
    load_or_create_identity,
)
from qfs.net.limits import NetLimits
from qfs.net.pairing import pair_with_agent
from qfs.net.permissions import RootMode
from qfs.net.server import AgentServer
from qfs.net.transport import (
    ALPN_SESSION,
    create_session_client_ssl_context,
    open_client_tls,
)
from qfs.errors import RemoteError
from qfs.models import Role


class AgentEnv:
    def __init__(
        self,
        tmp_path: Path,
        monkeypatch,
        mode: str = "ro",
        limits: NetLimits | None = None,
    ) -> None:
        self.root = tmp_path
        self.agent_state = tmp_path / "agent-state"
        self.client_state = tmp_path / "client-state"
        self.src = tmp_path / "src"
        self.dst = tmp_path / "dst"
        self.src.mkdir()
        self.dst.mkdir()
        monkeypatch.setenv("QFS_AGENT_STATE_DIR", str(self.agent_state))
        monkeypatch.setenv("QFS_CLIENT_STATE_DIR", str(self.client_state))
        store = AgentConfigStore(self.agent_state)
        store.add_root("backup", str(self.dst), RootMode(mode))
        self.config = store.load()
        self.server = AgentServer(
            self.config,
            state_dir=self.agent_state,
            host="127.0.0.1",
            port=0,
            limits=limits,
        )
        _host, self.port = self.server.bind()
        self.server.start_background()
        self.paired = False
        self.peer = None
        self.uri = f"qfs://127.0.0.1:{self.port}/backup"

    def pair(self, name: str = "test-agent"):
        if not self.paired:
            invite = self.server.invitations.create_invitation()
            self.peer = pair_with_agent(
                "127.0.0.1",
                self.port,
                invite.code,
                client_state_dir_path=self.client_state,
                name=name,
            )
            self.paired = True
        return self.peer

    def __enter__(self) -> "AgentEnv":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.server.stop()


def _cli(args: list[str], capsys) -> tuple[int, str, str]:
    code = cli.main([*args, "--lang", "zh_CN", "--color", "never"])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _write_tree(root: Path) -> None:
    (root / "a.txt").write_bytes(b"new a")
    (root / "b.txt").write_bytes(b"only src")
    (root / "same.txt").write_bytes(b"same")


def test_remote_hash_plan_and_use_existing_tables(tmp_path, monkeypatch, capsys) -> None:
    with AgentEnv(tmp_path, monkeypatch, "ro") as env:
        env.pair()
        _write_tree(env.src)
        (env.dst / "a.txt").write_bytes(b"old a")
        (env.dst / "same.txt").write_bytes(b"same")
        (env.dst / "extra.txt").write_bytes(b"extra")
        target_before = {
            p.relative_to(env.dst): p.read_bytes()
            for p in env.dst.rglob("*")
            if p.is_file() and ".qfs" not in p.parts
        }

        code, out, err = _cli(
            ["hash", str(env.src), "--role", "src"], capsys
        )
        assert code == 0, err
        assert (env.src / ".qfs" / "hashes-src.sqlite3").is_file()

        code, out, err = _cli(
            ["hash", env.uri, "--role", "dst"], capsys
        )
        assert code == 0, err
        assert "正在远端计算 dst 哈希表" in out
        assert "完成：3 个条目" in out
        dst_table = env.dst / ".qfs" / "hashes-dst.sqlite3"
        assert dst_table.is_file()

        # A second hash reuses the remote cache.
        code, out, err = _cli(
            ["hash", env.uri, "--role", "dst"], capsys
        )
        assert code == 0, err
        assert "复用 3" in out

        code, out, err = _cli(
            ["plan", str(env.src), env.uri, "--delete", "--no-pager"],
            capsys,
        )
        assert code == 0, err
        assert "同步计划" in out
        assert "传输文件：2 个" in out
        assert "删除 1 个文件" in out or "删除多余项：1 个文件" in out
        assert "删除 extra.txt" in out

        before_bytes = dst_table.read_bytes()
        code, out, err = _cli(
            [
                "sync",
                str(env.src),
                env.uri,
                "--dry-run",
                "--use-existing-tables",
                "--delete",
            ],
            capsys,
        )
        assert code == 2, out + err
        assert "权限不足" in err or "full" in err

        code, out, err = _cli(
            [
                "sync",
                str(env.src),
                env.uri,
                "--dry-run",
                "--use-existing-tables",
            ],
            capsys,
        )
        assert code == 0, err
        assert "使用已有哈希表" in out
        assert "干跑结束" in out
        assert dst_table.read_bytes() == before_bytes

        target_after = {
            p.relative_to(env.dst): p.read_bytes()
            for p in env.dst.rglob("*")
            if p.is_file() and ".qfs" not in p.parts
        }
        assert target_after == target_before

        audit_text = (env.agent_state / "audit.jsonl").read_text("utf-8")
        records = [json.loads(line) for line in audit_text.splitlines()]
        operations = {record["operation"] for record in records}
        assert {"pair", "hash", "table_get", "roots_list"} <= operations
        assert str(env.dst) not in audit_text
        assert "BEGIN PRIVATE KEY" not in audit_text


def test_remote_use_existing_errors_and_rules_mismatch(
    tmp_path, monkeypatch, capsys
) -> None:
    with AgentEnv(tmp_path, monkeypatch, "ro") as env:
        env.pair()
        _write_tree(env.src)
        _cli(["hash", str(env.src), "--role", "src"], capsys)

        code, out, err = _cli(
            ["sync", str(env.src), env.uri, "--dry-run", "--use-existing-tables"],
            capsys,
        )
        assert code == 2
        assert "远端缺少 dst 角色哈希表" in err
        assert not (env.dst / ".qfs").exists()

        code, out, err = _cli(
            ["plan", str(env.src), env.uri, "--no-pager"], capsys
        )
        assert code == 2
        assert "远端缺少 dst 角色哈希表" in err

        code, out, err = _cli(
            ["hash", env.uri, "--role", "dst", "--exclude", "*.log"], capsys
        )
        assert code == 0, err
        code, out, err = _cli(
            ["plan", str(env.src), env.uri, "--no-pager"], capsys
        )
        assert code == 2
        assert "排除规则不一致" in err

        code, out, err = _cli(
            [
                "sync",
                str(env.src),
                env.uri,
                "--dry-run",
                "--use-existing-tables",
                "--rehash",
            ],
            capsys,
        )
        assert code == 2
        assert "--use-existing-tables 与 --rehash 不能同时使用" in err

        code, out, err = _cli(
            ["sync", str(env.src), env.uri, "--dry-run", "--rehash"],
            capsys,
        )
        assert code == 0, err


def test_remote_dry_run_refresh_delete_preview_and_option_errors(
    tmp_path, monkeypatch, capsys
) -> None:
    with AgentEnv(tmp_path, monkeypatch, "full") as env:
        env.pair()
        _write_tree(env.src)
        (env.dst / "a.txt").write_bytes(b"old a")
        (env.dst / "same.txt").write_bytes(b"same")
        (env.dst / "extra.txt").write_bytes(b"extra")

        code, out, err = _cli(
            ["sync", str(env.src), env.uri, "--dry-run", "--delete"],
            capsys,
        )
        assert code == 0, err
        assert "[1/4]" in out and "[2/4] 在远端计算目标端哈希表" in out
        assert "[3/4]" in out
        assert "删除 extra.txt" in out
        assert "预期删除确认信息：" in out
        assert "干跑结束" in out
        assert (env.dst / "extra.txt").read_bytes() == b"extra"
        assert (env.dst / "a.txt").read_bytes() == b"old a"

        code, out, err = _cli(
            ["sync", str(env.src), env.uri], capsys
        )
        assert code == 0, err
        assert (env.dst / "a.txt").read_bytes() == b"new a"
        assert (env.dst / "b.txt").read_bytes() == b"only src"
        assert (env.dst / "extra.txt").read_bytes() == b"extra"

        code, out, err = _cli(
            [
                "sync",
                str(env.src),
                env.uri,
                "--dry-run",
                "--force",
            ],
            capsys,
        )
        assert code == 2
        assert "--force 只能与 --delete 一起使用" in err

        code, out, err = _cli(
            [
                "sync",
                str(env.src),
                env.uri,
                "--dry-run",
                "--no-quarantine",
            ],
            capsys,
        )
        assert code == 2
        assert "--no-quarantine 需要与 --delete --force 一起使用" in err

        code, out, err = _cli(
            [
                "sync",
                str(env.src),
                env.uri,
                "--dry-run",
                "--no-quarantine",
                "--delete",
                "--force",
            ],
            capsys,
        )
        assert code == 0, err
        assert "干跑结束" in out


def test_remote_permission_errors_and_subpath(tmp_path, monkeypatch, capsys) -> None:
    with AgentEnv(tmp_path, monkeypatch, "ro") as env:
        env.pair()
        _write_tree(env.src)
        code, out, err = _cli(
            ["sync", str(env.src), env.uri, "--dry-run", "--delete"], capsys
        )
        assert code == 2
        assert "权限不足" in err and "full" in err
        assert not (env.dst / ".qfs").exists()

        code, out, err = _cli(
            ["hash", f"qfs://127.0.0.1:{env.port}/missing", "--role", "dst"],
            capsys,
        )
        assert code == 2
        assert "远端不存在根别名" in err

        code, out, err = _cli(
            ["hash", env.uri, "--role", "dst", "--rehash"], capsys
        )
        assert code == 0, err
        code, out, err = _cli(
            ["hash", f"{env.uri}/photos", "--role", "dst"], capsys
        )
        assert code == 2
        assert "远端目标路径不存在" in err

        photos = env.dst / "photos"
        photos.mkdir()
        (photos / "p.txt").write_bytes(b"photo")
        code, out, err = _cli(
            ["hash", f"{env.uri}/photos", "--role", "dst"], capsys
        )
        assert code == 0, err
        assert (photos / ".qfs" / "hashes-dst.sqlite3").is_file()

        code, out, err = _cli(
            ["plan", env.uri, str(env.dst), "--no-pager"], capsys
        )
        assert code == 2
        assert "目前仅目标端支持远端 URI" in err

        code, out, err = _cli(
            [
                "sync",
                str(env.src),
                str(env.dst),
                "--dry-run",
                "--use-existing-tables",
            ],
            capsys,
        )
        assert code == 2
        assert "--use-existing-tables 目前仅支持远端目标" in err


def test_remote_unpaired_and_wrong_code_and_tls_rejection(
    tmp_path, monkeypatch, capsys
) -> None:
    with AgentEnv(tmp_path, monkeypatch, "ro") as env:
        other_client = tmp_path / "unpaired-client"
        monkeypatch.setenv("QFS_CLIENT_STATE_DIR", str(other_client))
        code, out, err = _cli(
            ["hash", env.uri, "--role", "dst"], capsys
        )
        assert code == 2
        assert "尚未与该远端设备配对" in err

        # Wrong pairing code fails without creating trust.
        monkeypatch.setenv(
            "QFS_CLIENT_STATE_DIR", str(env.client_state)
        )
        monkeypatch.setattr(
            "qfs.agent_cli.getpass.getpass", lambda _prompt: "AAAAA-AAAAA"
        )
        invite = env.server.invitations.create_invitation()
        wrong = "AAAAA-AAAAA" if invite.code != "AAAAA-AAAAA" else "BBBBB-BBBBBB"
        monkeypatch.setattr(
            "qfs.agent_cli.getpass.getpass", lambda _prompt: wrong
        )
        code = cli.main(
            [
                "pair",
                f"qfs://127.0.0.1:{env.port}",
                "--name",
                "bad",
                "--lang",
                "zh_CN",
                "--color",
                "never",
            ]
        )
        capsys.readouterr()
        assert code == 2
        assert env.server.trusted.list() == []
        assert PeerStore(env.client_state).list() == []

        # A client presenting an untrusted certificate is rejected by the
        # server's TLS session (an operation must never succeed).
        attacker = load_or_create_identity(tmp_path / "attacker-state")
        context = create_session_client_ssl_context(
            attacker, [env.server.identity.cert_pem]
        )
        tls = open_client_tls(
            context,
            "127.0.0.1",
            env.port,
            expect_alpn=ALPN_SESSION,
            timeout=3.0,
        )
        from qfs.net.protocol import FrameType, pack_envelope
        from qfs.net.transport import MessageTransport

        transport = MessageTransport(tls)
        try:
            # TLS rejection may surface as a reset during the first send or
            # during the receive depending on scheduling; either way the
            # unpaired request must never complete successfully.
            with pytest.raises(RemoteError):
                transport.send_message(
                    FrameType.REQUEST,
                    1,
                    pack_envelope({"op": "roots_list", "params": {}}),
                )
                transport.recv_message()
        finally:
            transport.close()


def test_cli_pair_peer_agent_management_and_listing(
    tmp_path, monkeypatch, capsys
) -> None:
    with AgentEnv(tmp_path, monkeypatch, "ro") as env:
        invite = env.server.invitations.create_invitation()
        monkeypatch.setattr(
            "qfs.agent_cli.getpass.getpass", lambda _prompt: invite.code
        )
        code, out, err = _cli(
            ["pair", f"qfs://127.0.0.1:{env.port}", "--name", "cli-agent"],
            capsys,
        )
        assert code == 0, err
        assert "已配对设备：cli-agent" in out
        peer = PeerStore(env.client_state).list()[0]
        assert peer.name == "cli-agent"
        assert env.server.trusted.list()[0].device_id == load_or_create_identity(
            env.client_state
        ).device_id

        code, out, err = _cli(["peer", "list"], capsys)
        assert code == 0 and "cli-agent" in out and peer.id in out

        _write_tree(env.dst)
        code, out, err = _cli(
            ["hash", env.uri, "--role", "dst"], capsys
        )
        assert code == 0, err
        # The session helper requires a RemoteTarget; request directory listing.
        from qfs.net.uri import parse_remote_target

        with RemoteSession(
            parse_remote_target(env.uri),
            client_state_dir_path=env.client_state,
        ) as session:
            entries = remote_list_dir(session, parse_remote_target(env.uri))
            snapshot = remote_table_snapshot(
                session, parse_remote_target(env.uri), Role.DST
            )
        names = {item["name"]: item["kind"] for item in entries}
        assert ".qfs" not in names
        assert names == {
            "a.txt": "file",
            "b.txt": "file",
            "same.txt": "file",
        }
        assert snapshot.role is Role.DST
        assert "a.txt" in snapshot.entries

        code, out, err = _cli(["agent", "peer", "list"], capsys)
        assert code == 0
        client_id = load_or_create_identity(env.client_state).device_id
        assert client_id in out
        code, out, err = _cli(
            ["agent", "peer", "revoke", client_id[:10]], capsys
        )
        assert code == 0 and "已撤销客户端信任" in out
        code, out, err = _cli(["agent", "peer", "list"], capsys)
        assert code == 0 and "暂无受信任的客户端" in out

        code, out, err = _cli(["peer", "remove", "cli-agent"], capsys)
        assert code == 0 and "已移除设备：cli-agent" in out
        code, out, err = _cli(["peer", "list"], capsys)
        assert code == 0 and "尚未配对任何设备" in out


def test_agent_config_and_root_commands(tmp_path, monkeypatch, capsys) -> None:
    state = tmp_path / "agent-cfg"
    monkeypatch.setenv("QFS_AGENT_STATE_DIR", str(state))
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "child").mkdir()

    code, out, err = _cli(["agent", "config", "show"], capsys)
    assert code == 0
    assert "监听地址：127.0.0.1:7443" in out
    assert "允许的根目录：无" in out

    code, out, err = _cli(
        ["agent", "root", "add", "one", str(first), "--mode", "ro"], capsys
    )
    assert code == 0, err
    assert "已添加根目录：one（ro）" in out
    code, out, err = _cli(["agent", "root", "list"], capsys)
    assert "one  [ro]" in out and str(first) in out

    code, out, err = _cli(
        ["agent", "root", "add", "one", str(second), "--mode", "ro"], capsys
    )
    assert code == 2 and "根别名已存在" in err
    code, out, err = _cli(
        [
            "agent",
            "root",
            "add",
            "child",
            str(first / "child"),
            "--mode",
            "ro",
        ],
        capsys,
    )
    assert code == 2 and "根目录重叠" in err
    code, out, err = _cli(
        ["agent", "root", "add", "missing", str(tmp_path / "nope"), "--mode", "ro"],
        capsys,
    )
    assert code == 2

    code, out, err = _cli(
        ["agent", "root", "set-mode", "one", "full"], capsys
    )
    assert code == 0 and "已更新根权限：one → full" in out
    code, out, err = _cli(["agent", "config", "show"], capsys)
    assert "one  [full]" in out
    code, out, err = _cli(
        ["agent", "root", "set-mode", "absent", "ro"], capsys
    )
    assert code == 2 and "根别名不存在" in err

    code, out, err = _cli(
        ["agent", "config", "set-listen", "127.0.0.1:7555"], capsys
    )
    assert code == 0 and "监听地址：127.0.0.1:7555" in out
    code, out, err = _cli(
        ["agent", "config", "set-listen", "bad-address"], capsys
    )
    assert code == 2

    code, out, err = _cli(["agent", "root", "remove", "one"], capsys)
    assert code == 0 and "已移除根目录：one" in out
    code, out, err = _cli(["agent", "root", "list"], capsys)
    assert "允许的根目录：无" in out

    store = AgentConfigStore(state)
    override = parse_root_override(f"tmp={first}:rw")
    assert override.alias == "tmp" and override.mode is RootMode.RW
    effective = effective_config(
        store.load(), listen="127.0.0.1:7443", root_overrides=[f"tmp={first}:rw"]
    )
    assert [root.alias for root in effective.roots] == ["tmp"]
    with pytest.raises(Exception):
        parse_root_override("broken")
    with pytest.raises(Exception):
        parse_root_override(f"bad={first}")


def test_remote_hash_lock_busy(tmp_path, monkeypatch, capsys) -> None:
    from qfs.fs import locked_roots

    with AgentEnv(tmp_path, monkeypatch, "ro") as env:
        env.pair()
        with locked_roots([env.dst]):
            code, out, err = _cli(
                ["hash", env.uri, "--role", "dst"], capsys
            )
        assert code == 2
        assert "正被其他操作占用" in err


@pytest.mark.parametrize("lang", ["en_US", "zh_CN", "zh_TW", "zh_HK"])
def test_new_remote_help_is_available_in_all_languages(
    lang, capsys
) -> None:
    for args in (
        ["agent", "--help"],
        ["agent", "root", "add", "--help"],
        ["pair", "--help"],
        ["peer", "--help"],
    ):
        with pytest.raises(SystemExit) as excinfo:
            cli.main([*args, "--lang", lang, "--color", "never"])
        assert excinfo.value.code == 0
        out = capsys.readouterr().out
        assert "qfs" in out
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["sync", "--help", "--lang", lang, "--color", "never"])
    assert excinfo.value.code == 0
    assert "--use-existing-tables" in capsys.readouterr().out


def test_agent_key_loop_exits_on_ctrl_c_and_eof(monkeypatch) -> None:
    from qfs import agent_cli
    from qfs.net.pairing import PairingManager

    class FakeConsole:
        def __init__(self) -> None:
            self.messages: list[str] = []

        def message(self, text: str) -> None:
            self.messages.append(text)

    class FakeServer:
        def __init__(self) -> None:
            self.invitations = PairingManager()

    # Windows msvcrt.getwch() reports Ctrl+C as \x03; the loop must exit
    # instead of swallowing it and waiting forever. POSIX EOF ("") also exits.
    for sequence in (["p", "\x03"], ["\x03"], [""]):
        console = FakeConsole()
        server = FakeServer()
        keys = iter(sequence)
        monkeypatch.setattr(
            agent_cli, "_read_tty_key", lambda _timeout=0.2: next(keys)
        )
        agent_cli._agent_key_loop(server, console)
        assert any("按 P 生成一次性配对码" in line for line in console.messages)
        if "p" in sequence:
            assert any("一次性配对码：" in line for line in console.messages)


def test_remote_legacy_table_requires_rebuild_and_hash_rebuilds(
    tmp_path, monkeypatch, capsys
) -> None:
    import blake3

    from qfs.net.uri import parse_remote_target
    from tests.helpers import entry, write_v1_table

    with AgentEnv(tmp_path, monkeypatch, "ro") as env:
        env.pair()
        (env.dst / "a.txt").write_bytes(b"alpha")
        write_v1_table(env.dst, Role.DST, [entry("a.txt", data=b"alpha")])
        target = parse_remote_target(env.uri)

        with RemoteSession(target) as session:
            with pytest.raises(RemoteError) as excinfo:
                remote_table_snapshot(session, target, Role.DST)
        assert excinfo.value.code == "table_rebuild_required"
        assert "qfs hash" in str(excinfo.value)

        _write_tree(env.src)
        code, out, err = _cli(["hash", str(env.src), "--role", "src"], capsys)
        assert code == 0, err

        code, out, err = _cli(
            ["plan", str(env.src), env.uri, "--no-pager"], capsys
        )
        assert code == 2
        assert "版本过旧" in err

        code, out, err = _cli(
            ["hash", env.uri, "--role", "dst"], capsys
        )
        assert code == 0, err
        assert "旧版哈希表" in out
        with RemoteSession(target) as session:
            snapshot = remote_table_snapshot(session, target, Role.DST)
        assert (
            snapshot.entries["a.txt"].digest
            == blake3.blake3(b"alpha").digest()
        )

        code, out, err = _cli(
            ["hash", env.uri, "--role", "dst"], capsys
        )
        assert code == 0, err
        assert "复用 1" in out


def test_remote_plan_passes_snapshot_strict_flags(
    tmp_path, monkeypatch, capsys
) -> None:
    import re
    import time

    from qfs.snapshot_store import export_snapshot

    with AgentEnv(tmp_path, monkeypatch, "ro") as env:
        env.pair()
        _write_tree(env.dst)
        code, out, err = _cli(["hash", env.uri, "--role", "dst"], capsys)
        assert code == 0, err

        snap_root = tmp_path / "snap-src"
        snap_root.mkdir()
        _write_tree(snap_root)
        code, out, err = _cli(
            ["hash", str(snap_root), "--role", "src"], capsys
        )
        assert code == 0, err
        snapshot = tmp_path / "src.qfsnap"
        export_snapshot(snap_root, Role.SRC, snapshot)
        code, out, err = _cli(
            ["snapshot", "import", str(snapshot)], capsys
        )
        assert code == 0, out + err
        ref = re.search(r"snap-[0-9a-f]{16}", out).group(0)

        code, out, err = _cli(
            [
                "plan",
                f"snapshot:{ref}",
                env.uri,
                "--no-pager",
                "--require-trusted-snapshot",
                "--reject-expired-snapshot",
            ],
            capsys,
        )
        assert code == 0, out + err
        assert "同步计划" in out

        expired = tmp_path / "expired.qfsnap"
        export_snapshot(
            snap_root,
            Role.SRC,
            expired,
            valid_for_hours=1,
            now_ns=time.time_ns() - 3 * 3600 * 1_000_000_000,
        )
        code, out, err = _cli(
            ["snapshot", "import", str(expired)], capsys
        )
        assert code == 0, out + err
        old_ref = re.search(r"snap-[0-9a-f]{16}", out).group(0)
        assert old_ref != ref

        code, out, err = _cli(
            [
                "plan",
                f"snapshot:{old_ref}",
                env.uri,
                "--no-pager",
                "--reject-expired-snapshot",
            ],
            capsys,
        )
        assert code == 2
        assert "已过期" in err
