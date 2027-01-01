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
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from qfs import cli
from qfs import agent_cli
from qfs.agent_config import AgentConfigStore
from qfs.errors import RemoteError
from qfs.net.identity import (
    DEFAULT_IDENTITY_VALIDITY_DAYS,
    PeerStore,
    TrustedClients,
    certificate_expiry_warning,
    load_identity,
    load_or_create_identity,
    validate_device_certificate,
)
from qfs.net.permissions import RootMode
from qfs.output import Console

NOW = datetime(2031, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def _real_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def test_identity_validity_defaults_env_api_and_old_cert(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.delenv("QFS_IDENTITY_VALIDITY_DAYS", raising=False)
    first = load_or_create_identity(tmp_path / "default", now=NOW)
    assert DEFAULT_IDENTITY_VALIDITY_DAYS == 730
    assert first.certificate.not_valid_after_utc == NOW + timedelta(days=730)
    assert first.certificate.not_valid_before_utc == NOW - timedelta(days=1)

    monkeypatch.setenv("QFS_IDENTITY_VALIDITY_DAYS", "45")
    env_identity = load_or_create_identity(tmp_path / "env", now=NOW)
    assert env_identity.certificate.not_valid_after_utc == NOW + timedelta(
        days=45
    )

    api_identity = load_or_create_identity(
        tmp_path / "api", validity_days=10, now=NOW
    )
    assert api_identity.certificate.not_valid_after_utc == NOW + timedelta(
        days=10
    )

    # Existing identities are reused even when the configured lifetime or
    # current time changes; qfs never rotates identities automatically.
    later = NOW + timedelta(days=700)
    reloaded = load_or_create_identity(tmp_path / "default", now=later)
    assert reloaded.device_id == first.device_id
    assert reloaded.cert_pem == first.cert_pem

    for bad in (0, -1, True, 3651, "30"):
        with pytest.raises(RemoteError):
            load_or_create_identity(
                tmp_path / f"bad-{bad}",
                validity_days=bad,  # type: ignore[arg-type]
                now=NOW,
            )
    monkeypatch.setenv("QFS_IDENTITY_VALIDITY_DAYS", "nope")
    with pytest.raises(RemoteError):
        load_or_create_identity(tmp_path / "bad-env", now=NOW)

    # Legacy ten-year certificates remain accepted until their own expiry.
    old = load_or_create_identity(
        tmp_path / "old", validity_days=3650, now=NOW
    )
    assert old.certificate.not_valid_after_utc == NOW + timedelta(days=3650)
    loaded_old = load_identity(
        tmp_path / "old", now=NOW + timedelta(days=3000)
    )
    assert loaded_old.device_id == old.device_id
    validate_device_certificate(old.certificate, now=NOW + timedelta(days=3649))
    with pytest.raises(RemoteError):
        validate_device_certificate(
            old.certificate, now=NOW + timedelta(days=3651)
        )


def test_certificate_expiry_warning_boundaries_and_clock(
    tmp_path, monkeypatch
) -> None:
    created = NOW - timedelta(days=40)
    identity = load_or_create_identity(
        tmp_path / "warn", validity_days=40, now=created
    )
    cert = identity.certificate
    not_after = cert.not_valid_after_utc

    assert (
        certificate_expiry_warning(
            cert,
            device_id=identity.device_id,
            now=not_after - timedelta(days=30, seconds=1),
        )
        is None
    )
    warn = certificate_expiry_warning(
        cert,
        device_id=identity.device_id,
        now=not_after - timedelta(days=30),
    )
    assert warn is not None
    assert "即将到期" in warn and "不会自动轮换" in warn
    assert "30" in warn and identity.device_id in warn

    near = certificate_expiry_warning(
        cert,
        device_id=identity.device_id,
        now=not_after - timedelta(hours=2),
    )
    assert near is not None and "即将到期" in near and "剩余 1 天" in near

    expired = certificate_expiry_warning(
        cert,
        device_id=identity.device_id,
        now=not_after + timedelta(seconds=1),
    )
    assert expired is not None and "已过期" in expired

    monkeypatch.setattr(
        "qfs.net.identity._now_utc",
        lambda: not_after - timedelta(days=5),
    )
    injected = certificate_expiry_warning(
        cert, device_id=identity.device_id
    )
    assert injected is not None and "即将到期" in injected


def test_peer_list_warns_about_near_expiry(tmp_path, monkeypatch, capsys) -> None:
    now = _real_now()
    client_state = tmp_path / "client-state"
    agent_state = tmp_path / "agent-state"
    monkeypatch.setenv("QFS_CLIENT_STATE_DIR", str(client_state))
    monkeypatch.setenv("QFS_AGENT_STATE_DIR", str(agent_state))
    local = load_or_create_identity(client_state, validity_days=5, now=now)
    peer_identity = load_or_create_identity(
        tmp_path / "peer-state", validity_days=5, now=now
    )
    PeerStore(client_state).add(
        cert_pem=peer_identity.cert_pem,
        host="127.0.0.1",
        port=7443,
        name="near-peer",
    )

    code = cli.main(["peer", "list", "--lang", "zh_CN", "--color", "never"])
    captured = capsys.readouterr()
    assert code == 0
    assert "near-peer" in captured.out
    assert captured.out.count("即将到期") == 2
    assert local.device_id in captured.out
    assert peer_identity.device_id in captured.out

    agent_identity = load_or_create_identity(
        agent_state, validity_days=5, now=now
    )
    TrustedClients(agent_state).add(peer_identity.cert_pem)
    code = cli.main(
        ["agent", "peer", "list", "--lang", "zh_CN", "--color", "never"]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out.count("即将到期") == 2
    assert agent_identity.device_id in captured.out
    assert peer_identity.device_id in captured.out


def test_agent_startup_and_first_session_warn_near_expiry(
    tmp_path, monkeypatch, capsys
) -> None:
    now = _real_now()
    agent_state = tmp_path / "start-agent"
    client_state = tmp_path / "start-client"
    monkeypatch.setenv("QFS_AGENT_STATE_DIR", str(agent_state))
    monkeypatch.setenv("QFS_CLIENT_STATE_DIR", str(client_state))
    monkeypatch.setenv("QFS_IDENTITY_VALIDITY_DAYS", "5")
    agent_identity = load_or_create_identity(agent_state, now=now)
    root = tmp_path / "allowed"
    root.mkdir()
    AgentConfigStore(agent_state).add_root(
        "backup", str(root), RootMode.RO
    )

    class FakeServer:
        def __init__(self, config):
            self.config = config
            self.identity = load_identity(agent_state)

        def bind(self):
            return ("127.0.0.1", 0)

        def start_background(self):
            return None

        def wait(self, timeout=None):
            return None

        def stop(self):
            return None

    monkeypatch.setattr(agent_cli, "AgentServer", FakeServer)
    out = io.StringIO()
    err = io.StringIO()
    console = Console(out=out, err=err)
    code = agent_cli._run_agent_foreground(
        SimpleNamespace(listen=None, root=None), console
    )
    assert code == 0
    assert "即将到期" in out.getvalue()
    assert "不会自动轮换" in out.getvalue()
    assert agent_identity.device_id in out.getvalue()

    # First authenticated client session emits near-expiry warnings once.
    from tests.test_remote_agent import AgentEnv, _cli, _write_tree

    session_root = tmp_path / "session"
    session_root.mkdir()
    with AgentEnv(session_root, monkeypatch, "ro") as env:
        env.pair()
        _write_tree(env.dst)
        code, out_text, err_text = _cli(
            ["hash", env.uri, "--role", "dst"], capsys
        )
        assert code == 0, err_text
        assert err_text.count("即将到期") == 2
        code, out_text, second_err = _cli(
            ["hash", env.uri, "--role", "dst"], capsys
        )
        assert code == 0, second_err
        assert "即将到期" not in second_err


def test_client_expiry_warning_deduplicates_per_certificate(capsys) -> None:
    from qfs.net import client as client_module

    client_module._WARNED_EXPIRY.clear()
    try:
        client_module._warn_expiry_once("local:device-a", "warning day 1")
        client_module._warn_expiry_once("local:device-a", "warning day 2")
        client_module._warn_expiry_once("local:device-a", None)
        client_module._warn_expiry_once("peer:device-b", "warning day 1")
    finally:
        client_module._WARNED_EXPIRY.clear()
    err = capsys.readouterr().err
    assert err.count("warning day 1") == 2
    assert "warning day 2" not in err
