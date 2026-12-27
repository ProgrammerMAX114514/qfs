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
import threading
import time
from pathlib import Path

import pytest

from qfs import cli, hashing
from qfs.agent_config import AgentConfigStore
from qfs.errors import CancelledError, LockError, RemoteError
from qfs.exclude import ExcludeRules
from qfs.execution_store import unfinished_records
from qfs.fs import locked_roots
from qfs.models import Role
from qfs.net.client import (
    RemoteSession,
    remote_hash,
    remote_table_snapshot,
)
from qfs.net.execution import AgentExecution
from qfs.net.execution_client import RemoteExecution
from qfs.net.limits import NetLimits
from qfs.net.pairing import pair_with_agent
from qfs.net.permissions import RootMode
from qfs.net.server import AgentServer
from qfs.net.uri import parse_remote_target
from qfs.planner import build_plan, plan_fingerprint
from qfs.portable import from_hash_snapshot
from qfs.remote_sync import execute_remote_prepared, prepare_remote_sync
from qfs.sink import LocalFileSink
from qfs.sync import SyncOptions


class RemoteEnv:
    def __init__(
        self,
        tmp_path: Path,
        monkeypatch,
        mode: str = "full",
        *,
        checkpoint_bytes: int = 8,
        checkpoint_seconds: float = 0.05,
        limits: NetLimits | None = None,
    ) -> None:
        self.root = tmp_path
        self.root.mkdir(parents=True, exist_ok=True)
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
        self.server = AgentServer(
            store.load(),
            state_dir=self.agent_state,
            host="127.0.0.1",
            port=0,
            checkpoint_bytes=checkpoint_bytes,
            checkpoint_seconds=checkpoint_seconds,
            limits=limits,
        )
        _host, self.port = self.server.bind()
        self.server.start_background()
        self.uri = f"qfs://127.0.0.1:{self.port}/backup"
        self.target = parse_remote_target(self.uri)
        self.paired = False

    def pair(self) -> None:
        if self.paired:
            return
        invite = self.server.invitations.create_invitation()
        pair_with_agent(
            "127.0.0.1",
            self.port,
            invite.code,
            client_state_dir_path=self.client_state,
            name="sync-test",
        )
        self.paired = True

    def __enter__(self) -> "RemoteEnv":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.server.stop()


def _cli(args: list[str], capsys) -> tuple[int, str, str]:
    code = cli.main([*args, "--lang", "zh_CN", "--color", "never"])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _files(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file() and ".qfs" not in p.parts
    }


def _snapshots(env: RemoteEnv, rules: ExcludeRules | None = None):
    rules = rules or ExcludeRules(())
    src_snap = hashing.hash_root(env.src, Role.SRC, rules).snapshot
    with RemoteSession(
        env.target, client_state_dir_path=env.client_state
    ) as session:
        remote_hash(session, env.target, Role.DST, rules)
        dst_snap = remote_table_snapshot(session, env.target, Role.DST)
    return src_snap, dst_snap, rules


def test_remote_sync_full_flow_many_files_and_audit(tmp_path, monkeypatch, capsys) -> None:
    with RemoteEnv(tmp_path, monkeypatch, "full", checkpoint_bytes=4) as env:
        env.pair()
        for index in range(12):
            payload = (f"payload-{index}-" * (index * 7 + 3)).encode("utf-8")
            path = env.src / f"dir{index % 3}" / f"file_{index:02d}.bin"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
        (env.src / "empty.bin").write_bytes(b"")
        (env.src / "nested" / "deep").mkdir(parents=True)
        (env.src / "nested" / "deep" / "deep.txt").write_bytes(b"deep")
        (env.dst / "dir0").mkdir()
        (env.dst / "dir0" / "file_00.bin").write_bytes(b"old")
        (env.dst / "dir0" / "extra.txt").write_bytes(b"extra")
        (env.dst / "empty_dir").mkdir()

        code, out, err = _cli(
            ["sync", str(env.src), env.uri, "--delete", "--yes"], capsys
        )
        assert code == 0, out + err
        assert _files(env.dst) == _files(env.src)
        assert "同步完成" in out
        assert not (env.dst / "dir0" / "extra.txt").exists()
        assert not (env.dst / "empty_dir").exists()
        assert unfinished_records(env.dst) == 0
        executions = env.dst / ".qfs" / "executions"
        assert not executions.exists() or not any(executions.iterdir())
        audit_text = (env.agent_state / "audit.jsonl").read_text("utf-8")
        records = [json.loads(line) for line in audit_text.splitlines()]
        operations = {record["operation"] for record in records}
        assert {"exec_begin", "exec_finish"} <= operations
        assert str(env.dst) not in audit_text
        assert "BEGIN PRIVATE KEY" not in audit_text

        # No-change sync with existing tables still succeeds and cleans up.
        code, out, err = _cli(
            ["sync", str(env.src), env.uri, "--use-existing-tables"], capsys
        )
        assert code == 0, out + err
        assert "传输 0 个文件" in out
        assert unfinished_records(env.dst) == 0


