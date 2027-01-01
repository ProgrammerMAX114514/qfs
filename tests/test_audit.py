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
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from qfs import cli
from qfs.agent_config import AgentConfig, AgentRoot
from qfs.errors import RemoteError
from qfs.exclude import ExcludeRules
from qfs.execution_store import ExecutionRecord, unfinished_records
from qfs.fs import ensure_state_subdir
from qfs.hashing import hash_root
from qfs.models import Role
from qfs.net import audit as audit_module
from qfs.net.audit import AuditError, AuditLog
from qfs.net.execution import AgentExecution
from qfs.net.permissions import RootMode
from qfs.planner import plan_fingerprint
from qfs.portable import encode_snapshot, from_hash_snapshot
from qfs.sync import SyncOptions, finalize_plan
from qfs.tables import load_snapshot


def _write_records(
    state: Path, count: int = 2, *, max_bytes: int | None = None
) -> AuditLog:
    audit = (
        AuditLog(state, max_bytes=max_bytes)
        if max_bytes is not None
        else AuditLog(state)
    )
    for index in range(count):
        audit.write(
            operation="op",
            result="ok",
            device="device-" + str(index),
            alias="backup",
            subpath="",
            bytes_transferred=index,
        )
    return audit


def test_audit_hmac_chain_and_field_caps(tmp_path) -> None:
    state = tmp_path / "state"
    audit = AuditLog(state)
    audit.write(
        operation="x" * 100,
        result="r" * 100,
        device="d" * 300,
        alias="a" * 300,
        subpath="s" * 40_000,
        error_code="e" * 100,
        bytes_transferred="12",  # type: ignore[arg-type]
        plan_digest="p" * 300,
        quarantine_id="q" * 300,
    )
    audit.write(operation="second", result="ok")
    verification = audit.verify()
    assert verification.current_records == 2
    assert verification.rotated_records == 0
    assert verification.last_seq == 2

    lines = audit.path.read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in lines]
    assert records[0]["seq"] == 1
    assert records[0]["prev"] == "0" * 64
    assert len(records[0]["operation"]) == 64
    assert len(records[0]["device"]) == 128
    assert len(records[0]["root"]) == 128
    assert len(records[0]["subpath"]) == 32_768
    assert len(records[0]["error_code"]) == 64
    assert len(records[0]["plan_digest"]) == 128
    assert len(records[0]["quarantine_id"]) == 128
    assert records[0]["bytes"] == 12
    assert records[1]["seq"] == 2
    assert records[1]["prev"] == records[0]["mac"]

    tampered = dict(records[0])
    tampered["operation"] = "changed"
    lines[0] = json.dumps(tampered, ensure_ascii=False, separators=(",", ":"))
    audit.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(AuditError):
        audit.verify()
    with pytest.raises(AuditError):
        audit.write(operation="third", result="ok")
    assert len(audit.path.read_text(encoding="utf-8").splitlines()) == 2


