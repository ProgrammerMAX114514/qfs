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
import shutil
import subprocess
from pathlib import Path

import pytest

from tools import devtool


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [devtool.resolve_git(), "-C", str(repo), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc.returncode == 0, f"git {args} failed: {proc.stderr}"
    return proc


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [devtool.resolve_git(), "init", "-b", "main", str(path)],
        check=True,
        capture_output=True,
    )
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "commit.gpgsign", "false")
    return path


def _commit(repo: Path, name: str, content: str, message: str) -> None:
    (repo / name).write_text(content, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-m", message)


def test_status_and_merged_branches(tmp_path, capsys) -> None:
    repo = _init_repo(tmp_path / "repo")
    _commit(repo, "a.txt", "one\n", "init")
    _git(repo, "checkout", "-b", "feat/done")
    _commit(repo, "b.txt", "two\n", "done work")
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "feat/done", "-m", "merge done")
    _git(repo, "checkout", "-b", "feat/wip")
    _commit(repo, "c.txt", "three\n", "unmerged work")
    _git(repo, "checkout", "main")

    code = devtool.main(["status", "--root", str(repo), "--json"])
    assert code == 0
    data = json.loads(capsys.readouterr().out)
    assert data["branch"] == "main"
    assert data["dirty_count"] == 0
    assert "feat/done" in data["merged_branches"]
    assert "feat/wip" in data["unmerged_branches"]
    assert data["tags"] == []

    code = devtool.main(
        ["merged-branches", "--root", str(repo), "--base", "main"]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "feat/done" in out and "feat/wip" not in out
    assert "dry-run" in out
    assert _git(repo, "branch", "--list", "feat/done").stdout.strip()

    code = devtool.main(
        [
            "merged-branches",
            "--root",
            str(repo),
            "--base",
            "main",
            "--prune",
        ]
    )
    assert code == 2
    assert "需要同时提供 --prune 与 --yes" in capsys.readouterr().err
    assert _git(repo, "branch", "--list", "feat/done").stdout.strip()

    code = devtool.main(
        [
            "merged-branches",
            "--root",
            str(repo),
            "--base",
            "main",
            "--prune",
            "--yes",
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "已删除：feat/done" in out
    assert not _git(repo, "branch", "--list", "feat/done").stdout.strip()
    assert _git(repo, "branch", "--list", "feat/wip").stdout.strip()


def test_status_rejects_non_repository(tmp_path, capsys) -> None:
    code = devtool.main(["status", "--root", str(tmp_path / "missing")])
    assert code == 1
    assert "不是 Git 仓库" in capsys.readouterr().err


def test_check_text_reports_hygiene_issues(tmp_path, capsys) -> None:
    clean = tmp_path / "ok.txt"
    clean.write_text("hello\n", encoding="utf-8")
    code = devtool.main(
        ["check-text", "--root", str(tmp_path), "--path", "ok.txt"]
    )
    assert code == 0
    assert "文本检查通过" in capsys.readouterr().out

    (tmp_path / "trailing.txt").write_text("a  \nb\n", encoding="utf-8")
    (tmp_path / "nofinal.txt").write_text("abc", encoding="utf-8")
    (tmp_path / "mixed.txt").write_bytes(b"a\r\nb\n")
    (tmp_path / "bad-utf8.txt").write_bytes(b"ok \xff\xfe\n")
    (tmp_path / "binary.dat").write_bytes(b"\x00\x01\x02\x03")

    code = devtool.main(
        [
            "check-text",
            "--root",
            str(tmp_path),
            "--path",
            "trailing.txt",
            "--path",
            "nofinal.txt",
            "--path",
            "mixed.txt",
            "--path",
            "bad-utf8.txt",
            "--path",
            "binary.dat",
        ]
    )
    assert code == 1
    out = capsys.readouterr().out
    assert "尾随空白" in out
    assert "缺少换行" in out
    assert "混合行尾" in out
    assert "UTF-8" in out
    assert "binary.dat" not in out


def test_check_text_defaults_to_tracked_files(tmp_path, capsys) -> None:
    repo = _init_repo(tmp_path / "repo")
    _commit(repo, "ok.txt", "clean\n", "init")
    (repo / "untracked-bad.txt").write_text("bad  ", encoding="utf-8")
    code = devtool.main(["check-text", "--root", str(repo)])
    assert code == 0
    assert "文本检查通过：1 个文件" in capsys.readouterr().out


def test_signature_header_detection_and_inspection(tmp_path, capsys) -> None:
    signed_raw = (
        "tree abc\n"
        "parent def\n"
        "author A <a@example.com> 1700000000 +0000\n"
        "committer A <a@example.com> 1700000000 +0000\n"
        "gpgsig -----BEGIN PGP SIGNATURE-----\n"
        " \n"
        " fake\n"
        " -----END PGP SIGNATURE-----\n"
        "\n"
        "subject line\n"
        "body line\n"
    )
    assert devtool.commit_has_gpgsig(signed_raw) is True
    assert devtool.commit_subject(signed_raw) == "subject line"
    assert devtool.commit_has_gpgsig("tree abc\n\nunsigned\n") is False
    assert (
        devtool.commit_has_gpgsig("tree abc\ngpgsig-sha256 x\n\nmsg\n") is True
    )

    repo = _init_repo(tmp_path / "repo")
    _commit(repo, "a.txt", "one\n", "unsigned commit")
    results = devtool.inspect_signatures(repo)
    assert len(results) == 1
    assert results[0]["signed"] is False
    assert results[0]["subject"] == "unsigned commit"

    tree = _git(repo, "rev-parse", "HEAD^{tree}").stdout.strip()
    parent = _git(repo, "rev-parse", "HEAD").stdout.strip()
    raw = (
        f"tree {tree}\n"
        f"parent {parent}\n"
        "author Test <test@example.com> 1700000000 +0000\n"
        "committer Test <test@example.com> 1700000000 +0000\n"
        "gpgsig -----BEGIN PGP SIGNATURE-----\n"
        " \n"
        " ZmFrZQ==\n"
        " -----END PGP SIGNATURE-----\n"
        "\n"
        "fake signed commit\n"
    )
    proc = subprocess.run(
        [
            devtool.resolve_git(),
            "-C",
            str(repo),
            "hash-object",
            "-t",
            "commit",
            "-w",
            "--stdin",
        ],
        input=raw.encode("utf-8"),
        capture_output=True,
        check=True,
    )
    signed_sha = proc.stdout.decode("ascii").strip()
    _git(repo, "update-ref", "refs/heads/main", signed_sha)

    results = devtool.inspect_signatures(repo)
    assert results[0]["sha"] == signed_sha
    assert results[0]["signed"] is True
    assert results[0]["subject"] == "fake signed commit"

    code = devtool.main(
        ["check-signatures", "--root", str(repo), "--limit", "1"]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "有签名头" in out and "fake signed commit" in out

    code = devtool.main(
        ["check-signatures", "--root", str(repo), "--limit", "2"]
    )
    assert code == 1
    out = capsys.readouterr().out
    assert "未签名" in out and "unsigned commit" in out


def test_gpg_health_paths(monkeypatch, capsys) -> None:
    base_calls = {"count": 0}

    def fake_run_tool(command, timeout=30.0):
        base_calls["count"] += 1
        if "--version" in command:
            return subprocess.CompletedProcess(
                command, 0, "gpg (GnuPG) 2.5.24\nlibgcrypt 1.12\n", ""
            )
        return subprocess.CompletedProcess(
            command,
            0,
            "gpg:OpenPGP:path:1:1:\ngpg-agent:Private Keys:path:1:1:\n",
            "",
        )

    monkeypatch.setattr(devtool, "_find_gpg", lambda explicit: "fake-gpg")
    monkeypatch.setattr(
        devtool, "_find_gpgconf", lambda gpg, explicit: "fake-gpgconf"
    )
    monkeypatch.setattr(devtool, "_run_tool", fake_run_tool)
    code, info = devtool.gpg_health()
    assert code == 0
    assert info["ok"] is True
    assert info["version"] == "gpg (GnuPG) 2.5.24"
    assert info["programs"] == 2

    code = devtool.main(["gpg-health"])
    assert code == 0
    out = capsys.readouterr().out
    assert "守护组件检查通过" in out

    def failing_run_tool(command, timeout=30.0):
        if "--version" in command:
            return subprocess.CompletedProcess(command, 0, "gpg (GnuPG) 2.5\n", "")
        return subprocess.CompletedProcess(command, 1, "", "keyboxd failure")

    monkeypatch.setattr(devtool, "_run_tool", failing_run_tool)
    code = devtool.main(["gpg-health"])
    assert code == 1
    err = capsys.readouterr().err
    assert "keyboxd failure" in err
    assert "gpgconf --kill gpg-agent keyboxd" in err

    monkeypatch.setattr(devtool, "_find_gpg", lambda explicit: None)
    code, info = devtool.gpg_health()
    assert code == 2
    assert info["ok"] is False


def test_signature_policy_helpers_and_allowed_signers(tmp_path) -> None:
    raw_merge = (
        "tree abc\n"
        "parent a\n"
        "parent b\n"
        "author A <a@example.com> 1700000000 +0000\n"
        "committer B <b@example.com> 1700000000 +0000\n"
        "\nmerge\n"
    )
    assert devtool.commit_parent_count(raw_merge) == 2
    assert devtool.is_dependabot_commit(raw_merge) is False
    raw_dependabot = (
        "tree abc\n"
        "parent a\n"
        "author dependabot[bot] <49699333+dependabot[bot]@users.noreply.github.com> 1700000000 +0000\n"
        "committer GitHub <noreply@github.com> 1700000000 +0000\n"
        "\nbump\n"
    )
    assert devtool.is_dependabot_commit(raw_dependabot) is True
    author, committer = devtool.commit_identities(raw_merge)
    assert author == ("A", "a@example.com")
    assert committer == ("B", "b@example.com")

    maintainer = "A" * 40
    web_flow = "B" * 40
    unknown = "C" * 40
    assert devtool.evaluate_signer_policy(
        maintainer,
        allowed_signers={maintainer},
        is_merge=False,
        is_dependabot=False,
    ) == (True, "maintainer", None)
    ok, kind, error = devtool.evaluate_signer_policy(
        web_flow,
        allowed_signers={maintainer},
        web_flow=frozenset({web_flow}),
        is_merge=False,
        is_dependabot=False,
    )
    assert not ok and kind == "web-flow" and "合并提交" in error
    assert devtool.evaluate_signer_policy(
        web_flow,
        allowed_signers={maintainer},
        web_flow=frozenset({web_flow}),
        is_merge=True,
        is_dependabot=False,
    ) == (True, "web-flow", None)
    assert devtool.evaluate_signer_policy(
        web_flow,
        allowed_signers={maintainer},
        web_flow=frozenset({web_flow}),
        is_merge=False,
        is_dependabot=True,
    ) == (True, "web-flow", None)
    ok, kind, error = devtool.evaluate_signer_policy(
        unknown,
        allowed_signers={maintainer},
        web_flow=frozenset({web_flow}),
        is_merge=True,
        is_dependabot=False,
    )
    assert not ok and kind == "unknown" and "不在允许列表" in error

    assert (
        devtool.extract_validsig(
            f"[GNUPG:] GOODSIG 1234 User\n[GNUPG:] VALIDSIG {maintainer.lower()} 2026\n"
        )
        == maintainer
    )
    assert devtool.extract_validsig("[GNUPG:] GOODSIG 1234 User\n") is None

    valid = tmp_path / "signers.txt"
    valid.write_text(
        f"# comment\n\n{maintainer.lower()} Maintainer\n{web_flow}\n",
        encoding="utf-8",
    )
    assert devtool.load_allowed_signers(valid) == {maintainer, web_flow}
    bad = tmp_path / "bad-signers.txt"
    bad.write_text("not-a-fingerprint\n", encoding="utf-8")
    with pytest.raises(devtool.DevtoolError, match="格式无效"):
        devtool.load_allowed_signers(bad)
    empty = tmp_path / "empty-signers.txt"
    empty.write_text("# only comments\n", encoding="utf-8")
    with pytest.raises(devtool.DevtoolError, match="没有任何有效指纹"):
        devtool.load_allowed_signers(empty)
    with pytest.raises(devtool.DevtoolError, match="无法读取"):
        devtool.load_allowed_signers(tmp_path / "missing.txt")


def test_signed_commit_strict_policy_with_temp_gpg(
    tmp_path, monkeypatch, capsys
) -> None:
    gpg = devtool._find_gpg(None)
    if gpg is None:
        pytest.skip("gpg not available")
    git = devtool.resolve_git()
    home = tmp_path / "gnupg"
    home.mkdir()
    env = dict(os.environ, GNUPGHOME=str(home))

    def run(command, **kwargs):
        return subprocess.run(
            command,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            **kwargs,
        )

    try:
        generated = run(
            [
                gpg,
                "--batch",
                "--pinentry-mode",
                "loopback",
                "--passphrase",
                "",
                "--quick-generate-key",
                "QFS Test <qfs-test@example.com>",
                "ed25519",
                "sign",
                "0",
            ]
        )
        if generated.returncode != 0:
            pytest.skip("cannot generate temporary gpg key")
        listing = run(
            [
                gpg,
                "--batch",
                "--with-colons",
                "--list-keys",
                "qfs-test@example.com",
            ]
        )
        assert listing.returncode == 0
        fingerprint = next(
            line.split(":")[9]
            for line in listing.stdout.splitlines()
            if line.startswith("fpr:")
        )
        repo = _init_repo(tmp_path / "signed-repo")
        _git(repo, "config", "user.name", "QFS Test")
        _git(repo, "config", "user.email", "qfs-test@example.com")
        _git(repo, "config", "commit.gpgsign", "true")
        _git(repo, "config", "user.signingkey", fingerprint)
        _git(repo, "config", "gpg.program", gpg)
        for name, message in (("a.txt", "base"), ("b.txt", "second")):
            (repo / name).write_text(message + "\n", encoding="utf-8")
            run([git, "-C", str(repo), "add", name], check=True)
            committed = run(
                [git, "-C", str(repo), "commit", "-m", message]
            )
            assert committed.returncode == 0, committed.stderr
        base = _git(repo, "rev-parse", "HEAD~1").stdout.strip()

        allowed = tmp_path / "allowed.txt"
        allowed.write_text(fingerprint + "\n", encoding="utf-8")
        results = devtool.inspect_signatures(
            repo,
            base=base,
            mode="pr",
            crypto=True,
            allowed_signers_file=allowed,
            env={"GNUPGHOME": str(home)},
        )
        assert len(results) == 1
        item = results[0]
        assert item["signed"] is True
        assert item["crypto_ok"] is True
        assert item["policy_ok"] is True
        assert item["signer"] == "maintainer"
        assert item["fingerprint"] == fingerprint

        disallowed = tmp_path / "disallowed.txt"
        disallowed.write_text("0" * 40 + "\n", encoding="utf-8")
        results = devtool.inspect_signatures(
            repo,
            base=base,
            mode="pr",
            crypto=True,
            allowed_signers_file=disallowed,
            env={"GNUPGHOME": str(home)},
        )
        assert results[0]["crypto_ok"] is False
        assert results[0]["policy_ok"] is False
        assert "不在允许列表" in results[0]["error"]

        monkeypatch.setenv("GNUPGHOME", str(home))
        code = devtool.main(
            [
                "check-signatures",
                "--root",
                str(repo),
                "--crypto",
                "--mode",
                "pr",
                "--base",
                base,
                "--allowed-signers-file",
                str(allowed),
            ]
        )
        assert code == 0
        assert "签名有效" in capsys.readouterr().out
        code = devtool.main(
            [
                "check-signatures",
                "--root",
                str(repo),
                "--crypto",
                "--mode",
                "pr",
                "--base",
                base,
                "--allowed-signers-file",
                str(disallowed),
            ]
        )
        assert code == 1
    finally:
        run([gpg, "--homedir", str(home), "--kill", "gpg-agent"])
        shutil.rmtree(home, ignore_errors=True)


def test_strict_signature_mode_requires_flags(capsys) -> None:
    with pytest.raises(SystemExit) as excinfo:
        devtool.main(["check-signatures", "--mode", "pr"])
    assert excinfo.value.code == 2
    with pytest.raises(SystemExit) as excinfo:
        devtool.main(["check-signatures", "--allowed-signers-file", "x"])
    assert excinfo.value.code == 2