def test_remote_sync_rw_and_ro_permission_boundaries(tmp_path, monkeypatch, capsys) -> None:
    with RemoteEnv(tmp_path / "rw", monkeypatch, "rw") as env:
        env.pair()
        (env.src / "a.txt").write_bytes(b"new a")
        (env.dst / "a.txt").write_bytes(b"old a")
        (env.dst / "extra.txt").write_bytes(b"extra")
        code, out, err = _cli(
            ["sync", str(env.src), env.uri], capsys
        )
        assert code == 0, out + err
        assert (env.dst / "a.txt").read_bytes() == b"new a"
        code, out, err = _cli(
            ["sync", str(env.src), env.uri, "--delete", "--yes"], capsys
        )
        assert code == 2
        assert "权限不足" in err and "full" in err
        assert (env.dst / "extra.txt").read_bytes() == b"extra"
        assert unfinished_records(env.dst) == 0

    ro_root = tmp_path / "ro"
    ro_root.mkdir()
    with RemoteEnv(ro_root, monkeypatch, "ro") as env:
        env.pair()
        (env.src / "a.txt").write_bytes(b"new")
        (env.dst / "a.txt").write_bytes(b"old")
        code, out, err = _cli(["sync", str(env.src), env.uri], capsys)
        assert code == 2
        assert "权限不足" in err and "rw" in err
        assert (env.dst / "a.txt").read_bytes() == b"old"
        assert not (env.dst / ".qfs").exists()


def test_remote_sync_delete_confirmation_required_without_yes(tmp_path, monkeypatch, capsys) -> None:
    with RemoteEnv(tmp_path, monkeypatch, "full") as env:
        env.pair()
        (env.src / "a.txt").write_bytes(b"new")
        (env.dst / "extra.txt").write_bytes(b"extra")
        code, out, err = _cli(
            ["sync", str(env.src), env.uri, "--delete"], capsys
        )
        assert code == 2
        assert "需要删除确认" in err
        assert (env.dst / "extra.txt").read_bytes() == b"extra"


def test_remote_sync_quarantine_and_no_quarantine_conflicts(tmp_path, monkeypatch, capsys) -> None:
    with RemoteEnv(tmp_path, monkeypatch, "full") as env:
        env.pair()
        (env.src / "node").write_bytes(b"new node file")
        (env.dst / "node").mkdir()
        (env.dst / "node" / "old.txt").write_bytes(b"old child")
        code, out, err = _cli(
            [
                "sync",
                str(env.src),
                env.uri,
                "--delete",
                "--force",
                "--yes",
            ],
            capsys,
        )
        assert code == 0, out + err
        assert (env.dst / "node").is_file()
        assert (env.dst / "node").read_bytes() == b"new node file"
        quarantine = env.dst / ".qfs" / "quarantine"
        assert not quarantine.exists() or not any(quarantine.iterdir())
        assert unfinished_records(env.dst) == 0

        (env.src / "cnode").write_bytes(b"direct delete")
        (env.dst / "cnode").mkdir()
        (env.dst / "cnode" / "old.txt").write_bytes(b"old child")
        code, out, err = _cli(
            [
                "sync",
                str(env.src),
                env.uri,
                "--delete",
                "--force",
                "--no-quarantine",
                "--yes",
            ],
            capsys,
        )
        assert code == 0, out + err
        assert (env.dst / "cnode").is_file()
        assert (env.dst / "cnode").read_bytes() == b"direct delete"


