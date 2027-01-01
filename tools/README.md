# qfs 维护工具集

本目录存放仓库维护、构建、发布与手工验收辅助脚本。约定：

- 与产品运行时解耦：优先仅用 Python 标准库；需要 `qfs` 内部逻辑时由脚本把 `src` 加入 `sys.path` 复用（如 `release.py` 复用 `qfs.versioning`/`qfs.release_docs`）。
- 不进入产品 i18n；帮助与输出为中文。
- 不自动提交、不自动推送、不绕过 GPG 签名；需要删除/覆盖的操作默认 dry-run，并要求显式确认参数。
- 不执行性能/磁盘压力基准；演示数据只用小文件。
- 全部工具由 `pytest` 覆盖，测试只使用 `tmp_path`，不写仓库或系统临时目录。

## 统一入口

保持直接运行脚本的既有方式不变，同时提供统一入口：

```bash
uv run python -m tools              # 列出全部工具
uv run python -m tools <工具> --help
uv run python tools/<脚本>.py [参数...]
uv run python -m tools <工具> [参数...]
```

| 子命令 | 脚本 | 别名 | 用途 |
| --- | --- | --- | --- |
| `build` | `tools/build.py` | — | 构建单文件版与普通目录版可执行产物 |
| `release` | `tools/release.py` | — | 版本/文档校验、发布准备、签名 tag、构建产物校验与校验和 |
| `demo` | `tools/make_demo_tree.py` | `make-demo-tree` | 生成/清理手工验收演示树 |
| `devtool` | `tools/devtool.py` | `dev` | 仓库维护：状态、分支、文本卫生、提交签名、GPG 健康检查 |

## 退出码约定

- `0`：成功 / 检查通过 / dry-run 完成。
- `1`：检查发现问题、操作失败或找不到必需的外部程序。
- `2`：参数错误或需要显式确认（如 `--prune` 缺少 `--yes`）。
- `130`：用户中断（Ctrl+C）。

## `tools/build.py`

通过 `uv` 在 `.workbuddy/build-venv` 创建隔离构建环境，并用 `UV_PROJECT_ENVIRONMENT` + `uv sync --frozen --no-dev --group build` 按 `uv.lock` 哈希安装项目与 `build` 依赖组（固定 `hatchling==1.33.0`、`pyinstaller==6.22.3`），构建并在隔离 PATH 下冒烟验证：

- 产物：`dist/single/qfs.exe`（单文件）、`dist/normal/qfs/qfs.exe` + `_internal/`（普通目录版）。
- 输出每项大小与 SHA-256；`dist/` 不提交。

常用参数：

| 参数 | 说明 |
| --- | --- |
| `--variant single\|normal\|all` | 构建哪一版（默认 `all`） |
| `--dist-dir DIR` / `--work-dir DIR` | 自定义产物/临时目录 |
| `--build-env DIR` | 自定义隔离构建环境目录（默认 `.workbuddy/build-venv`） |
| `--reuse-env` | 复用已有隔离构建环境 |
| `--no-clean` / `--keep-work` | 保留临时目录（失败时默认保留） |
| `--no-verify` | 跳过隔离环境的 `--version`/`--help` 冒烟 |
| `--uv PATH` | 指定 uv 可执行文件 |

## `tools/release.py`

不自动提交/推送/打包；只做本地校验与辅助。

```bash
python tools/release.py verify [--tag TAG] [--dist DIR]
python tools/release.py checksums --dist DIR [--write | --check]
python tools/release.py prepare TAG [--date YYYY-MM-DD]
python tools/release.py tag TAG
```

- `verify`：校验唯一版本源、`pyproject.toml` 动态版本、双语 CHANGELOG/发布说明、README 版本行与 SECURITY 受支持版本表；`--tag` 额外校验 annotated tag、GPG 签名、指向 HEAD 与干净工作树；`--dist DIR` 额外校验目录中 `qfs` wheel/sdist 的文件名与内嵌元数据版本。
- `checksums`：对 `--dist DIR` 内顶层普通文件计算 SHA-256（按路径排序输出）；`--write` 原子写入 `SHA256SUMS.txt`；`--check` 校验已有 `SHA256SUMS.txt`，拒绝额外文件、子目录、链接/重解析点、重复或非顶层清单条目、缺失/格式错误/哈希不匹配，以及非普通校验和文件。
- `prepare`：把双语 `[Unreleased]` 迁移为新版本节，并生成双语发布说明骨架（不覆盖已有文件）。
- `tag`：在前置条件满足时用 `git tag -s <tag> -m "qfs <tag>"` 创建签名 annotated tag，仅本地创建。

