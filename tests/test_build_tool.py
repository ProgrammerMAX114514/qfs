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

from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import build as build_tool


class FakeRunner:
    def __init__(self, *, fail_variant: str | None = None) -> None:
        self.calls: list[tuple[list[str], dict]] = []
        self.fail_variant = fail_variant

    def __call__(self, command: list[str], **kwargs):
        self.calls.append((list(command), kwargs))
        executable = command[0]
        if executable.endswith(("uv.exe", "uv")):
            if len(command) > 2 and command[1] == "venv":
                env_dir = Path(command[2])
                python = build_tool.venv_python_path(env_dir)
                python.parent.mkdir(parents=True, exist_ok=True)
                python.write_bytes(b"fake")
                (env_dir / "pyvenv.cfg").write_text("fake\n", encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "-m" in command and "PyInstaller" in command:
            variant = (
                build_tool.VARIANT_SINGLE
                if "--onefile" in command
                else build_tool.VARIANT_NORMAL
            )
            if self.fail_variant == variant:
                return SimpleNamespace(returncode=1, stdout="", stderr="boom")
            dist_index = command.index("--distpath")
            dist_target = Path(command[dist_index + 1])
            exe_name = build_tool.executable_name()
            if variant == build_tool.VARIANT_SINGLE:
                dist_target.mkdir(parents=True, exist_ok=True)
                (dist_target / exe_name).write_bytes(b"MZ-single")
            else:
                target_dir = dist_target / build_tool.APP_NAME
                target_dir.mkdir(parents=True, exist_ok=True)
                (target_dir / exe_name).write_bytes(b"MZ-normal")
                (target_dir / "_internal").mkdir(exist_ok=True)
                (target_dir / "_internal" / "payload.bin").write_bytes(b"x" * 16)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "--version" in command:
            return SimpleNamespace(
                returncode=0, stdout=f"{build_tool.APP_NAME} 0.1.0\n", stderr=""
            )
        if "--help" in command:
            return SimpleNamespace(
                returncode=0, stdout="Usage: qfs ...\n", stderr=""
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def test_build_paths_variants_and_pyinstaller_commands(tmp_path) -> None:
    windows = build_tool.build_paths(tmp_path / "dist", platform_name="nt")
    assert windows.single == tmp_path / "dist" / "single" / "qfs.exe"
    assert (
        windows.normal_executable
        == tmp_path / "dist" / "normal" / "qfs" / "qfs.exe"
    )
    posix = build_tool.build_paths(tmp_path / "dist", platform_name="posix")
    assert posix.single == tmp_path / "dist" / "single" / "qfs"
    assert (
        posix.normal_executable
        == tmp_path / "dist" / "normal" / "qfs" / "qfs"
    )

    assert build_tool.selected_variants("all") == ("single", "normal")
    assert build_tool.selected_variants("single") == ("single",)
    assert build_tool.selected_variants("normal") == ("normal",)
    with pytest.raises(build_tool.BuildError):
        build_tool.selected_variants("bogus")

    command = build_tool.pyinstaller_command(
        "py",
        entry_point="entry.py",
        variant="single",
        dist_dir=tmp_path / "dist",
        work_dir=tmp_path / "work",
    )
    assert "--onefile" in command and "--onedir" not in command
    assert command[command.index("--distpath") + 1] == str(
        tmp_path / "dist" / "single"
    )
    assert command[-1] == "entry.py"
    normal = build_tool.pyinstaller_command(
        "py",
        entry_point="entry.py",
        variant="normal",
        dist_dir=tmp_path / "dist",
        work_dir=tmp_path / "work",
    )
    assert "--onedir" in normal
    assert normal[normal.index("--workpath") + 1] == str(
        tmp_path / "work" / "normal"
    )

    dist = tmp_path / "dist"
    (dist / "single").mkdir(parents=True)
    (dist / "single" / "old.bin").write_bytes(b"x")
    (dist / "normal").mkdir()
    (dist / "other").mkdir()
    (dist / "other" / "keep.txt").write_bytes(b"keep")
    build_tool.clean_outputs(dist, ("single",))
    assert not (dist / "single").exists()
    assert (dist / "normal").exists()
    assert (dist / "other" / "keep.txt").exists()
    build_tool.clean_outputs(dist, ("single", "normal"))
    assert not (dist / "normal").exists()
    assert (dist / "other").exists()


def test_verify_artifact_uses_python_free_environment(tmp_path) -> None:
    exe = tmp_path / "qfs.exe"
    exe.write_bytes(b"fake")
    runner = FakeRunner()
    build_tool.verify_artifact(exe, runner)
    assert len(runner.calls) == 2
    for command, kwargs in runner.calls:
        assert command[0] == str(exe)
        env = kwargs["env"]
        assert "PYTHONPATH" not in env
        assert "PYTHONHOME" not in env
        assert all("python" not in value.lower() for value in env.values())

    class FailingRunner:
        def __call__(self, command, **kwargs):
            return SimpleNamespace(returncode=1, stdout="", stderr="bad")

    with pytest.raises(build_tool.BuildError):
        build_tool.verify_artifact(exe, FailingRunner())

    class BadOutputRunner(FakeRunner):
        def __call__(self, command, **kwargs):
            return SimpleNamespace(returncode=0, stdout="wrong\n", stderr="")

    with pytest.raises(build_tool.BuildError):
        build_tool.verify_artifact(exe, BadOutputRunner())


def test_build_artifacts_both_variants_isolated_and_cleaned(tmp_path) -> None:
    uv = tmp_path / "uv.exe"
    uv.write_bytes(b"fake")
    runner = FakeRunner()
    dist = tmp_path / "dist"
    work = tmp_path / "work"
    env_dir = tmp_path / "build-env"
    paths = build_tool.build_artifacts(
        variant="all",
        dist_dir=dist,
        work_dir=work,
        build_env=env_dir,
        uv_exe=uv,
        runner=runner,
    )
    assert paths.single.is_file()
    assert paths.normal_executable.is_file()
    assert (paths.normal_dir / "_internal" / "payload.bin").is_file()
    assert not work.exists()
    assert not env_dir.exists()

    commands = [command for command, _kwargs in runner.calls]
    venv_calls = [c for c in commands if Path(c[0]).name == uv.name]
    assert any(c[1] == "venv" for c in venv_calls)
    sync_calls = [c for c in venv_calls if c[1] == "sync"]
    assert len(sync_calls) == 1
    sync_command = sync_calls[0]
    assert "--frozen" in sync_command
    assert "--no-dev" in sync_command
    assert "--group" in sync_command
    assert sync_command[sync_command.index("--group") + 1] == "build"
    assert not any(c[1] == "pip" for c in venv_calls)
    sync_kwargs = next(
        kwargs
        for command, kwargs in runner.calls
        if command[0].endswith(("uv.exe", "uv"))
        and len(command) > 1
        and command[1] == "sync"
    )
    assert sync_kwargs["env"]["UV_PROJECT_ENVIRONMENT"] == str(
        env_dir.resolve()
    )
    pyinstaller_calls = [
        c for c in commands if "-m" in c and "PyInstaller" in c
    ]
    assert len(pyinstaller_calls) == 2
    assert any("--onefile" in c for c in pyinstaller_calls)
    assert any("--onedir" in c for c in pyinstaller_calls)
    smoke_calls = [
        c
        for c in commands
        if str(c[0]).startswith(str(dist))
    ]
    assert len(smoke_calls) == 4
    assert sum("--version" in c for c in smoke_calls) == 2
    assert sum("--help" in c for c in smoke_calls) == 2


def test_build_artifacts_failure_retains_temporary_dirs(tmp_path) -> None:
    uv = tmp_path / "uv.exe"
    uv.write_bytes(b"fake")
    dist = tmp_path / "dist"
    work = tmp_path / "work"
    env_dir = tmp_path / "build-env"
    runner = FakeRunner(fail_variant="normal")
    with pytest.raises(build_tool.BuildError):
        build_tool.build_artifacts(
            variant="all",
            dist_dir=dist,
            work_dir=work,
            build_env=env_dir,
            uv_exe=uv,
            runner=runner,
            verify=False,
        )
    assert work.exists()
    assert env_dir.exists()
    assert (env_dir / build_tool.ENV_MARKER).is_file()


def test_build_artifacts_rejects_foreign_env_and_unsafe_paths(tmp_path) -> None:
    uv = tmp_path / "uv.exe"
    uv.write_bytes(b"fake")
    foreign = tmp_path / "foreign-env"
    foreign.mkdir()
    (foreign / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")
    with pytest.raises(build_tool.BuildError, match="不是由本脚本创建"):
        build_tool.build_artifacts(
            dist_dir=tmp_path / "dist",
            work_dir=tmp_path / "work",
            build_env=foreign,
            uv_exe=uv,
            runner=FakeRunner(),
            verify=False,
        )
    assert foreign.exists()
    with pytest.raises(build_tool.BuildError, match="路径不安全"):
        build_tool.build_artifacts(
            dist_dir=build_tool.REPO_ROOT,
            uv_exe=uv,
            runner=FakeRunner(),
            verify=False,
        )


def test_build_cli_parser_defaults_and_variant_errors(tmp_path) -> None:
    parser = build_tool.build_parser()
    args = parser.parse_args([])
    assert args.variant == "all"
    assert args.dist_dir == build_tool.DEFAULT_DIST_DIR
    assert args.reuse_env is False
    assert args.no_verify is False
    args = parser.parse_args(
        ["--variant", "single", "--reuse-env", "--no-verify"]
    )
    assert args.variant == "single" and args.reuse_env and args.no_verify
    with pytest.raises(SystemExit):
        parser.parse_args(["--variant", "invalid"])
    assert build_tool.executable_name("nt") == "qfs.exe"
    assert build_tool.executable_name("posix") == "qfs"