def test_remote_sync_rejects_unsafe_obstacle_before_writes(tmp_path, monkeypatch, capsys) -> None:
    with RemoteEnv(tmp_path, monkeypatch, "full") as env:
        env.pair()
        (env.src / "node").write_bytes(b"new node file")
        (env.dst / "node").mkdir()
        (env.dst / "node" / "keep.keep").write_bytes(b"excluded child")
        code, out, err = _cli(
            [
                "sync",
                str(env.src),
                env.uri,
                "--exclude",
                "*.keep",
                "--delete",
                "--force",
                "--yes",
            ],
            capsys,
        )
        assert code == 2
        assert "拒绝执行计划" in err
        assert (env.dst / "node").is_dir()
        assert (env.dst / "node" / "keep.keep").read_bytes() == b"excluded child"
        assert unfinished_records(env.dst) == 0
        quarantine = env.dst / ".qfs" / "quarantine"
        assert not quarantine.exists() or not any(quarantine.iterdir())


def test_remote_sync_failure_keeps_record_quarantine_and_blocks_reuse(
    tmp_path, monkeypatch, capsys
) -> None:
    with RemoteEnv(tmp_path, monkeypatch, "full") as env:
        env.pair()
        (env.src / "a.txt").write_bytes(b"new a")
        (env.src / "b.txt").write_bytes(b"new b")
        (env.src / "node").write_bytes(b"new node")
        (env.dst / "a.txt").write_bytes(b"old a")
        (env.dst / "extra.txt").write_bytes(b"extra")
        (env.dst / "node").mkdir()
        (env.dst / "node" / "old.txt").write_bytes(b"old")

        original = RemoteExecution.upload

        def failing_upload(self, item, **kwargs):
            if item.entry.rel_path == "b.txt":
                (self.src_root / "b.txt").write_bytes(b"changed size now!!")
            return original(self, item, **kwargs)

        monkeypatch.setattr(RemoteExecution, "upload", failing_upload)
        code, out, err = _cli(
            [
                "sync",
                str(env.src),
                env.uri,
                "--delete",
                "--force",
                "--yes",
            ],
            capsys,
        )
        assert code == 1
        assert "b.txt" in out
        assert "跳过镜像删除" in out
        assert (env.dst / "a.txt").read_bytes() == b"new a"
        assert (env.dst / "extra.txt").read_bytes() == b"extra"
        assert (env.dst / "node").is_file()
        assert unfinished_records(env.dst) == 1
        quarantine = env.dst / ".qfs" / "quarantine"
        runs = [p for p in quarantine.iterdir()] if quarantine.exists() else []
        assert runs and any(run.iterdir() for run in runs)

        monkeypatch.setattr(RemoteExecution, "upload", original)
        code, out, err = _cli(
            [
                "sync",
                str(env.src),
                env.uri,
                "--use-existing-tables",
                "--delete",
                "--force",
                "--yes",
            ],
            capsys,
        )
        assert code == 2
        assert "历史执行记录" in err
        assert unfinished_records(env.dst) == 1
        assert (env.dst / "extra.txt").read_bytes() == b"extra"

        code, out, err = _cli(
            [
                "sync",
                str(env.src),
                env.uri,
                "--delete",
                "--force",
                "--yes",
            ],
            capsys,
        )
        assert code == 0, out + err
        assert _files(env.dst) == _files(env.src)
        assert unfinished_records(env.dst) == 0


def test_remote_sync_checkpoint_resume_from_confirmed_offset(
    tmp_path, monkeypatch, capsys
) -> None:
    with RemoteEnv(tmp_path, monkeypatch, "full", checkpoint_bytes=4) as env:
        env.pair()
        (env.src / "data.bin").write_bytes(b"0123456789abcdef")
        src_snap, dst_snap, rules = _snapshots(env)
        plan = build_plan(src_snap, dst_snap, delete=False)
        item = plan.transfers[0]
        sink = LocalFileSink(
            env.dst, item, resume=True, checkpoint_bytes=4, checkpoint_seconds=0.05
        )
        assert sink.prepare() == 0
        sink.write_chunk(b"01234567")
        sink.checkpoint(force=True)
        sink.abort()

        offsets: list[tuple[str, int]] = []
        original = AgentExecution.begin_stream

        def capture(self, stream_id, params):
            response = original(self, stream_id, params)
            offsets.append((params["rel_path"], response["offset"]))
            return response

        monkeypatch.setattr(AgentExecution, "begin_stream", capture)
        code, out, err = _cli(
            ["sync", str(env.src), env.uri, "--use-existing-tables"], capsys
        )
        assert code == 0, out + err
        assert offsets == [("data.bin", 8)]
        assert (env.dst / "data.bin").read_bytes() == b"0123456789abcdef"
        partial = env.dst / ".qfs" / "partial"
        assert not partial.exists() or not any(partial.iterdir())


