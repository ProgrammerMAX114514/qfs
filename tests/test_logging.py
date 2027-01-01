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
import os
import stat
from pathlib import Path

import pytest

from qfs import log
from qfs.log import (
    configure_logging,
    correlation_scope,
    hash_path,
    log_event,
    reset_logging,
)


@pytest.fixture(autouse=True)
def _clean_log_configuration():
    reset_logging()
    yield
    reset_logging()


def _json_lines(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_logging_is_silent_by_default(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("QFS_LOG_LEVEL", raising=False)
    monkeypatch.delenv("QFS_LOG_FILE", raising=False)
    assert not log.is_enabled()
    log_event(
        "error",
        "test.default",
        "should.not.write",
        path=str(tmp_path / "secret.txt"),
        secret="hidden",
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert list(tmp_path.iterdir()) == []


def test_explicit_json_fields_redaction_and_correlation(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.delenv("QFS_LOG_LEVEL", raising=False)
    log_file = tmp_path / "qfs-log.jsonl"
    configure_logging("debug", file=log_file)
    assert log.is_enabled("debug")

    raw_path = str(tmp_path / "secret-dir" / "file.txt")
    log_event("debug", "test.component", "debug.event", ignored=True)
    assert _json_lines(log_file)[0]["event"] == "debug.event"

    with correlation_scope("request-123"):
        log_event(
            "info",
            "test.component",
            "test.event",
            path=raw_path,
            rel_path="/tmp/absolute/secret",
            root=tmp_path,
            alias="backup",
            secret="hunter2",
            key_pem="PEMDATA",
            cert_pem="CERTDATA",
            pairing_code="ABCD123456",
            payload=b"raw-bytes",
            blob=b"abc",
            error_code="ok",
            conn_id=7,
            data={"path": "/home/alice/private", "token": "tok", "safe": 1},
            exc=ValueError(f"failed at {raw_path}"),
        )

    lines = _json_lines(log_file)
    assert len(lines) == 2
    record = lines[1]
    assert record["level"] == "info"
    assert record["component"] == "test.component"
    assert record["event"] == "test.event"
    assert record["correlation_id"] == "request-123"
    assert record["ts"].endswith("Z")
    assert record["alias"] == "backup"
    assert record["error_code"] == "ok"
    assert record["conn_id"] == 7
    assert record["path"] == hash_path(raw_path)
    assert record["rel_path"] == hash_path("/tmp/absolute/secret")
    assert record["root"] == hash_path(tmp_path)
    assert record["secret"] == "[REDACTED]"
    assert record["key_pem"] == "[REDACTED]"
    assert record["cert_pem"] == "[REDACTED]"
    assert record["pairing_code"] == "[REDACTED]"
    assert record["payload"] == "[REDACTED]"
    assert record["blob"] == "[bytes:3]"
    assert record["data"]["path"] == hash_path("/home/alice/private")
    assert record["data"]["token"] == "[REDACTED]"
    assert record["data"]["safe"] == 1
    assert record["exception"]["type"] == "ValueError"
    assert "secret-dir" not in record["exception"]["message"]
    assert "secret.txt" not in record["exception"]["message"]
    assert "sha256:" in record["exception"]["message"]
    text = log_file.read_text(encoding="utf-8")
    for forbidden in (
        "hunter2",
        "PEMDATA",
        "CERTDATA",
        "ABCD123456",
        "raw-bytes",
        "secret-dir",
        "absolute/secret",
        "home/alice",
    ):
        assert forbidden not in text

    # Correlation is derived from execution/connection identifiers.
    log_event("info", "test.component", "with.exec", exec_id="exec-9")
    assert _json_lines(log_file)[-1]["correlation_id"] == "exec:exec-9"
    log_event("info", "test.component", "with.conn", conn_id=42)
    assert _json_lines(log_file)[-1]["correlation_id"] == "conn:42"

    # Level threshold suppresses lower-severity records.
    configure_logging("warning", file=log_file)
    count_before = len(_json_lines(log_file))
    log_event("info", "test.component", "suppressed")
    log_event("warning", "test.component", "warning.event")
    lines_after = _json_lines(log_file)
    assert len(lines_after) == count_before + 1
    assert lines_after[-1]["event"] == "warning.event"
    assert capsys.readouterr().err == ""


def test_environment_configuration_and_stderr_mode(
    tmp_path, monkeypatch, capsys
) -> None:
    log_file = tmp_path / "env-log.jsonl"
    monkeypatch.setenv("QFS_LOG_LEVEL", "warning")
    monkeypatch.setenv("QFS_LOG_FILE", str(log_file))
    log_event("info", "test.env", "suppressed")
    assert not log_file.exists()
    log_event("warning", "test.env", "warning.event", path="/secret/path")
    assert len(_json_lines(log_file)) == 1
    monkeypatch.setenv("QFS_LOG_LEVEL", "debug")
    log_event("debug", "test.env", "debug.event", conn_id=3)
    lines = _json_lines(log_file)
    assert [item["event"] for item in lines] == [
        "warning.event",
        "debug.event",
    ]
    assert lines[0]["path"] == hash_path("/secret/path")
    # Ensure raw path never appears.
    assert "/secret/path" not in log_file.read_text(encoding="utf-8")

    # Without QFS_LOG_FILE the enabled logger writes JSON lines to stderr.
    monkeypatch.setenv("QFS_LOG_LEVEL", "info")
    monkeypatch.delenv("QFS_LOG_FILE", raising=False)
    log_event("info", "test.stderr", "stderr.event")
    captured = capsys.readouterr()
    assert captured.out == ""
    parsed = json.loads(captured.err.strip())
    assert parsed["event"] == "stderr.event"
    assert parsed["level"] == "info"

    # Invalid environment level disables logging without raising.
    monkeypatch.setenv("QFS_LOG_LEVEL", "not-a-level")
    log_event("error", "test.stderr", "ignored")
    assert capsys.readouterr().err == ""

    # Explicit configuration overrides the environment until reset.
    other = tmp_path / "explicit-log.jsonl"
    configure_logging("info", file=other)
    log_event("info", "test.explicit", "explicit.event")
    assert _json_lines(other)[0]["event"] == "explicit.event"
    reset_logging()
    logical = tmp_path / "env-after-reset.jsonl"
    monkeypatch.setenv("QFS_LOG_LEVEL", "info")
    monkeypatch.setenv("QFS_LOG_FILE", str(logical))
    log_event("info", "test.env", "after.reset")
    assert _json_lines(logical)[0]["event"] == "after.reset"


def test_rotation_and_private_permissions(
    tmp_path, monkeypatch, capsys
) -> None:
    calls: list[Path] = []
    if os.name == "nt":
        import qfs.net.identity as identity_module

        def fake_restrict(path, *, directory):
            target = Path(path)
            assert directory is False
            # New or rotated active files are restricted before any content.
            assert not target.exists() or target.stat().st_size == 0
            calls.append(target)

        monkeypatch.setattr(
            identity_module, "restrict_private", fake_restrict
        )
    log_file = tmp_path / "rotating.jsonl"
    configure_logging("info", file=log_file, max_bytes=400)
    for index in range(12):
        log_event(
            "info",
            "test.rotate",
            "rotate.event",
            index=index,
            padding="x" * 80,
        )
    rotated = tmp_path / "rotating.jsonl.1"
    assert rotated.exists()
    assert log_file.exists()
    first = _json_lines(rotated)
    current = _json_lines(log_file)
    assert first and current
    assert all(item["component"] == "test.rotate" for item in first + current)
    assert current[-1]["index"] == 11
    assert max(item["index"] for item in first) < min(
        item["index"] for item in current
    )
    assert rotated.stat().st_size <= 400
    assert log_file.stat().st_size <= 400
    if os.name != "nt":
        assert stat.S_IMODE(log_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(rotated.stat().st_mode) == 0o600
    else:
        # Initial creation plus every rotation must re-apply private ACLs.
        assert len(calls) >= 3
        assert set(calls) == {log_file}
    assert capsys.readouterr().err == ""


def test_logging_failure_is_non_blocking_and_warns_once(
    tmp_path, monkeypatch, capsys
) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    bad_file = blocker / "log.jsonl"
    configure_logging("info", file=bad_file)
    log_event("error", "test.fail", "first")
    log_event("error", "test.fail", "second")
    captured = capsys.readouterr()
    assert captured.err.count("结构化日志已禁用") == 1
    assert not log.is_enabled("error")

    # Rotation failures are also non-blocking and disable the logger.
    log_file = tmp_path / "rotate-fail.jsonl"
    configure_logging("info", file=log_file, max_bytes=120)
    log_event("info", "test.fail", "initial", padding="y" * 80)
    conflict = tmp_path / "rotate-fail.jsonl.1"
    conflict.mkdir()
    log_event("info", "test.fail", "next", padding="y" * 80)
    captured = capsys.readouterr()
    assert captured.err.count("结构化日志已禁用") == 1
    assert log_file.exists()


def test_server_and_audit_events_integrate_with_logging(
    tmp_path, monkeypatch, capsys
) -> None:
    log_file = tmp_path / "integration.jsonl"
    monkeypatch.setenv("QFS_LOG_LEVEL", "debug")
    monkeypatch.setenv("QFS_LOG_FILE", str(log_file))
    from tests.test_remote_agent import AgentEnv, _cli, _write_tree

    integration_root = tmp_path / "env"
    integration_root.mkdir()
    with AgentEnv(integration_root, monkeypatch, "ro") as env:
        env.pair()
        _write_tree(env.dst)
        code, out, err = _cli(["hash", env.uri, "--role", "dst"], capsys)
        assert code == 0, out + err

    lines = _json_lines(log_file)
    events = {item["event"] for item in lines}
    assert {
        "pair.handshake",
        "session.established",
        "audit.recorded",
    } <= events
    assert "connection.accepted" in events
    assert all("correlation_id" in item for item in lines)
    text = log_file.read_text(encoding="utf-8").lower()
    assert "begin certificate" not in text
    assert "private key" not in text
    assert "pairing_code" not in text or '"[redacted]"' in text
