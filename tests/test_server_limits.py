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

from types import SimpleNamespace

import pytest

from qfs.agent_config import AgentConfig, AgentRoot
from qfs.errors import PortableError, RemoteError, TableError
from qfs.exclude import ExcludeRules
from qfs.hashing import hash_root
from qfs.models import Role
from qfs.net import server as server_module
from qfs.net.client import remote_list_dir, remote_list_dir_page
from qfs.net.dispatch import remote_error_from_code
from qfs.net.permissions import RootMode
from qfs.net.server import (
    AgentServer,
    _audit_target,
    _scan_dir_page,
    _validate_dir_params,
    _validate_hash_params,
)


def test_directory_pagination_stable_and_skips_reserved(tmp_path) -> None:
    (tmp_path / ".qfs").mkdir()
    (tmp_path / ".qfs" / "state").write_bytes(b"x")
    names = [f"file_{index:02d}.txt" for index in range(9)]
    for name in names:
        (tmp_path / name).write_bytes(b"x")
    (tmp_path / "folder").mkdir()
    expected = sorted([*names, "folder"])

    collected: list[str] = []
    cursor = None
    pages = 0
    while True:
        page, next_cursor, truncated = _scan_dir_page(
            tmp_path, limit=3, cursor=cursor
        )
        pages += 1
        assert len(page) <= 3
        collected.extend(item["name"] for item in page)
        if next_cursor is None:
            assert truncated is False
            break
        assert truncated is True
        cursor = next_cursor
    assert pages == 4
    assert collected == expected
    assert len(collected) == len(set(collected))

    folder = [
        item
        for item in _scan_dir_page(tmp_path, limit=20)[0]
        if item["name"] == "folder"
    ]
    assert folder == [{"name": "folder", "kind": "dir"}]