def test_remote_sync_disconnect_preserves_record_and_rerun_finishes(
    tmp_path, monkeypatch, capsys
) -> None:
    with RemoteEnv(tmp_path, monkeypatch, "full", checkpoint_bytes=4) as env:
        env.pair()
        (env.src / "a.txt").write_bytes(b"aaaaAAAA")
        (env.src / "b.txt").write_bytes(b"bbbbBBBB")
        src_snap, dst_snap, rules = _snapshots(env)
        plan = build_plan(src_snap, dst_snap, delete=False)
        session = RemoteSession(
            env.target, client_state_dir_path=env.client_state
        )
        execution = RemoteExecution.begin(
            session,
            target=env.target,
            src_root=env.src,
            rules=rules,
            options=SyncOptions(),
            src_snapshot=src_snap,
            baseline_digest=from_hash_snapshot(dst_snap).content_digest.hex(),
            plan_digest=plan_fingerprint(plan, []),
            use_existing_tables=False,
        )
        result = execution.upload(plan.transfers[0], control=None, token=None)
        assert result.rel_path == "a.txt"
        # Abrupt disconnect: no exec_finish and no exec_abort.
        session._tls.close()
        session.close()
        for _ in range(120):
            if unfinished_records(env.dst) == 1 and (env.dst / "a.txt").exists():
                break
            time.sleep(0.02)
        assert unfinished_records(env.dst) == 1
        assert (env.dst / "a.txt").read_bytes() == b"aaaaAAAA"
        records = list((env.dst / ".qfs" / "executions").glob("*.sqlite3"))
        assert len(records) == 1

        code, out, err = _cli(["sync", str(env.src), env.uri], capsys)
        assert code == 0, out + err
        assert _files(env.dst) == _files(env.src)
        assert unfinished_records(env.dst) == 0


def test_remote_sync_stale_plan_mismatch_and_root_lock_busy(
    tmp_path, monkeypatch
) -> None:
    with RemoteEnv(tmp_path, monkeypatch, "full") as env:
        env.pair()
        (env.src / "a.txt").write_bytes(b"new a")
        src_snap, dst_snap, rules = _snapshots(env)
        plan = build_plan(src_snap, dst_snap, delete=False)
        baseline = from_hash_snapshot(dst_snap).content_digest.hex()
        fingerprint = plan_fingerprint(plan, [])
        with RemoteSession(
            env.target, client_state_dir_path=env.client_state
        ) as session:
            with pytest.raises(RemoteError) as excinfo:
                RemoteExecution.begin(
                    session,
                    target=env.target,
                    src_root=env.src,
                    rules=rules,
                    options=SyncOptions(),
                    src_snapshot=src_snap,
                    baseline_digest="0" * 64,
                    plan_digest=fingerprint,
                    use_existing_tables=False,
                )
            assert excinfo.value.code == "stale_plan"
        with RemoteSession(
            env.target, client_state_dir_path=env.client_state
        ) as session:
            with pytest.raises(RemoteError) as excinfo:
                RemoteExecution.begin(
                    session,
                    target=env.target,
                    src_root=env.src,
                    rules=rules,
                    options=SyncOptions(),
                    src_snapshot=src_snap,
                    baseline_digest=baseline,
                    plan_digest="f" * 64,
                    use_existing_tables=False,
                )
            assert excinfo.value.code == "plan_mismatch"

        with RemoteSession(
            env.target, client_state_dir_path=env.client_state
        ) as first:
            execution = RemoteExecution.begin(
                first,
                target=env.target,
                src_root=env.src,
                rules=rules,
                options=SyncOptions(),
                src_snapshot=src_snap,
                baseline_digest=baseline,
                plan_digest=fingerprint,
                use_existing_tables=False,
            )
            try:
                with RemoteSession(
                    env.target, client_state_dir_path=env.client_state
                ) as second:
                    with pytest.raises(RemoteError) as excinfo:
                        RemoteExecution.begin(
                            second,
                            target=env.target,
                            src_root=env.src,
                            rules=rules,
                            options=SyncOptions(),
                            src_snapshot=src_snap,
                            baseline_digest=baseline,
                            plan_digest=fingerprint,
                            use_existing_tables=False,
                        )
                    assert excinfo.value.code == "lock_busy"
                    assert "正被其他操作占用" in str(excinfo.value)
            finally:
                execution.abort()
                execution.close()