def test_audit_short_write_loop(tmp_path, monkeypatch) -> None:
    state = tmp_path / "state"
    audit = AuditLog(state)
    real_write = os.write
    calls = {"count": 0}

    def short_write(fd, data):
        calls["count"] += 1
        if isinstance(data, (bytes, bytearray, memoryview)):
            payload = bytes(data)
            return real_write(fd, payload[: max(1, len(payload) // 3)])
        return real_write(fd, data)

    monkeypatch.setattr(audit_module.os, "write", short_write)
    audit.write(operation="short", result="ok", device="dev")
    assert calls["count"] >= 2
    assert audit.verify().current_records == 1
    raw = json.loads(audit.path.read_text(encoding="utf-8").splitlines()[0])
    assert raw["operation"] == "short"


def test_audit_rotation_and_tamper_detection(tmp_path) -> None:
    state = tmp_path / "rotated"
    audit = _write_records(state, count=3, max_bytes=250)
    assert audit.rotated_path.exists()
    verification = audit.verify()
    assert verification.rotated_records >= 1
    assert verification.current_records >= 1

    original_current = audit.path.read_bytes()
    original_rotated = audit.rotated_path.read_bytes()
    original_head = audit.head_path.read_bytes()

    audit.path.write_bytes(original_current[: max(1, len(original_current) - 20)])
    with pytest.raises(AuditError):
        audit.verify()
    audit.path.write_bytes(original_current)

    audit.rotated_path.unlink()
    with pytest.raises(AuditError):
        audit.verify()
    audit.rotated_path.write_bytes(original_rotated)

    audit.rotated_path.write_bytes(original_rotated[:-5])
    with pytest.raises(AuditError):
        audit.verify()
    audit.rotated_path.write_bytes(original_rotated)

    broken = bytearray(original_current)
    marker = broken.find(b'"operation":"op"')
    assert marker >= 0
    broken[marker + len(b'"operation":"')] = ord("X")
    audit.path.write_bytes(bytes(broken))
    with pytest.raises(AuditError):
        audit.verify()
    audit.path.write_bytes(original_current)

    audit.head_path.write_text("{}", encoding="utf-8")
    with pytest.raises(AuditError):
        audit.verify()
    audit.head_path.unlink()
    with pytest.raises(AuditError):
        audit.verify()
    audit.head_path.write_bytes(original_head)
    assert audit.verify().last_seq == 3

    audit.head_path.write_bytes(b"not-json")
    with pytest.raises(AuditError):
        AuditLog(state)


def test_audit_legacy_upgrade_and_recovery(tmp_path) -> None:
    state = tmp_path / "legacy"
    state.mkdir()
    legacy_lines = [
        json.dumps(
            {
                "time": "2026-01-01T00:00:00+00:00",
                "device": "old",
                "root": "backup",
                "subpath": "",
                "operation": "old",
                "result": "ok",
                "error_code": None,
                "bytes": 0,
                "plan_digest": None,
                "quarantine_id": None,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        for _ in range(2)
    ]
    old_bytes = ("\n".join(legacy_lines) + "\n").encode("utf-8")
    (state / "audit.jsonl").write_bytes(old_bytes)

    audit = AuditLog(state)
    assert audit.rotated_path.read_bytes() == old_bytes
    records = [
        json.loads(line)
        for line in audit.path.read_text(encoding="utf-8").splitlines()
    ]
    assert len(records) == 1
    assert records[0]["operation"] == "legacy"
    assert records[0]["seq"] == 1
    assert records[0]["legacy"]["size"] == len(old_bytes)
    assert records[0]["legacy"]["sha256"] == hashlib.sha256(old_bytes).hexdigest()
    assert records[0]["legacy"]["seq_start"] == 1
    verification = audit.verify()
    assert verification.current_records == 1
    assert verification.rotated_records == 2

    audit.write(operation="after", result="ok")
    assert audit.verify().current_records == 2
    audit.rotated_path.write_bytes(old_bytes + b"tamper")
    with pytest.raises(AuditError):
        audit.verify()

    other = tmp_path / "recover"
    audit2 = _write_records(other, count=1)
    audit2.path.write_bytes(
        audit2.path.read_bytes() + b'{"seq":2,"partial"'
    )
    result = audit2.verify(recover=True)
    assert result.recovered_bytes > 0
    assert audit2.path.read_bytes().endswith(b"\n")
    audit2.write(operation="after-recovery", result="ok")
    assert audit2.verify().last_seq == 2


def test_audit_legacy_missing_key_is_rejected(tmp_path) -> None:
    state = tmp_path / "missing-key"
    state.mkdir()
    audit = _write_records(state, count=1)
    key_path = audit.key_path
    key_path.unlink()
    with pytest.raises(AuditError):
        AuditLog(state)
    with pytest.raises(AuditError):
        AuditLog.verify_existing(state)


def test_audit_cli_verify_exit_codes(tmp_path, monkeypatch, capsys) -> None:
    state = tmp_path / "cli-state"
    audit = _write_records(state, count=1)
    monkeypatch.setenv("QFS_AGENT_STATE_DIR", str(state))
    code = cli.main(
        ["agent", "audit", "verify", "--lang", "zh_CN", "--color", "never"]
    )
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert "审计日志校验通过" in captured.out

    audit.path.write_bytes(audit.path.read_bytes()[:-5])
    code = cli.main(
        ["agent", "audit", "verify", "--lang", "zh_CN", "--color", "never"]
    )
    captured = capsys.readouterr()
    assert code == 2
    assert "错误" in captured.err


def _build_execution_env(tmp_path: Path):
    rules = ExcludeRules(())
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    (src / "a.txt").write_bytes(b"new-data")
    src_snapshot = hash_root(src, Role.SRC, rules).snapshot
    hash_root(dst, Role.DST, rules)
    dst_snapshot = load_snapshot(dst, Role.DST)
    baseline = from_hash_snapshot(dst_snapshot).content_digest.hex()
    plan, obstacles, error = finalize_plan(
        dst, rules, src_snapshot, dst_snapshot, SyncOptions()
    )
    assert error is None
    fingerprint = plan_fingerprint(plan, obstacles)
    body = encode_snapshot(from_hash_snapshot(src_snapshot), compress=True)
    return rules, dst, src_snapshot, baseline, fingerprint, body


class _Trusted:
    def verify(self, _client_id: str) -> None:
        return None


class _FailingAudit:
    def write(self, **_kwargs) -> None:
        raise OSError("audit disk full")


class _WorkingAudit:
    def __init__(self) -> None:
        self.records: list[dict] = []

    def write(self, **kwargs) -> None:
        self.records.append(kwargs)


def test_audit_failure_before_cleanup_preserves_state(tmp_path) -> None:
    rules, dst, src_snapshot, baseline, fingerprint, body = (
        _build_execution_env(tmp_path)
    )
    record = ExecutionRecord(
        dst,
        "abcdef0123456789",
        plan_digest="0" * 64,
        baseline_digest="0" * 64,
    )
    record.close()
    partial_dir = ensure_state_subdir(dst, "partial")
    orphan = partial_dir / ("0" * 32 + ".part")
    orphan.write_bytes(b"orphan")
    dst_table_before = (dst / ".qfs" / "hashes-dst.sqlite3").read_bytes()

    config = AgentConfig(
        roots=[AgentRoot(alias="backup", path=str(dst), mode=RootMode.FULL)]
    )
    server = SimpleNamespace(
        trusted=_Trusted(),
        config=config,
        checkpoint_bytes=1024,
        checkpoint_seconds=1.0,
        audit=_FailingAudit(),
    )
    params = {
        "alias": "backup",
        "subpath": "",
        "options": {},
        "use_existing_tables": False,
        "baseline_digest": baseline,
        "plan_digest": fingerprint,
    }
    with pytest.raises(RemoteError) as excinfo:
        AgentExecution.begin(
            server,
            client_id="a" * 64,
            params=params,
            body=body,
        )
    assert excinfo.value.code == "audit_failed"
    assert unfinished_records(dst) == 1
    assert orphan.read_bytes() == b"orphan"
    assert (
        dst / ".qfs" / "hashes-dst.sqlite3"
    ).read_bytes() == dst_table_before


def test_audit_failure_before_finish_keeps_record(tmp_path) -> None:
    rules = ExcludeRules(())
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    src_snapshot = hash_root(src, Role.SRC, rules).snapshot
    hash_root(dst, Role.DST, rules)
    dst_snapshot = load_snapshot(dst, Role.DST)
    baseline = from_hash_snapshot(dst_snapshot).content_digest.hex()
    plan, obstacles, error = finalize_plan(
        dst, rules, src_snapshot, dst_snapshot, SyncOptions()
    )
    assert error is None
    fingerprint = plan_fingerprint(plan, obstacles)
    body = encode_snapshot(from_hash_snapshot(src_snapshot), compress=True)
    config = AgentConfig(
        roots=[AgentRoot(alias="backup", path=str(dst), mode=RootMode.FULL)]
    )
    working = _WorkingAudit()
    server = SimpleNamespace(
        trusted=_Trusted(),
        config=config,
        checkpoint_bytes=1024,
        checkpoint_seconds=1.0,
        audit=working,
    )
    params = {
        "alias": "backup",
        "subpath": "",
        "options": {},
        "use_existing_tables": False,
        "baseline_digest": baseline,
        "plan_digest": fingerprint,
    }
    execution = AgentExecution.begin(
        server,
        client_id="b" * 64,
        params=params,
        body=body,
    )
    try:
        assert unfinished_records(dst) == 1
        server.audit = _FailingAudit()
        summary = execution.finish()
        assert summary["exit_code"] == 1
        assert any(
            failure["code"] == "audit_failed"
            for failure in summary["failures"]
        )
        assert unfinished_records(dst) == 1
    finally:
        execution.close()


def test_audit_cross_process_concurrent_append(tmp_path) -> None:
    state = tmp_path / "concurrent"
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from qfs.net.audit import AuditLog\n"
        "audit = AuditLog(Path(sys.argv[1]), lock_timeout=10.0)\n"
        "for _ in range(int(sys.argv[3])):\n"
        "    audit.write(operation='concurrent', result='ok', device=sys.argv[2])\n"
    )
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(state), f"p{index}", "5"],
            env=env,
        )
        for index in range(2)
    ]
    for process in processes:
        assert process.wait(timeout=60) == 0
    audit = AuditLog(state)
    verification = audit.verify()
    assert verification.current_records == 10
    assert verification.last_seq == 10
    records = [
        json.loads(line)
        for line in audit.path.read_text(encoding="utf-8").splitlines()
    ]
    assert [record["seq"] for record in records] == list(range(1, 11))


def test_audit_lock_timeout(tmp_path) -> None:
    state = tmp_path / "locked"
    AuditLog(state)
    locked_audit = AuditLog(state, lock_timeout=0.15)
    script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from qfs.net.audit import AuditLog\n"
        "audit = AuditLog(Path(sys.argv[1]))\n"
        "with audit._file_lock():\n"
        "    print('locked', flush=True)\n"
        "    time.sleep(0.8)\n"
    )
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    holder = subprocess.Popen(
        [sys.executable, "-c", script, str(state)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "locked"
        with pytest.raises(AuditError):
            locked_audit.write(operation="wait", result="ok")
    finally:
        holder.wait(timeout=20)


def test_audit_line_encoding_keeps_unsorted_order(tmp_path) -> None:
    # On-disk lines and offset accounting use insertion order; only MACs use
    # the sorted canonical form.
    record = {"z": 1, "a": 2}
    assert audit_module._encode_record_line(record) == b'{"z":1,"a":2}\n'
    assert audit_module._canonical(record) == b'{"a":2,"z":1}'

    state = tmp_path / "state"
    audit = AuditLog(state)
    audit.write(operation="op", result="ok", device="device-x")
    raw = audit.path.read_bytes()
    parsed = json.loads(raw.decode("utf-8"))
    assert raw == audit_module._encode_record_line(parsed)
    verification = audit.verify()
    assert verification.current_records == 1
    assert verification.last_seq == 1