## `tools/make_demo_tree.py`

生成演示根下的 `src/` 与 `dst/`，并写入 `.qfs-demo-root.json` 标记。

```bash
python tools/make_demo_tree.py --root R:/qfs-pager-demo
python tools/make_demo_tree.py --root R:/qfs-wizard-demo --scenario wizard --seed 42
python tools/make_demo_tree.py --root R:/qfs-resume-demo --scenario resume
python tools/make_demo_tree.py --root R:/qfs-resume-demo --clean
```

| 场景 | 内容 |
| --- | --- |
| `pager`（默认） | 5 相同 / 10 新增 / 10 覆盖 / 12 目标端多余 / 18 文件-目录冲突；长嵌套路径适合翻页器与计划换行 |
| `wizard` | 3 相同 / 4 新增（含空文件）/ 3 覆盖 / 2 多余 / 1 冲突；另含 1 个源端空目录与 1 个目标端冲突目录 |
| `resume` | 5 个 256 KiB 新增文件（含超长文件名）+ 2 个 128 KiB 覆盖文件 + 1 个小文件；内容由 `shake_128(seed, label)` 确定性生成 |

- `--seed`：默认 `20261225`，同样种子生成完全相同的字节；写入标记文件。
- `--clean`：只清理带合法 `.qfs-demo-root.json` 标记、且内部不含符号链接/重解析点的演示根；缺失标记、标记不匹配或含链接一律拒绝，非空未标记目录不会被删除。
- 生成要求 `--root` 不存在或为空；不会生成哈希表，也不会生成大文件。

## `tools/devtool.py`

只读为主；唯一会修改仓库的是 `merged-branches --prune --yes`（仅 `git branch -d`，不强制删除）。

```bash
python tools/devtool.py status [--json]
python tools/devtool.py merged-branches [--base main] [--prune --yes]
python tools/devtool.py check-text [--path PATH ...] [--max-reports N]
python tools/devtool.py check-signatures [--base REV] [--limit N] [--crypto] [--mode pr|main --base REV --allowed-signers-file PATH]
python tools/devtool.py gpg-health [--gpg PATH] [--gpgconf PATH]
```

- `status`：当前分支、HEAD 与提交主题、工作树改动数、上游领先/落后、最近 tag、已合并/未合并到 HEAD 的本地分支；`--json` 便于脚本处理。
- `merged-branches`：列出已合并到 `--base`（默认 `main`）的其他本地分支；默认 dry-run，不删除任何分支。`--prune` 必须同时给 `--yes` 才执行 `git branch -d`，且跳过当前分支与基准分支。
- `check-text`：只读检查（不修改文件）。默认检查 `git ls-files` 跟踪的文件，可用 `--path` 只查指定文件/目录。规则：有效 UTF-8、无 BOM、无孤立 CR、不混合 CRLF/LF、无尾随空白、非空文件以换行结尾；二进制（前 8 KiB 含 NUL）跳过。发现问题返回 `1` 并列出文件与原因。
- `check-signatures`：通过 `git cat-file commit` 读取提交对象头部判断是否存在 `gpgsig`/`gpgsig-sha256` 头（避免 `git log --format=%G?` 在部分 GnuPG 环境下挂起）；`--base REV` 只检查 `REV..HEAD`；`--crypto` 额外对带签名提交运行 `git verify-commit --raw` 并解析 `VALIDSIG` 指纹。严格模式（`--mode pr|main --base REV --allowed-signers-file PATH`，需同时 `--crypto`）要求维护者指纹命中 allowlist；GitHub web-flow 硬编码指纹（旧 `5DE3…EB23` 与当前 `9684…2194`）仅允许用于合并提交（≥2 parents）或 Dependabot 提交；allowlist 缺失/为空/格式错误或指纹不符均返回 `1`。`main` 模式确保 HEAD 被覆盖。
- `gpg-health`：检查 `gpg --version` 与 `gpgconf --check-programs`；默认自动查找 `gpg`（含 Windows 常见安装路径）与同目录 `gpgconf`。失败时给出恢复提示：`gpgconf --kill gpg-agent keyboxd` 后重试。

## 测试

工具测试位于 `tests/`：`test_build_tool.py`、`test_release_tool.py`、`test_demo_tree.py`、`test_devtool.py`、`test_tools_entry.py`。测试使用 `tmp_path`、临时 Git 仓库（不依赖真实 GPG 私钥、不提交到真实仓库）与 `monkeypatch`；完整测试需显式指定测试目录：

```bash
env -u PYTHONPATH .venv/Scripts/python.exe -m pytest --basetemp=R:\qfs-test-tmp -p no:cacheprovider
```
