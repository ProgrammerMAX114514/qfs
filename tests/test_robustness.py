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

import pytest

from qfs import hashing, log
from qfs.errors import QfsError, RemoteError
from qfs.log import configure_logging, reset_logging
from qfs.net import audit as audit_module
from qfs.net.audit import AuditLog
from qfs.net.execution import AgentExecution
from qfs.net.server import _HashRpcProgress


@pytest.fixture(autouse=True)
def _clean_log_configuration():
    reset_logging()
    yield
    reset_logging()


def _events(path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_audit_does_not_wrap_base_exceptions(tmp_path, monkeypatch) -> None:
    audit = AuditLog(tmp_path / "audit-state")

    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(audit_module, "restrict_private", interrupt)
    target = audit.state_dir / "payload.bin"
    with pytest.raises(KeyboardInterrupt):
        audit._atomic_write_private(target, b"data")
    assert not list(audit.state_dir.glob(".payload.bin.*.tmp"))


def test_hash_file_stable_propagates_unexpected_errors(
    tmp_path, monkeypatch, capsys
) -> None:
    path = tmp_path / "data.bin"
    path.write_bytes(b"payload")

    def broken_digest(*_args, **_kwargs):
        raise TypeError("programming error")

    monkeypatch.setattr(hashing, "_digest_fd", broken_digest)
    with pytest.raises(TypeError):
        hashing.hash_file_stable(path)
    assert capsys.readouterr().err == ""

    # Expected value errors are still retried and converted to ScanError.
    def value_error(*_args, **_kwargs):
        raise ValueError("unexpected value")

    monkeypatch.setattr(hashing, "_digest_fd", value_error)
    with pytest.raises(hashing.ScanError):
        hashing.hash_file_stable(path)


def test_execution_abort_silent_logs_qfs_errors_and_propagates_bugs(
    tmp_path, monkeypatch
) -> None:
    log_file = tmp_path / "robust.jsonl"
    configure_logging("debug", file=log_file)
    execution = object.__new__(AgentExecution)
    execution._finished = False
    execution.exec_id = "exec-1"
    execution.client_id = "client-1"

    def qfs_failure(self, _status):
        raise QfsError("abort failure")

    monkeypatch.setattr(AgentExecution, "_record_result", qfs_failure)
    execution.abort_silent()
    events = _events(log_file)
    assert any(
        item["event"] == "exec.abort_silent_failed"
        and item["exec_id"] == "exec-1"
        for item in events
    )

    def bug(self, _status):
        raise RuntimeError("unexpected bug")

    monkeypatch.setattr(AgentExecution, "_record_result", bug)
    with pytest.raises(RuntimeError):
        execution.abort_silent()


def test_hash_progress_narrows_transport_errors(tmp_path) -> None:
    log_file = tmp_path / "progress.jsonl"
    configure_logging("debug", file=log_file)

    class FakeTransport:
        def __init__(self, error):
            self.error = error

        def send_message(self, *_args, **_kwargs):
            raise self.error

    progress = _HashRpcProgress(FakeTransport(RemoteError("gone")), 5)
    progress._send_locked({"type": "hash_progress"})
    assert progress.cancel_event.is_set()
    assert any(
        item["event"] == "hash.progress_send_failed"
        and item["stream_id"] == 5
        for item in _events(log_file)
    )

    second = _HashRpcProgress(FakeTransport(RuntimeError("bug")), 6)
    with pytest.raises(RuntimeError):
        second._send_locked({"type": "hash_progress"})
