#!/usr/bin/env python3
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

"""Build standalone qfs executables (single-file and normal onedir).

The build always runs in an isolated virtual environment managed by ``uv``.
Dependencies are installed with ``uv sync --frozen --no-dev --group build``
against the committed lockfile (with hash verification) via
``UV_PROJECT_ENVIRONMENT``; the project ``.venv`` is never modified.

Outputs (default ``dist``)::

    dist/single/qfs.exe                 single-file executable
    dist/normal/qfs/qfs.exe             normal (onedir) executable
    dist/normal/qfs/_internal/...       normal runtime payload

Both artifacts bundle Python and every Python dependency, so the target
machine only needs the operating system runtime.  The script verifies both
artifacts with Python removed from PATH/environment before reporting success.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

APP_NAME = "qfs"
REPO_ROOT = Path(__file__).resolve().parent.parent
ENTRY_POINT = REPO_ROOT / "src" / "qfs" / "__main__.py"
DEFAULT_DIST_DIR = REPO_ROOT / "dist"
DEFAULT_WORK_DIR = REPO_ROOT / ".workbuddy" / "build-work"
DEFAULT_BUILD_ENV = REPO_ROOT / ".workbuddy" / "build-venv"
ENV_MARKER = ".qfs-build-env"
VARIANT_SINGLE = "single"
VARIANT_NORMAL = "normal"
VARIANT_ALL = "all"
ALL_VARIANTS = (VARIANT_SINGLE, VARIANT_NORMAL)
BUILD_GROUP = "build"

Runner = Callable[..., Any]


class BuildError(RuntimeError):
    """Build workflow failed with a user-facing explanation."""


@dataclass(frozen=True, slots=True)
class BuildPaths:
    single: Path
    normal_dir: Path
    normal_executable: Path


def executable_name(platform_name: str | None = None) -> str:
    if (platform_name or os.name) == "nt":
        return f"{APP_NAME}.exe"
    return APP_NAME


def build_paths(
    dist_dir: Path | str, *, platform_name: str | None = None
) -> BuildPaths:
    base = Path(dist_dir)
    exe = executable_name(platform_name)
    return BuildPaths(
        single=base / "single" / exe,
        normal_dir=base / "normal" / APP_NAME,
        normal_executable=base / "normal" / APP_NAME / exe,
    )


def selected_variants(variant: str) -> tuple[str, ...]:
    if variant == VARIANT_ALL:
        return ALL_VARIANTS
    if variant in ALL_VARIANTS:
        return (variant,)
    raise BuildError(f"未知构建变体：{variant}")


def venv_python_path(
    build_env: Path, *, platform_name: str | None = None
) -> Path:
    if (platform_name or os.name) == "nt":
        return Path(build_env) / "Scripts" / "python.exe"
    return Path(build_env) / "bin" / "python"


def pyinstaller_command(
    python_executable: Path | str,
    *,
    entry_point: Path | str,
    variant: str,
    dist_dir: Path | str,
    work_dir: Path | str,
) -> list[str]:
    if variant not in ALL_VARIANTS:
        raise BuildError(f"未知构建变体：{variant}")
    if variant == VARIANT_SINGLE:
        mode = "--onefile"
        dist_target = Path(dist_dir) / "single"
    else:
        mode = "--onedir"
        dist_target = Path(dist_dir) / "normal"
    variant_work = Path(work_dir) / variant
    return [
        str(python_executable),
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        mode,
        "--console",
        "--name",
        APP_NAME,
        "--distpath",
        str(dist_target),
        "--workpath",
        str(variant_work),
        "--specpath",
        str(variant_work),
        str(entry_point),
    ]


def _remove_path(path: Path) -> None:
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.exists():
            shutil.rmtree(path)
    except OSError as exc:
        raise BuildError(f"无法清理路径 {path}：{exc}") from exc


def clean_outputs(dist_dir: Path | str, variants: Sequence[str]) -> None:
    """Remove only the selected build output directories."""
    base = Path(dist_dir)
    for variant in variants:
        if variant not in ALL_VARIANTS:
            raise BuildError(f"未知构建变体：{variant}")
        _remove_path(base / variant)


def _guard_mutable_path(path: Path, *, label: str) -> Path:
    resolved = Path(path).expanduser().resolve()
    protected = {
        Path(resolved.anchor),
        Path.home().resolve(),
        Path.cwd().resolve(),
        REPO_ROOT.resolve(),
    }
    if resolved in protected or any(
        item.is_relative_to(resolved) for item in protected
    ):
        raise BuildError(f"{label} 路径不安全：{resolved}")
    return resolved


def find_uv(explicit: str | os.PathLike[str] | None = None) -> Path:
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(Path(explicit))
    env_value = os.environ.get("UV")
    if env_value:
        candidates.append(Path(env_value))
    which = shutil.which("uv")
    if which:
        candidates.append(Path(which))
    exe_dir = Path(sys.executable).resolve().parent
    candidates.extend(
        [
            exe_dir / ("uv.exe" if os.name == "nt" else "uv"),
            REPO_ROOT
            / ".venv"
            / ("Scripts/uv.exe" if os.name == "nt" else "bin/uv"),
        ]
    )
    seen: set[Path] = set()
    for candidate in candidates:
        try:
            resolved = candidate.expanduser().resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        if resolved.is_file():
            return resolved
    raise BuildError(
        "找不到 uv；请安装 uv、让 uv 位于 PATH，或使用 --uv 指定可执行文件路径。"
    )


def _base_python_executable() -> Path:
    candidate = Path(getattr(sys, "_base_executable", sys.executable))
    if not candidate.is_file():
        candidate = Path(sys.executable)
    return candidate


def _clean_tool_env() -> dict[str, str]:
    env = dict(os.environ)
    for name in (
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "VIRTUAL_ENV",
        "CONDA_PREFIX",
        "QFS_TEST_DIR",
        "QFS_TEST_TMP",
        "QFS_AGENT_STATE_DIR",
        "QFS_CLIENT_STATE_DIR",
        "QFS_WIZARD_STATE_DIR",
        "QFS_SNAPSHOT_STORE_DIR",
    ):
        env.pop(name, None)
    return env


def clean_smoke_env() -> dict[str, str]:
    """Environment with Python and qfs variables removed, for artifact checks."""
    if os.name == "nt":
        system_root = os.environ.get("SystemRoot") or r"C:\Windows"
        env = {
            "SystemRoot": system_root,
            "WINDIR": os.environ.get("WINDIR") or system_root,
            "PATH": f"{system_root}\\System32;{system_root}",
        }
        for name in ("TEMP", "TMP"):
            value = os.environ.get(name)
            if value:
                env[name] = value
        return env
    env = {"PATH": "/usr/bin:/bin"}
    for name in ("HOME", "TMPDIR"):
        value = os.environ.get(name)
        if value:
            env[name] = value
    return env


def _format_command(command: Sequence[object]) -> str:
    return " ".join(shlex.quote(str(part)) for part in command)


def _run_checked(
    runner: Runner,
    command: Sequence[object],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    capture: bool = False,
) -> Any:
    args = [str(part) for part in command]
    print("+ " + _format_command(args), flush=True)
    try:
        if capture:
            result = runner(
                args,
                cwd=str(cwd),
                env=env,
                capture_output=True,
                text=True,
            )
        else:
            result = runner(args, cwd=str(cwd), env=env)
    except OSError as exc:
        raise BuildError(f"无法执行命令 {args[0]}：{exc}") from exc
    returncode = getattr(result, "returncode", 0)
    if returncode != 0:
        stderr = ""
        if capture:
            stderr = (getattr(result, "stderr", "") or "").strip()
        detail = f"：{stderr}" if stderr else ""
        raise BuildError(
            f"命令失败（退出码 {returncode}）：{_format_command(args)}{detail}"
        )
    return result


def verify_artifact(exe: Path, runner: Runner = subprocess.run) -> None:
    """Run the executable without Python environment and check basic output."""
    if not exe.is_file():
        raise BuildError(f"缺少构建产物：{exe}")
    env = clean_smoke_env()
    version = _run_checked(
        runner,
        [exe, "--version"],
        cwd=exe.parent,
        env=env,
        capture=True,
    )
    version_text = (getattr(version, "stdout", "") or "").strip()
    if not version_text.startswith(f"{APP_NAME} "):
        raise BuildError(
            f"产物版本输出异常：{version_text!r}（产物：{exe}）"
        )
    help_result = _run_checked(
        runner,
        [exe, "--lang", "en_US", "--color", "never", "--help"],
        cwd=exe.parent,
        env=env,
        capture=True,
    )
    help_text = getattr(help_result, "stdout", "") or ""
    if "Usage:" not in help_text:
        raise BuildError(f"产物帮助输出异常（产物：{exe}）")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def directory_size(path: Path) -> int:
    total = 0
    for child in path.rglob("*"):
        try:
            if child.is_file():
                total += child.stat().st_size
        except OSError:
            continue
    return total


def _prepare_build_environment(
    *,
    uv: Path,
    build_env: Path,
    reuse_env: bool,
    repo_root: Path,
    runner: Runner,
) -> Path:
    marker = build_env / ENV_MARKER
    if build_env.exists():
        if not build_env.is_dir() or not (build_env / "pyvenv.cfg").is_file():
            raise BuildError(f"构建环境路径不是虚拟环境目录：{build_env}")
        if not marker.is_file():
            raise BuildError(
                f"构建环境不是由本脚本创建，拒绝覆盖或清理：{build_env}"
            )
        if not reuse_env:
            _remove_path(build_env)
    if not build_env.exists():
        _run_checked(
            runner,
            [
                uv,
                "venv",
                build_env,
                "--python",
                _base_python_executable(),
                "--clear",
            ],
            cwd=repo_root,
            env=_clean_tool_env(),
        )
        try:
            marker.write_text("qfs isolated build environment\n", encoding="utf-8")
        except OSError as exc:
            raise BuildError(f"无法写入构建环境标记：{exc}") from exc
    venv_python = venv_python_path(build_env)
    if not venv_python.is_file():
        raise BuildError(f"构建环境缺少 Python 解释器：{venv_python}")
    sync_env = _clean_tool_env()
    sync_env["UV_PROJECT_ENVIRONMENT"] = str(build_env.resolve())
    _run_checked(
        runner,
        [
            uv,
            "sync",
            "--frozen",
            "--no-dev",
            "--group",
            BUILD_GROUP,
        ],
        cwd=repo_root,
        env=sync_env,
    )
    return venv_python


def build_artifacts(
    *,
    variant: str = VARIANT_ALL,
    dist_dir: Path | str | None = None,
    work_dir: Path | str | None = None,
    build_env: Path | str | None = None,
    reuse_env: bool = False,
    no_clean: bool = False,
    keep_work: bool = False,
    verify: bool = True,
    uv_exe: str | os.PathLike[str] | None = None,
    runner: Runner = subprocess.run,
    platform_name: str | None = None,
    repo_root: Path = REPO_ROOT,
    entry_point: Path = ENTRY_POINT,
) -> BuildPaths:
    variants = selected_variants(variant)
    dist_path = _guard_mutable_path(
        Path(dist_dir) if dist_dir is not None else repo_root / "dist",
        label="产物输出目录",
    )
    work_path = _guard_mutable_path(
        Path(work_dir) if work_dir is not None else repo_root / ".workbuddy" / "build-work",
        label="构建工作目录",
    )
    env_path = _guard_mutable_path(
        Path(build_env) if build_env is not None else repo_root / ".workbuddy" / "build-venv",
        label="构建环境目录",
    )
    uv = find_uv(uv_exe)
    if not no_clean:
        clean_outputs(dist_path, variants)
    paths = build_paths(dist_path, platform_name=platform_name)
    success = False
    venv_python: Path | None = None
    try:
        venv_python = _prepare_build_environment(
            uv=uv,
            build_env=env_path,
            reuse_env=reuse_env,
            repo_root=repo_root,
            runner=runner,
        )
        for item in variants:
            variant_work = work_path / item
            if variant_work.exists():
                _remove_path(variant_work)
            variant_work.mkdir(parents=True, exist_ok=True)
            _run_checked(
                runner,
                pyinstaller_command(
                    venv_python,
                    entry_point=entry_point,
                    variant=item,
                    dist_dir=dist_path,
                    work_dir=work_path,
                ),
                cwd=repo_root,
                env=_clean_tool_env(),
            )
            expected = (
                paths.single
                if item == VARIANT_SINGLE
                else paths.normal_executable
            )
            if not expected.is_file():
                raise BuildError(f"构建未生成预期产物：{expected}")
        if verify:
            for item in variants:
                artifact = (
                    paths.single
                    if item == VARIANT_SINGLE
                    else paths.normal_executable
                )
                verify_artifact(artifact, runner)
        success = True
    finally:
        if success:
            if not keep_work and work_path.exists():
                _remove_path(work_path)
            if not reuse_env and env_path.exists():
                _remove_path(env_path)
        else:
            retained = [p for p in (work_path, env_path) if p.exists()]
            if retained:
                print(
                    "构建失败，临时目录已保留用于排查："
                    + "、".join(str(p) for p in retained),
                    file=sys.stderr,
                )
    return paths


def _print_artifact_summary(paths: BuildPaths, variants: Sequence[str]) -> None:
    print("构建产物：")
    for item in variants:
        if item == VARIANT_SINGLE:
            exe = paths.single
            print(f"  单文件版：{exe}")
            print(f"    大小：{exe.stat().st_size} 字节")
            print(f"    SHA-256：{sha256_file(exe)}")
        else:
            exe = paths.normal_executable
            print(f"  普通版：{exe}")
            print(f"    目录：{paths.normal_dir}")
            print(f"    EXE 大小：{exe.stat().st_size} 字节")
            print(f"    目录总大小：{directory_size(paths.normal_dir)} 字节")
            print(f"    EXE SHA-256：{sha256_file(exe)}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "在隔离虚拟环境中使用 PyInstaller 构建免 Python 的 qfs 可执行产物，"
            "默认同时生成单文件版和普通目录版。"
        )
    )
    parser.add_argument(
        "--variant",
        choices=(VARIANT_ALL, VARIANT_SINGLE, VARIANT_NORMAL),
        default=VARIANT_ALL,
        help="构建变体：all 同时构建两种，single 单文件版，normal 普通目录版",
    )
    parser.add_argument(
        "--dist-dir",
        type=Path,
        default=DEFAULT_DIST_DIR,
        metavar="DIR",
        help="产物输出根目录（默认 dist）",
    )
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=DEFAULT_WORK_DIR,
        metavar="DIR",
        help="PyInstaller 临时工作目录（默认 .workbuddy/build-work）",
    )
    parser.add_argument(
        "--build-env",
        type=Path,
        default=DEFAULT_BUILD_ENV,
        metavar="DIR",
        help="隔离构建虚拟环境目录（默认 .workbuddy/build-venv）",
    )
    parser.add_argument(
        "--reuse-env",
        action="store_true",
        help="复用已有构建环境并在构建后保留（默认每次新建并在成功后删除）",
    )
    parser.add_argument(
        "--no-clean",
        action="store_true",
        help="构建前不清理对应的已有产物目录",
    )
    parser.add_argument(
        "--keep-work",
        action="store_true",
        help="成功后保留 PyInstaller 工作目录",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="跳过产物的隔离环境版本/帮助冒烟验证",
    )
    parser.add_argument(
        "--uv",
        default=None,
        metavar="PATH",
        help="指定 uv 可执行文件路径（默认从 UV 环境变量、PATH 或项目 .venv 查找）",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        paths = build_artifacts(
            variant=args.variant,
            dist_dir=args.dist_dir,
            work_dir=args.work_dir,
            build_env=args.build_env,
            reuse_env=args.reuse_env,
            no_clean=args.no_clean,
            keep_work=args.keep_work,
            verify=not args.no_verify,
            uv_exe=args.uv,
        )
    except BuildError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("已中断构建。", file=sys.stderr)
        return 130
    _print_artifact_summary(paths, selected_variants(args.variant))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