def test_directory_legacy_hard_limit_and_param_validation(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(server_module, "DIR_LIST_HARD_LIMIT", 5)
    for index in range(8):
        (tmp_path / f"f{index}").write_bytes(b"x")
    limit, cursor = _validate_dir_params({})
    assert (limit, cursor) == (5, None)
    page, next_cursor, truncated = _scan_dir_page(
        tmp_path, limit=limit, cursor=cursor
    )
    assert [item["name"] for item in page] == [f"f{i}" for i in range(5)]
    assert truncated is True
    assert next_cursor == "f4"

    page2, next_cursor2, truncated2 = _scan_dir_page(
        tmp_path, limit=5, cursor="f4"
    )
    assert [item["name"] for item in page2] == ["f5", "f6", "f7"]
    assert next_cursor2 is None
    assert truncated2 is False

    for bad in (
        {"limit": 0},
        {"limit": -1},
        {"limit": True},
        {"limit": "3"},
        {"limit": 6},
        {"cursor": 3},
        {"cursor": "x" * 5000},
    ):
        with pytest.raises(RemoteError) as excinfo:
            _validate_dir_params(bad)
        assert excinfo.value.code == "invalid_request"


class _OldSession:
    def __init__(self, entries):
        self.entries = entries
        self.calls: list[dict] = []

    def call(self, op, params, **_kwargs):
        assert op == "dir_list"
        self.calls.append(params)
        return {"entries": self.entries}, b""


class _NewSession:
    def __init__(self, entries):
        self.entries = sorted(entries, key=lambda item: item["name"])
        self.calls: list[dict] = []

    def call(self, op, params, **_kwargs):
        assert op == "dir_list"
        self.calls.append(params)
        limit = int(params.get("limit", 1000))
        cursor = params.get("cursor")
        candidates = [
            item
            for item in self.entries
            if cursor is None or item["name"] > cursor
        ]
        page = candidates[:limit]
        has_more = len(candidates) > limit
        next_cursor = page[-1]["name"] if has_more and page else None
        return {
            "entries": page,
            "next_cursor": next_cursor,
            "truncated": has_more,
        }, b""


def test_client_old_and_new_agent_compatibility() -> None:
    entries = [
        {"name": f"n{index:02d}", "kind": "file"} for index in range(25)
    ]
    target = SimpleNamespace(alias="backup", subpath="sub")
    old = _OldSession(entries)
    page, next_cursor = remote_list_dir_page(old, target, limit=10)
    assert page == entries
    assert next_cursor is None
    assert old.calls[0]["limit"] == 10
    old_all = _OldSession(entries)
    assert remote_list_dir(old_all, target) == entries

    new = _NewSession(entries)
    first, cursor = remote_list_dir_page(new, target, limit=10)
    assert [item["name"] for item in first] == [f"n{i:02d}" for i in range(10)]
    assert cursor == "n09"
    assert remote_list_dir(new, target) == entries

    paged = _NewSession(entries)
    collected: list[dict] = []
    cursor = None
    while True:
        page, cursor = remote_list_dir_page(
            paged, target, limit=10, cursor=cursor
        )
        collected.extend(page)
        if cursor is None:
            break
    assert collected == entries
    assert len(paged.calls) == 3
    assert any(call.get("cursor") for call in paged.calls[1:])


def test_rules_boundaries_and_audit_target_validation() -> None:
    base = {
        "alias": "backup",
        "subpath": "",
        "role": "dst",
        "rules": [],
        "rehash": False,
        "jobs": None,
    }
    parsed = _validate_hash_params(base)
    assert parsed["rules"] == ()

    exactly_count = {**base, "rules": ["a"] * 512}
    assert len(_validate_hash_params(exactly_count)["rules"]) == 512
    with pytest.raises(RemoteError) as excinfo:
        _validate_hash_params({**base, "rules": ["a"] * 513})
    assert excinfo.value.code == "invalid_request"

    assert len(_validate_hash_params({**base, "rules": ["x" * 1024]})["rules"]) == 1
    with pytest.raises(RemoteError):
        _validate_hash_params({**base, "rules": ["x" * 1025]})

    exactly_bytes = {**base, "rules": ["x" * 1024] * 64}
    assert len(_validate_hash_params(exactly_bytes)["rules"]) == 64
    with pytest.raises(RemoteError):
        _validate_hash_params({**base, "rules": ["x" * 1024] * 64 + ["y"]})

    assert _audit_target(
        {"alias": "backup", "subpath": "photos/2026"}
    ) == ("backup", "photos/2026")
    assert _audit_target({"alias": "bad:alias", "subpath": "../x"}) == (
        None,
        "",
    )
    assert _audit_target({"alias": "a" * 300, "subpath": ".qfs/x"}) == (
        None,
        "",
    )


def test_table_get_snapshot_too_large_and_table_error(tmp_path, monkeypatch) -> None:
    rules = ExcludeRules(())
    dst = tmp_path / "dst"
    dst.mkdir()
    hash_root(dst, Role.DST, rules)
    config = AgentConfig(
        roots=[AgentRoot(alias="backup", path=str(dst), mode=RootMode.RO)]
    )
    fake_server = SimpleNamespace(config=config)
    params = {"alias": "backup", "subpath": "", "role": "dst"}

    def too_large(_snapshot, **_kwargs):
        raise PortableError("too large")

    monkeypatch.setattr(server_module, "encode_snapshot", too_large)
    with pytest.raises(RemoteError) as excinfo:
        AgentServer._execute(fake_server, "table_get", params)
    assert excinfo.value.code == "snapshot_too_large"
    assert "大小限制" in str(remote_error_from_code("snapshot_too_large"))

    def bad_table(*_args, **_kwargs):
        raise TableError("corrupt")

    monkeypatch.setattr(server_module, "load_snapshot", bad_table)
    with pytest.raises(TableError):
        AgentServer._execute(fake_server, "table_get", params)
    assert "哈希表" in str(remote_error_from_code("table_error"))
