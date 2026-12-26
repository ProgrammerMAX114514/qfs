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

from tools import make_demo_tree as demo


def _file_bytes(root):
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_pager_scenario_matches_documented_counts(tmp_path) -> None:
    root = tmp_path / "pager"
    counts = demo.make_demo_tree(root)
    assert counts["scenario"] == "pager"
    assert counts["seed"] == demo.DEFAULT_SEED
    assert counts["src_files"] == 43
    assert counts["dst_files"] == 45
    marker = json.loads(
        (root / demo.MARKER_NAME).read_text(encoding="utf-8")
    )
    assert marker == {
        "marker": demo.MARKER_VALUE,
        "version": demo.MARKER_VERSION,
        "scenario": "pager",
        "seed": demo.DEFAULT_SEED,
    }
    assert (root / "src" / "common" / "identical_file_00.txt").is_file()
    assert (root / "dst" / "long_pager_section_conflict" / "nested_level_two_directory_segment_00" / "nested_level_three_directory_segment_00" / "nested_level_four_directory_segment_00" / "very_long_file_name_for_pager_wrapping_demo_conflict_00.txt" / "old.txt").is_file()


def test_wizard_scenario_structure(tmp_path) -> None:
    root = tmp_path / "wizard"
    counts = demo.make_demo_tree(root, scenario="wizard", seed=42)
    assert counts["scenario"] == "wizard"
    assert counts["src_files"] == 11
    assert counts["dst_files"] == 9
    assert (root / "src" / "docs" / "guide" / "empty.txt").read_bytes() == b""
    assert (root / "src" / "assets" / "empty_dir").is_dir()
    assert (root / "src" / "conflict" / "leaf.txt").is_file()
    assert (root / "dst" / "conflict" / "leaf.txt" / "child.txt").is_file()
    marker = json.loads(
        (root / demo.MARKER_NAME).read_text(encoding="utf-8")
    )
    assert marker["scenario"] == "wizard"
    assert marker["seed"] == 42


def test_resume_scenario_is_seeded_and_small(tmp_path) -> None:
    first = tmp_path / "resume-a"
    second = tmp_path / "resume-b"
    other = tmp_path / "resume-c"
    demo.make_demo_tree(first, scenario="resume", seed=7)
    demo.make_demo_tree(second, scenario="resume", seed=7)
    demo.make_demo_tree(other, scenario="resume", seed=8)

    assert _file_bytes(first / "src") == _file_bytes(second / "src")
    assert _file_bytes(first / "dst") == _file_bytes(second / "dst")
    assert _file_bytes(first / "src") != _file_bytes(other / "src")

    total = sum(
        path.stat().st_size
        for path in (first / "src").rglob("*")
        if path.is_file()
    )
    assert total < 3 * 1024 * 1024
    long_names = [
        path.name
        for path in (first / "src" / "resume").iterdir()
        if "fixed_width_dashboard_column" in path.name
    ]
    assert len(long_names) == 5
    payload = next(
        path
        for path in (first / "src" / "resume").iterdir()
        if "fixed_width_dashboard_column" in path.name
    )
    assert payload.stat().st_size == 256 * 1024
    replaced = first / "src" / "resume" / "replaced_00.bin"
    assert replaced.stat().st_size == 128 * 1024


def test_clean_requires_marker_and_keeps_other_data(tmp_path, capsys) -> None:
    missing = tmp_path / "missing"
    code = demo.main(["--root", str(missing), "--clean"])
    assert code == 0
    assert "无需清理" in capsys.readouterr().out

    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "keep.txt").write_text("keep", encoding="utf-8")
    code = demo.main(["--root", str(plain), "--clean"])
    assert code == 1
    assert "拒绝清理" in capsys.readouterr().err
    assert (plain / "keep.txt").is_file()

    root = tmp_path / "demo"
    demo.make_demo_tree(root, scenario="wizard", seed=1)
    marker_path = root / demo.MARKER_NAME
    original_marker = marker_path.read_text(encoding="utf-8")
    marker_path.write_text(
        json.dumps({"marker": "other-tool", "version": 1}), encoding="utf-8"
    )
    code = demo.main(["--root", str(root), "--clean"])
    assert code == 1
    assert "不匹配" in capsys.readouterr().err
    assert (root / "src").is_dir()

    marker_path.write_text(original_marker, encoding="utf-8")
    code = demo.main(["--root", str(root), "--clean"])
    assert code == 0
    assert "已清理带标记的演示根" in capsys.readouterr().out
    assert not root.exists()


def test_generation_refuses_non_empty_root(tmp_path, capsys) -> None:
    root = tmp_path / "occupied"
    root.mkdir()
    (root / "existing.txt").write_text("data", encoding="utf-8")
    code = demo.main(["--root", str(root)])
    assert code == 1
    assert "非空" in capsys.readouterr().err
    assert (root / "existing.txt").is_file()

    good = tmp_path / "fresh"
    code = demo.main(
        ["--root", str(good), "--scenario", "resume", "--seed", "123"]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "场景 resume" in out
    assert "种子 123" in out
    assert "--clean" in out
    assert (good / "src" / "resume" / "small.txt").is_file()


def test_unknown_scenario_rejected(tmp_path) -> None:
    with pytest.raises(demo.DemoTreeError):
        demo.make_demo_tree(tmp_path / "bad", scenario="unknown")
