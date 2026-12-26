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
import subprocess
import sys
from pathlib import Path

from tools import __main__ as tools_entry

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_tools_entry_help_and_unknown(capsys) -> None:
    assert tools_entry.main(["--help"]) == 0
    out = capsys.readouterr().out
    assert "python -m tools" in out
    for name in ("build", "release", "demo", "devtool"):
        assert name in out

    assert tools_entry.main([]) == 0
    assert "可用工具" in capsys.readouterr().out

    assert tools_entry.main(["nope"]) == 2
    captured = capsys.readouterr()
    assert "未知工具" in captured.err


def test_tools_entry_dispatches_to_tools(tmp_path, capsys) -> None:
    root = tmp_path / "demo-root"
    code = tools_entry.main(
        ["demo", "--root", str(root), "--scenario", "wizard"]
    )
    assert code == 0
    assert "场景 wizard" in capsys.readouterr().out
    assert (root / "src").is_dir()

    code = tools_entry.main(
        ["make-demo-tree", "--root", str(root), "--clean"]
    )
    assert code == 0
    assert not root.exists()
    capsys.readouterr()

    code = tools_entry.main(
        ["release", "verify", "--root", str(REPO_ROOT)]
    )
    assert code == 0
    assert "校验通过" in capsys.readouterr().out

    code = tools_entry.main(
        ["devtool", "status", "--root", str(REPO_ROOT), "--json"]
    )
    assert code == 0
    data = json.loads(capsys.readouterr().out)
    assert "branch" in data and "dirty_count" in data

    assert tools_entry.main(["build", "--help"]) == 0
    assert "build" in capsys.readouterr().out.lower()
    assert tools_entry.main(["devtool", "--help"]) == 0
    assert "status" in capsys.readouterr().out


def test_tool_scripts_and_module_entry_smoke() -> None:
    for command in (
        [sys.executable, "-m", "tools", "--help"],
        [sys.executable, "-m", "tools", "release", "--help"],
        [sys.executable, "tools/make_demo_tree.py", "--help"],
        [sys.executable, "tools/devtool.py", "--help"],
    ):
        proc = subprocess.run(
            command,
            cwd=str(REPO_ROOT),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        assert proc.returncode == 0, (command, proc.stderr)