def test_remote_hash_streams_progress_and_runs_both_sides_in_parallel(
    tmp_path, monkeypatch
) -> None:
    with RemoteEnv(tmp_path, monkeypatch, "full") as env:
        env.pair()
        (env.src / "a.bin").write_bytes(b"a" * 4096)
        (env.src / "b.txt").write_bytes(b"hello")
        (env.dst / "existing.bin").write_bytes(b"d" * 2048)

        remote_updates: list[dict[str, object]] = []
        remote_started = threading.Event()
        overlapped = {"value": False}

        class _Sink:
            def __init__(self, role: Role) -> None:
                self.role = role
                self.events: list[tuple[object, ...]] = []

            def start(self, total_files: int, total_bytes: int) -> None:
                self.events.append(("start", total_files, total_bytes))
                if self.role is Role.SRC:
                    # The remote hash must already be running; a sequential
                    # implementation would block here until the timeout.
                    overlapped["value"] = remote_started.wait(3.0)

            def add_file(self, byte_count: int) -> None:
                self.events.append(("file", byte_count))

            def stop(self) -> None:
                self.events.append(("stop",))

            def apply_remote_progress(self, header: dict[str, object]) -> None:
                remote_updates.append(dict(header))
                if header.get("phase") in ("scanning", "hashing"):
                    remote_started.set()

        src_sink = _Sink(Role.SRC)
        dst_sink = _Sink(Role.DST)

        prepared = prepare_remote_sync(
            str(env.src),
            env.uri,
            ExcludeRules(()),
            SyncOptions(),
            hash_progress_factory=lambda _label, role: (
                src_sink if role is Role.SRC else dst_sink
            ),
        )

        assert overlapped["value"], "source and remote hashing did not overlap"
        phases = [item.get("phase") for item in remote_updates]
        assert "scanning" in phases and "hashing" in phases and "done" in phases

        hashing = [item for item in remote_updates if item.get("phase") == "hashing"]
        assert hashing[0]["files_total"] == 1
        assert hashing[0]["bytes_total"] == 2048
        done = [item for item in remote_updates if item.get("phase") == "done"][-1]
        assert done["files_done"] == 1 and done["bytes_done"] == 2048
        assert done["files_total"] == 1 and done["bytes_total"] == 2048
        sequence = [int(item["bytes_done"]) for item in hashing + [done]]
        assert sequence == sorted(sequence)

        assert src_sink.events[0][0] == "start"
        assert src_sink.events[-1][0] == "stop"
        assert dst_sink.events == []
        assert len(prepared.src_snapshot.entries) == 2
        assert prepared.plan.transfers


def test_remote_sync_cancel_is_bounded_and_preserves_records(
    tmp_path, monkeypatch
) -> None:
    with RemoteEnv(tmp_path, monkeypatch, "full") as env:
        env.pair()
        for index in range(6):
            (env.src / f"f{index}.bin").write_bytes(bytes([index]) * 4096)
        prepared = prepare_remote_sync(
            str(env.src),
            env.uri,
            ExcludeRules(()),
            SyncOptions(),
            emit=lambda _line: None,
        )
        original = RemoteExecution.upload

        def cancelling_upload(self, item, **kwargs):
            control = kwargs.get("control")
            if control is not None:
                control.request_cancel()
            return original(self, item, **kwargs)

        monkeypatch.setattr(RemoteExecution, "upload", cancelling_upload)
        started = time.monotonic()
        with pytest.raises(CancelledError):
            execute_remote_prepared(
                prepared,
                emit=lambda _line: None,
                transfer_observer=lambda _control, _plan: None,
            )
        elapsed = time.monotonic() - started
        assert elapsed < 5.0
        assert _wait_until(lambda: unfinished_records(env.dst) == 1, timeout=2.0)
        assert _wait_until(
            lambda: _root_lock_free(env.dst), timeout=2.0
        )
        monkeypatch.setattr(RemoteExecution, "upload", original)
        result = execute_remote_prepared(
            prepared,
            emit=lambda _line: None,
            transfer_observer=lambda _control, _plan: None,
        )
        assert result.exit_code == 0
        assert _files(env.dst) == _files(env.src)
        assert unfinished_records(env.dst) == 0


def _root_lock_free(root: Path) -> bool:
    try:
        with locked_roots([root]):
            return True
    except LockError:
        return False


def _wait_until(predicate, *, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()
