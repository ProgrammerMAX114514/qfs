# qfs（QuickFileSync）

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
[![CI](https://github.com/ProgrammerMAX114514/qfs/actions/workflows/ci.yml/badge.svg)](https://github.com/ProgrammerMAX114514/qfs/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/ProgrammerMAX114514/qfs?include_prereleases&sort=semver)](https://github.com/ProgrammerMAX114514/qfs/releases)

[English](README.md) | 简体中文

基于 BLAKE3 内容摘要的快速增量文件同步工具。以 `src` 为准，只传输缺失或内容不同的文件；默认只新增和覆盖，不删除目标端多余文件。支持本地路径同步，以及通过 qfs 代理进行的跨设备加密同步（两端各自本地哈希，经单条 TLS 1.3 连接流式推送差异文件，支持远端删除、隔离、断点续传与 32 MiB 检查点）。

项目采用 **Apache License 2.0**，全文见 [LICENSE](LICENSE)；版权、AI 辅助生成声明与数据安全提示见 [NOTICE](NOTICE)。

当前版本：**0.1.0-beta.3**（标准版本号 `0.1.0b3`，`qfs --version` 输出 `qfs 0.1.0b3`，Git 仓库内附加短哈希与脏状态）。

## 环境与安装

- 使用项目自带的 `.venv`（Python 3.15）和 `uv`，不污染系统 Python。
- 运行依赖：`blake3`、`pathspec`、`rich`、`textual`、`cryptography`、`spake2`；测试依赖：`pytest` 与 `ruff==0.17.8`；构建依赖组 `build`：`hatchling==1.33.0` 与 `pyinstaller==6.22.3`，并与 `build-system.requires = ["hatchling==1.33.0"]` 一致（用于免 Python 产物与 no-isolation 的 Python 发行包构建）。元数据快照压缩使用 Python 3.15 标准库 `compression.zstd`，不新增第三方压缩依赖，也不对文件内容做传输压缩。

```powershell
uv sync --all-groups
uv run qfs --help
```

也可以使用 `.venv\Scripts\qfs.exe` 或 `uv run python -m qfs`。

## 构建可执行产物

固化脚本 `tools/build.py` 使用隔离虚拟环境与 PyInstaller 构建**免 Python 单文件版与普通目录版**，产物内嵌 Python 运行时和全部依赖，目标机器只需操作系统运行时：

```powershell
uv run python tools/build.py
```

默认同时生成：

| 版本 | 产物路径 | 说明 |
| --- | --- | --- |
| 单文件版 | `dist\single\qfs.exe` | 单文件分发；运行时自动解包到 `%TEMP%` 再启动，可用 `TEMP`/`TMP` 控制解包临时目录 |
| 普通版 | `dist\normal\qfs\qfs.exe` 及同目录 `_internal\` | 目录版（onedir）：直接加载同目录依赖，启动更快、无运行时解包；须整体分发该目录 |

构建流程与约定：

- 不修改项目 `.venv`：脚本通过 `uv` 在 `.workbuddy\build-venv` 创建隔离构建环境（标记文件保护，拒绝覆盖非本脚本创建的虚拟环境），通过 `UV_PROJECT_ENVIRONMENT` 指向该环境并用 `uv sync --frozen --no-dev --group build` 按锁文件哈希安装依赖（含固定的构建后端），然后调用 `python -m PyInstaller`。
- PyInstaller 工作/规范文件位于 `.workbuddy\build-work\<variant>`，构建前清理对应的 `dist\single` 或 `dist\normal`；产物输出目录与工作目录有路径安全校验，不会清理仓库根目录、主目录或当前目录。
- 构建完成后，脚本用移除 `PYTHONPATH`/`PYTHONHOME`/`QFS_*` 且仅保留系统 `PATH` 的环境分别运行两个产物的 `--version` 与 `--help` 做冒烟验证（`--no-verify` 可跳过），并输出产物大小与 SHA-256。
- 默认成功后删除临时构建环境与工作目录；失败时保留并提示路径便于排查。重复构建可加 `--reuse-env` 复用 `.workbuddy\build-venv`；`--keep-work` 保留 PyInstaller 工作目录。
- 常用选项：`--variant all|single|normal`、`--dist-dir DIR`、`--work-dir DIR`、`--build-env DIR`、`--reuse-env`、`--no-clean`、`--keep-work`、`--no-verify`、`--uv PATH`。
- 产物仅在当前平台原生可执行（当前验收为 Windows x64）；`dist/`、`.workbuddy/` 已被 Git 忽略，不提交产物。首次构建需联网或已有 `uv` 缓存；PyInstaller 关于系统 DLL（如 `pdh.dll`、`bcrypt.dll`、`ntdll.dll`）的未解析提示属于常规排除，以隔离冒烟验证结果为准。

## 版本与发布

- **单一版本源**：`src/qfs/__init__.py` 的 `__version__` 是产品版本的唯一事实源；`pyproject.toml` 使用 hatchling 动态读取，不保留静态 `version`。
- **版本形式与 tag 映射**：源码/包元数据/锁文件使用 PEP 440 规范形式，Git tag 无 `v` 前缀；`0.1.0b0` 对应 `0.1.0-beta`，`0.1.0bN` 对应 `0.1.0-beta.N`，`0.2.0rc1` 对应 `0.2.0-rc.1`，稳定版直接使用 `X.Y.Z`。映射由 `src/qfs/versioning.py` 统一提供。
- **`qfs --version`**：在 Git 仓库内显示为 `qfs 0.1.0b3 (git <短哈希>)`；有未提交改动时追加 `-dirty` 显示为 `(git <短哈希>-dirty)`。无 `.git` 或 git 不可用时仅显示 `qfs 0.1.0b3`，不受 `--lang` 影响。
- **日志与发布说明**：`CHANGELOG.md`（英文）与 `CHANGELOG.zh-CN.md`（中文）遵循 Keep a Changelog 并同步维护 `[Unreleased]`；每个发布版本在 `.github/release-notes/<tag>.md` 与 `<tag>.zh-CN.md` 提供双语发布说明。
- **规范与流程文档**：分支/提交/版本政策与兼容承诺见 [CONTRIBUTING.md](CONTRIBUTING.md)，逐步发布流程见 [docs/release-checklist.md](docs/release-checklist.md)，受支持版本与漏洞报告边界见 [SECURITY.md](SECURITY.md)，双账号审查流程见 [docs/review-workflow.md](docs/review-workflow.md)，安全态势、部署暴露面与人工核验清单见 [docs/security-posture.md](docs/security-posture.md)，AI 助手协作约定见 [AGENTS.md](AGENTS.md)；当前发布约定为每次行为变更在同一次合并前补齐中英 `[Unreleased]` 条目，发布时才提升版本号。
- **发布工具**（纯标准库，复用 `qfs.versioning`）：
  ```powershell
  python tools/release.py verify
  python tools/release.py verify --tag 0.1.0-beta.3
  python tools/release.py verify --dist dist\python
  python tools/release.py checksums --dist dist\release --write
  python tools/release.py prepare 0.1.0-beta.3 --date 2027-01-01
  python tools/release.py tag 0.1.0-beta.3
  ```
  `verify` 校验版本源、动态配置、双语日志/发布说明、README/SECURITY 一致性，带 `--tag` 时额外校验签名 annotated tag 与干净工作树，带 `--dist` 时校验 wheel/sdist 文件名与内嵌元数据版本；`checksums` 输出、原子写入或校验 `SHA256SUMS.txt`；`prepare` 迁移 `[Unreleased]` 并生成双语发布说明骨架，同时维护末尾 compare 链接；`tag` 检查前置条件后创建签名 annotated tag（不自动提交、不自动 push）。
- **GitHub Actions**：所有 action 引用固定到完整 commit SHA；工作流默认 `contents: read`，仅 Release 发布 job 拥有 `contents: write`。`.github/workflows/ci.yml` 在 `windows-latest` 上对 `main` 推送与 PR 运行 `release.py verify`、`ruff check src tests tools`、完整 pytest（使用显式 `QFS_TEST_DIR`）、`devtool.py check-text` 与严格提交签名校验（`--crypto --mode pr|main`）：维护者指纹必须命中 base 的 `.github/gpg-allowed-signers`，GitHub web-flow 签名仅允许合并提交或 Dependabot 提交。`.github/workflows/release.yml` 由版本 tag 推送或手动触发，拆分为两个 job：只读 `build` job 用仓库公钥校验签名 tag 与版本文档、运行测试、构建 wheel/sdist（`uv build --no-build-isolation`）与两版 PyInstaller 产物、生成并校验 `SHA256SUMS.txt`、准备发布说明并上传资产/正文工件；最小权限 `publish` job 下载工件、用 `sha256sum` 复核后执行 `gh release create --verify-tag`（tag 含 `-` 时加 `--prerelease`）。`.github/dependabot.yml` 每周按组更新 `github-actions` 与 `uv`。不发布到 PyPI。
- **兼容性承诺**：Beta 期允许 `0.x.y-beta` 并在更新日志中标注破坏性变更；自 `1.0.0` 起遵循 SemVer，破坏性变更升 major。SQLite schema、续传格式、网络协议/快照格式等格式版本独立管理，不随产品版本变化。

## 命令

```text
qfs [全局选项] sync SRC DST_OR_URI [选项]
qfs [全局选项] hash ROOT_OR_URI --role src|dst [选项]
qfs [全局选项] plan SRC DST_OR_URI [--delete] [--no-pager] [--require-trusted-snapshot] [--reject-expired-snapshot]
qfs [全局选项] wizard [--resume [NAME] | --new]
qfs [全局选项] agent [--listen HOST:PORT] [--root ALIAS=PATH:MODE]...
qfs [全局选项] agent config show | config set-listen HOST:PORT
qfs [全局选项] agent root add ALIAS PATH --mode ro|rw|full
qfs [全局选项] agent root list | root set-mode ALIAS MODE | root remove ALIAS
qfs [全局选项] agent peer list | peer revoke ID
qfs [全局选项] pair qfs://HOST[:PORT] [--name NAME]
qfs [全局选项] peer list | peer remove SELECTOR
qfs [全局选项] snapshot export ROOT --role src|dst --output FILE [--valid-for-hours N]
qfs [全局选项] snapshot import FILE [--require-trusted-snapshot] [--reject-expired-snapshot]
qfs [全局选项] snapshot list | snapshot remove REF
```

远端目标统一写成 `qfs://HOST[:PORT]/ALIAS[/SUBPATH]`（省略端口时为 `7443`）。远端 URI 支持 `hash ROOT`、`plan`/`sync` 的**目标端**；远端 `sync` 支持完整推送、覆盖、镜像删除、冲突处理与断点续传；离线快照以 `snapshot:REF` 在 `qfs plan` 中引用本地导入区条目；本地路径的既有行为完全不变。

直接运行 `qfs`（不带任何参数）时：TTY 环境下先打印完整命令帮助，再询问是否进入向导模式（回答 `y`/`yes` 进入，否则正常退出 0）；非 TTY 环境只打印帮助并以 0 退出。

`--color` 与 `--lang` 也可以写在子命令之后。输出统一采用语义配色；终端支持时自动使用真彩色，否则回退 256 色/16 色；遵守 `NO_COLOR` 与 `TERM=dumb`，`--color never` 关闭全部颜色，`--color always` 即使重定向也保留颜色。命令帮助与错误提示同样按所选语言输出。路径、冲突名、远端警告/错误、快照与 agent 字段、向导/翻页器数据等动态文本在渲染前统一净化：C0/C1 控制字符、ESC/OSC/CSI 序列、换行与双向覆盖符均以安全转义显示，仅输出 qfs 自身调色板 SGR 序列，翻页器与向导不会把数据解析为 ANSI。

### 界面语言

支持 `en_US`（英文）、`zh_CN`（简体中文）、`zh_TW`（繁体中文·台湾）和 `zh_HK`（繁体中文·香港）。专有名词与技术标识（如 `qfs`、`BLAKE3`、`src`、`dst`、SQLite、命令选项与路径）保持原样。

自动选择优先级：

1. 命令行 `--lang`（`auto` 表示按下述规则自动探测）；
2. 环境变量 `QFS_LANG`；
3. 终端区域变量 `LC_ALL`、`LC_MESSAGES`、`LANGUAGE`、`LANG`（按此顺序）；
4. 系统用户区域设置（Windows 用户区域设置，或 POSIX locale）；
5. 仍无法识别时回退 `en_US`。

```powershell
qfs --lang en_US sync SRC DST
qfs sync SRC DST --lang zh_TW
$env:QFS_LANG = "zh_HK"; qfs plan SRC DST
```

支持值（不区分大小写，可带 `.UTF-8` 等编码后缀）：`en_US`（或 `en`）、`zh_CN`（或 `zh`、`zh-CN`、`zh-Hans`、`zh-SG`）、`zh_TW`（或 `zh-TW`、`zh-Hant`）、`zh_HK`（或 `zh-HK`、`zh-MO`）。其他取值（如 `en_Uf`、`zh_XX`）均视为不支持：`--lang` 或 `QFS_LANG` 会向标准错误输出一行警告并回退到自动探测，命令继续执行而不是退出；自动探测遇到非中英文系统区域时静默回退 `en_US`。`--help` 与参数错误也会使用当前选择的语言。

### `qfs sync`

```text
qfs sync SRC DST [--exclude 模式]... [--rehash] [--dry-run]
                 [--delete [--force [--no-quarantine]]] [--yes] [--no-resume]
                 [--jobs N] [--retries N]
```

1. 分别增量生成 `SRC/.qfs/hashes-src.sqlite3` 与 `DST/.qfs/hashes-dst.sqlite3`，两个哈希表任务拥有各自独立的进度展示。
2. 对比两端哈希表；只比较内容摘要。时间戳或权限不同不触发重写，新拷贝文件保留源 `mtime`。
3. 以独立仪表盘并行传输，结束后汇总；`--dry-run` 只更新表并显示计划，不写目标文件、不删除。

选项：

| 选项 | 作用 |
| --- | --- |
| `--exclude 模式` | Git 风格排除规则，可重复、按顺序生效；作用于相对根目录的 POSIX 路径，支持 `*`、`**`、`目录/`、前导 `/` 与 `!`。根 `.qfs` 永远排除且不能被 `!` 放回 |
| `--rehash` | 忽略大小/时间缓存，强制重算全部 BLAKE3 |
| `--dry-run` | 只生成/更新哈希表并打印计划 |
| `--delete` | 允许删除目标端多余项，执行前必须确认（非交互须 `--yes`） |
| `--force` | 只能与 `--delete` 连用；允许处理可完整移除的类型冲突障碍（默认移入隔离区） |
| `--no-quarantine` | 只能与 `--delete --force` 连用；直接删除冲突项而不保留隔离副本，删除后无法恢复 |
| `--yes` | 跳过删除/清除障碍的确认 |
| `--no-resume` | 丢弃匹配的旧续传进度，从头传输 |
| `--jobs N` | 限制哈希/传输阶段各自的并行上限 |
| `--retries N` | 单文件失败后的自动重试次数，默认 3 |
| `--use-existing-tables` | 远端目标模式下直接复用两端已有哈希表：跳过哈希扫描/重算（不写表；执行阶段仍会按结果更新目标表）；与 `--rehash` 互斥。仅支持远端目标 |

远端目标（`qfs://...`）：默认在 `SRC` 本地与远端 `dst` 本地各自刷新哈希表并交换可移植快照，在 `SRC` 本地对比并输出计划；确认后通过同一 TLS 1.3 连接流式推送差异文件，由 agent 在目标本机校验摘要、检查点续传、原子落盘、执行删除/隔离并更新目标表。加 `--use-existing-tables` 时直接读取两端已有表（远端存在未完成执行记录时会拒绝复用，须刷新重哈希）。`--dry-run` 只预览、不创建目录不改目标文件；但 `--delete`/`--force`/`--no-quarantine` 会按风险等级预检根权限并输出预期删除确认信息。

### `qfs hash`

```text
qfs hash ROOT_OR_URI --role src|dst [--exclude 模式]... [--rehash] [--jobs N]
```

只扫描一个根目录并原子写入对应角色的 SQLite 表；库内 `meta.role` 与文件名角色一致，角色不符会拒绝使用。`ROOT_OR_URI` 为 `qfs://HOST[:PORT]/ALIAS[/SUBPATH]` 时，由已配对的远端 agent 在本机计算并写入远端根（或其子目录）的 `.qfs` 表，本机只接收摘要结果；远端哈希不通过网络读取文件内容。

### `qfs plan`

```text
qfs plan SRC DST_OR_URI [--delete] [--no-pager]
```

只读已有哈希表/导入快照，不扫描、不算哈希、不写文件。两端表的排除规则必须完全一致；规划含路径类型冲突时退出码为 2。`SRC`/`DST` 均可使用 `snapshot:REF` 引用本地导入区中的签名离线快照（角色必须分别为 `src`/`dst`，可与本地路径、另一导入快照或远端 `DST` 混用）；使用导入快照时会提示其为离线元数据、过期或签名设备未知；`--require-trusted-snapshot` 按当前本机身份与已配对设备实时重算可信状态（信任状态不可读时失败关闭），`--reject-expired-snapshot` 按当前时钟拒绝过期快照，两者同样适用于远端目标与 `qfs snapshot import`，默认仍仅警告。真正执行仍需连接目标端并核对基线。`DST` 可以是 `qfs://...`：qfs 从远端只读读取 `dst` 角色表并传输可移植快照到本机，再按目标端路径规则在 `SRC` 本地比较（远端子路径必须是允许根内的真实目录）。

当标准输出与标准输入都是 TTY、且计划超过一屏时，自动进入类似 `less` 的全屏翻页器；退出后恢复原终端画面。计划不超一屏、非 TTY、标准输入重定向或指定 `--no-pager` 时直接输出，行为与以前一致。翻页器保留语义配色，按终端宽度自动换行，终端缩放时会重新换行并保持当前逻辑行。

| 按键 | 功能 |
| --- | --- |
| `空格` / `PageDown` / `F` | 下一页 |
| `B` / `PageUp` | 上一页 |
| `J` / `↓` / `Enter` | 向下一行 |
| `K` / `↑` | 向上一行 |
| `D` / `U` | 向下 / 向上半页 |
| `G` / `End`、`g` / `Home` | 跳到末尾 / 开头 |
| `H` / `?` | 打开/关闭翻页按键说明（任意键返回计划） |
| `Q` / `Esc` / `Ctrl-C` | 退出翻页器 |

底部状态行显示当前显示的行范围、总行数与百分比，以及常用按键提示；宽度不足时自动缩略提示。

### `qfs wizard`

交互式 Textual TUI 向导，从路径设置、计划预览一直到哈希、传输与结果页全程引导；不要求预先在命令行给出 `SRC`/`DST`。若没有在命令行提供 `--resume`/`--new`：

- 存在未完成会话时，启动后询问“是否恢复上次会话？”，提供“恢复上次 / 新建会话 / 管理会话”；
- 否则进入会话首页，提供“新建会话 / 管理会话 / 退出”。

向导流程与约定：

1. **语言选择**：每次启动向导（包括恢复提示、会话管理、恢复/复用之前）都会先显示语言选择页，列出 `en_US`/`zh_CN`/`zh_TW`/`zh_HK`，默认聚焦自动检测到的语言；选择仅对本次进程有效，不写入会话或全局配置。
2. **新建会话**：先选择模式与名称。名称为默认 `session-YYYYMMDD-HHMMSS`，可自定义；同一时间名称不可重复。模式分为：
   - **简易模式**：只需源路径、目标（本地路径或已配对远端设备）；
   - **高级模式**：额外暴露全部 `sync` 选项：`--exclude`（每行一条 Git 风格规则）、`--delete`、`--force`、`--no-quarantine`、`--rehash`、`--no-resume`、`--jobs`、`--retries`、`--dry-run`、`--yes`。
   - 配置页顶部可随时切换简易/高级；高级配置保留在会话中，切回高级不会丢失。
3. **目标路径与远端目标**：支持直接键入/粘贴，或点击“浏览…”用 Textual 目录树选择（可输入路径切换磁盘/目录）。源目录必须存在；本地目标目录不存在时会弹窗确认是否自动创建，并校验源/目标不重叠。目标类型可切换为**远端设备（已配对 agent）**：
   - 从本机已配对设备列表选择目标，后台连接读取该 agent 的允许根目录并显示权限（`ro` 仅哈希与只读预览；`rw` 可新建/覆盖但不能删除或处理冲突；`full` 允许删除、隔离与强制处理冲突）；
   - 选择允许根并填写子路径，或点击“浏览目录…”在允许根内逐级浏览选择（拒绝 `..`/越界/非法子路径，不能浏览根外）；
   - “配对设备…”弹窗可输入主机、端口、可选名称与一次性配对码直接完成配对，失败会显示本地化原因；成功后自动刷新设备与根列表；
   - 会话只保存设备指纹、显示名称、端点、根别名、子路径与权限显示，不保存私钥或配对码；远端准备/执行均在工作线程运行，不阻塞 TUI。
4. **预览与确认**：生成计划前先运行哈希与对比（独立哈希进度页），随后在可滚动预览页显示语义配色的同步计划（`↑/↓`、`PageUp/PageDown`、`Home/End` 滚动，底部提示与操作按钮固定可见）。点击“开始执行”始终弹出确认框：计划含覆盖、删除或隔离时列出数量并警告被替换/删除/隔离的文件永远无法恢复；仅新增文件或全部相同时简单询问“确认开始执行吗？”。向导内忽略 `--yes`，始终确认。因未启用 `--delete`/`--force` 导致类型冲突时，确认后可自动切换到高级模式、启用这两项并重新生成计划直接执行；若重算后仍无法处理，会提示原因并可返回修改配置。
5. **执行阶段**：哈希、传输、删除都在 TUI 内完成；哈希进度与传输页复用现有 Rich 渲染内容与热键语义（总进度行 + 各活动线程行、文件名压缩、空格两段暂停、`S` 四档、`H`/`?` 帮助、`Q` 二次确认取消、`Esc` 撤销），由 Textual 捕获按键并刷新。`Q` 确认取消后回到向导并重新计算计划、回到预览页，不直接关闭会话。完成后显示结果页（传输/删除/失败摘要）。
6. **暂停与临时退出**：
   - 每个配置/预览页提供“暂停并退出”按钮（`Ctrl+E`）：立即静默保存并返回 shell；
   - 哈希/传输页额外提供 `Ctrl+X` 临时退出：哈希在任务边界停止，传输在当前块边界优雅停止并保留已完成文件与续传检查点；保存会话后返回 shell；也可用 `Ctrl+E`/`Ctrl+C` 触发同样的优雅退出；
   - 会话内任何输入、复选框、模式等修改都会立即静默原子保存到用户状态目录（Windows `%LOCALAPPDATA%\qfs\wizard\sessions\*.json`；可用 `QFS_WIZARD_STATE_DIR` 覆盖）。
7. **恢复与复用**：恢复或重新打开会话时都会重新校验路径与选项、重算哈希与计划，并先回到预览页再次确认（已有目标文件与断点续传进度仍会被利用）。任意会话都可随时重新打开原会话继续/重跑，原记录会被更新；失败或已完成会话打开后回到未完成状态。所有会话（含已完成）默认保留，只有手动删除会话记录才会移除；删除会话不会改动源/目标文件。
8. **会话管理**：列表显示名称、状态、阶段、模式、`源 → 目标`、修改时间；`Ctrl+F` 或搜索框按名称/路径搜索；可按状态（全部/未完成/失败/已完成）筛选；可按修改时间/创建时间/名称/状态排序并切换升/降序；提供打开/复用、重命名（按钮或 `F2`，弹窗预填名称并沿用空名/非法字符/重名校验，保存后刷新列表）、新建、删除（二次确认）、返回。所有按键操作都配有可点击按钮或控件。
9. **终端尺寸**：向导要求终端至少 **100 列 × 30 行**。启动时不足会打印“需要 100×30、当前尺寸”并以退出码 2 结束；运行时缩小到不足不会退出，而是保存会话并显示尺寸警告页，放大后自动恢复原页面。
10. **命令行选项**：`--resume`（省略名称恢复最近未完成会话，或 `--resume 名称` 直接打开）与 `--new`（跳过恢复提示直接新建）互斥。

## 跨设备加密同步（阶段 1–4：配对、远端哈希、加密推送、向导集成与离线快照）

目标是让两台设备**各自在本地计算/维护哈希表，只交换可移植哈希快照与元数据**：`src` 本机计算源表，`dst` 主机上的 `qfs agent` 本机计算目标表；本机取回远端快照后比较，确认后只把差异文件经同一加密连接推送，由 agent 在目标本机落盘、删除与隔离，无需 SMB/SFTP 挂载，也不为计算哈希而经网络读取文件内容。向导已支持远端目标、内嵌配对、允许根/子路径选择、权限显示与远端预览/执行/暂停恢复；另提供签名 `.qfsnap` 离线快照的导出、验签导入、导入区管理与 `qfs plan` 离线比较。

### 安全模型与边界

- **设备身份**：agent 与客户端各自生成 Ed25519 私钥与自签 X.509 证书，分别保存在私有状态目录（`QFS_AGENT_STATE_DIR` / `QFS_CLIENT_STATE_DIR`，默认 Windows `%LOCALAPPDATA%\qfs\agent`、`%LOCALAPPDATA%\qfs\client`；POSIX `~/.local/state/qfs/...`）。目录/文件限制为当前用户私有权限（POSIX `0700`/`0600`，Windows 通过 `icacls` 设置 ACL）；权限按失败关闭处理（POSIX `chmod` 或 Windows ACL 失败、卷不支持持久 ACL、Windows 状态/身份目录目标自身或任意已存在祖先是重解析点均拒绝），私有文件通过 `lstat` 与校验后的句柄读取；私钥与配对码不写入会话或审计日志。
- **证书生命周期**：新设备证书默认有效期 730 天（`QFS_IDENTITY_VALIDITY_DAYS` 或 `validity_days` API 支持 1–3650 天）；旧 10 年证书继续接受，qfs 不会自动轮换既有身份。剩余 ≤30 天或已过期的证书会在 Agent 启动、`qfs peer list`、`qfs agent peer list` 与首次客户端会话（每进程每证书一次）告警；过期证书在认证、配对与快照验签时被拒绝。更换身份后需重新配对。
- **一次性配对**：`qfs agent` 前台按 `P` 生成一次性配对码（10 位，5 分钟有效、仅可使用一次、错误尝试次数受限）。`qfs pair qfs://HOST[:PORT]` 隐藏输入配对码；客户端核对配对响应里的证书指纹与当前 TLS 通道实际证书一致，双方通过 SPAKE2（Ed25519 群）以配对码认证，并把双方证书指纹、角色、邀请 ID、随机数与 PAKE 消息纳入确认 MAC 的绑定范围；客户端确认服务端 MAC、服务端确认客户端 MAC 后，分别固定对方证书并由 agent 将客户端加入信任列表。错误码、过期、已用（重放）、未配对或证书不匹配均明确拒绝。每个来源（规范化 IP 地址，含 IPv4 映射的 IPv6）对当前邀请有独立的 5 次确认失败预算，耗尽后只封锁该来源；畸形帧、JSON、证书或 PAKE 编码不消耗邀请失败预算，仅由按来源令牌桶限流（突发 5、每分钟补 5、最多跟踪 4096 个来源、10 分钟过期，超限回复 `rate_limited`）。由于预算按地址划分，共享同一 NAT 地址的客户端共用该来源预算；耗尽后可按 `P` 重新生成邀请。
- **正常会话**：单端口 TCP + **TLS 1.3**（`qfs-session/1` ALPN）；客户端只信任已固定的远端证书，服务端要求受信任的客户端证书（mTLS），未配对客户端无法调用任何业务操作。应用层使用带版本的二进制帧与可按流重组的消息编码（单帧载荷上限 1 MiB，消息上限 300 MiB，支持流内分片与流间交错）；未完成消息重组同时受单流与总量限制（会话为 16 条部分流与消息大小预算；配对通道更严格：64 KiB 帧、1 MiB 消息、2 条部分流）。客户端调用 `capabilities` 协商后，双方交换心跳帧（`CONTROL`、流 0）；未协商的对端不会收到新帧，协议无广播。文件内容分块流式传输（每块最大 1 MiB），同一连接内多文件逻辑流交错复用；接收端按流窗口/信用背压，仅在检查点（默认 32 MiB 或 2 秒）、完成或错误时合并确认与补充信用，避免控制消息挤占带宽。
- **限额、超时与兼容性**：agent 最多同时接受 64 条连接（每个规范化对端地址 8 条、配对连接 4 条），TLS 握手限时 10 秒，按 SHA-256 信任快照复用 TLS 服务端上下文，并对空闲会话（300 秒）与空闲执行（非忙碌时 120 秒）执行看门狗关闭。协商成功的客户端每 5 秒发送心跳（含暂停期间），若 30 秒内未收到任何入站帧则等待失败（`hash`、`table_get`、`exec_begin`、`exec_finish` 等长操作 120 秒）；发送按块检查取消并在 30 秒无写入进展时中止。被取消的远端传输在 `stop_join`（5 秒）内关闭连接，agent 执行线程通过协作检查点释放根锁。新客户端连接旧 Agent 时回退到 legacy 超时（RPC 300 秒、长操作 6 小时）且不发送心跳；旧客户端连接新 Agent 时不会收到心跳帧，但仍受服务端空闲超时约束。默认值集中在 `NetLimits`，可用 `QFS_NET_LIMITS` 中的 JSON 对象覆盖（如 {"max_connections": 64, "handshake": 10, "session_idle": 300}）。
- **压缩策略**：仅可移植哈希快照使用 Python 3.15 标准库 `compression.zstd` 快速压缩（带解压上限与条目/路径/总大小限制）；不传输 SQLite 文件，不对文件内容做压缩，避免额外 CPU、传输延迟与 SSD 写入放大。
- **根权限**：`qfs agent root add ... --mode ro|rw|full`。`ro` 仅允许哈希、读表、列举与只读 `--dry-run` 预览（可在根内写 `.qfs` 元数据、表与锁）；`rw` 允许新建与覆盖文件、创建目录，但拒绝任何删除/隔离/冲突移除；`full` 才允许 `--delete`、`--force`、`--no-quarantine` 的破坏性操作。权限在运行时执行：哈希/预览在工作前检查，实际写入/覆盖在建立执行会话时按计划所需最高权限校验，不足则在任何目标改动前拒绝。
- **审计**：agent 状态目录 `audit.jsonl` 记录时间、设备指纹、根别名/子路径、操作、结果、错误码、传输字节数、计划摘要与隔离区 ID；不记录私钥、配对码、文件内容或绝对路径。每条记录包含 `seq`、`prev` 与由私有 `audit.key` 计算的 HMAC-SHA256 `mac`；`audit.head.json` 为 HMAC 签名 head，追加经跨进程锁、完整写循环与字段上限保护，轮转到 `audit.jsonl.1` 会校验链，legacy 旧日志升级时写入锚点，且仅在锁内截断尾部未完成行。`qfs agent audit verify` 校验整条链，报告当前/上一段记录数与恢复的尾部字节数，发现损坏时以退出码 2 结束。`exec_begin` 在任何未完成记录或 partial 清理前写入，收尾前的 `exec_finish` 预审计先于表更新、删除、隔离区清理与记录移除；审计写入失败会拒绝操作并保留状态。
- **路径安全**：根目录与子路径必须是真实目录且不能经链接/重解析点。所有相对路径（本地扫描、快照、哈希表、规划、URI 子路径与 agent 执行）均拒绝 C0/C1/DEL 控制字符、绝对路径、空段或 `.`/`..` 段、任意 `.qfs` 段（大小写无关；仅根级名称精确为 `.qfs` 的目录被忽略，其余保留名称段——包括大小写敏感文件系统上根级的不同大小写变体——在扫描时警告并跳过，而快照、表、规划与 URI 直接拒绝）以及超过 32768 个 UTF-8 字节的路径。Windows 专属规则（反斜杠、`: < > " | ? *`、尾随空格/点、`CON`/`NUL`/`COM1` 等保留设备名）作用于 Windows profile，并在所有平台对远程 URI 子路径保持严格；`a:b`、`CON`、`foo.` 等 POSIX 名称仍可用于本地 `posix` 表与快照，但发往 Windows 目标或通过远端 URI 时会被拒绝。远程 URI 子路径在所有平台保持严格 Windows 兼容，而接收 RPC 子路径的 agent 按其本机文件系统 profile 校验（因此 POSIX agent 会接受 URI 解析器拒绝的 POSIX 专属名称）。快照按声明或目标 profile 校验，哈希表按表内记录 profile 校验，规划与 agent 执行按目标或本机 profile 校验。协议错误只包含稳定错误码、根别名与子路径等非敏感参数。
- **文件身份（TOCTOU）**：哈希、本地传输与远端上传通过 `safeio` 相对扫描根打开文件（POSIX 逐级 `openat` 配合 `O_DIRECTORY`/`O_NOFOLLOW` 与 `fstat` 身份校验；Windows 句柄最终路径与属性校验），之后只从校验后的描述符读取而不按路径重新打开。本地落盘提交在原子替换前复核目标父链与父目录身份；目录创建、隔离移动、障碍删除与镜像删除前均先复核父链。
- **响应与规则限额**：`dir_list` 对目录项做有界内存堆扫描（仍会完整遍历目录一次），支持稳定的名称游标分页（`limit`/`cursor`，单次 1–10000 条，返回 `next_cursor`/`truncated`）；不带分页参数的旧客户端仍获得全量列表但上限 10000 条，`remote_list_dir` 会聚合全部页面并兼容旧版 agent。`table_get` 预检 `DEFAULT_MAX_ENTRIES`，超限映射为 `snapshot_too_large`（表读取失败仍为 `table_error`）。发往 agent 的哈希/计划规则最多 512 条、每条 1024 字符、总计 65536 个 UTF-8 字节；审计记录写入前校验别名与子路径。
- **结构化日志（可选）**：默认完全关闭（不产生 stderr/文件输出）。通过 `QFS_LOG_LEVEL`（`debug`/`info`/`warning`/`error`/`critical`/`off`）启用，可选 `QFS_LOG_FILE` 与 `QFS_LOG_MAX_BYTES`（默认 10 MiB，轮转为 `.1`）。JSON 行包含时间、级别、组件、事件、关联 ID 与异常类型/净化消息；路径字段与文本中的绝对路径做哈希，密钥/密码/PEM/配对码/令牌/载荷等字段写为 `[REDACTED]`，字节字段仅记录长度。日志文件按私有 `0600`/ACL 权限创建；写入、轮转或权限失败仅告警一次并自动禁用，不阻塞主流程。未配置文件而显式启用时把 JSON 行写到 stderr。
- **计划绑定与执行记录**：发送端显示计划并完成确认后，把源快照、目标表基线摘要与计划指纹发给 agent；agent 在本机重新生成计划并核对基线、指纹与冲突/障碍安全条件，不一致或表已过期则拒绝执行。执行状态记录在目标根 `.qfs/executions/*.sqlite3`（增量批量提交）：成功完成后清除；失败、取消或断线保留为未完成记录，存在未完成记录时禁止 `--use-existing-tables`，须重新哈希刷新。隔离区位于 `.qfs/quarantine/<id>`，失败/中断时保留，全部成功后才清除当前执行的隔离区。

### Agent 配置与启动

```powershell
# 可选：覆盖状态目录（默认见上）
$env:QFS_AGENT_STATE_DIR = "D:\qfs\agent-state"

# 持久配置
qfs agent config show
qfs agent config set-listen 0.0.0.0:7443
qfs agent root add backup D:\backup --mode ro
qfs agent root list
qfs agent root set-mode backup ro
qfs agent root remove backup

# 前台启动（读取持久配置）；也可临时覆盖本次运行
qfs agent --listen 0.0.0.0:7443 --root backup=D:\backup:ro
```

- 默认监听 `127.0.0.1:7443`；跨设备使用时须显式监听局域网地址（如 `0.0.0.0:7443` 或指定网卡 IP），并在系统防火墙放行对应 TCP 端口。无 UDP 广播/自动发现，仅显式 `host:port`。
- 根别名仅允许字母、数字、点、下划线与连字符（以字母或数字开头，≤64 字符）；别名不可重复，根目录不可重叠/嵌套。`--root` 将整组根替换为本次临时配置。
- 前台终端按 `P` 生成并显示一次性配对码；`Ctrl-C` 退出（释放监听与锁）。非 TTY 标准输入无法生成配对码。
- 信任管理：`qfs agent peer list`、`qfs agent peer revoke <设备指纹或唯一前缀>`。撤销客户端后，其现有会话会在一个看门狗周期内断开，后续执行检查点（`exec_begin`、文件提交、`exec_finish` 清理与表更新）也会被拒绝；信任状态不可读或损坏时按失败关闭处理（`trust_error`）。`qfs agent audit verify` 校验审计链（报告当前/上一段记录数与恢复的尾部字节数），损坏时以退出码 2 结束。

### 配对与客户端管理

```powershell
# agent 侧按 P 后，在客户端：
qfs pair qfs://192.168.1.20:7443 --name office-pc
qfs peer list
qfs peer remove office-pc
```

客户端状态目录可用 `QFS_CLIENT_STATE_DIR` 覆盖。设备标识为证书 DER 的 SHA-256 指纹（64 位十六进制）；命令行移除/撤销支持唯一前缀或显示名称。重装身份或更换证书后需重新配对。

### 远端哈希、只读计划与加密推送同步

```powershell
# 1) 远端 agent 本机建 dst 表（不通过网络读取文件内容）
qfs hash qfs://192.168.1.20:7443/backup --role dst
# 2) 本机建 src 表
qfs hash D:\source --role src
# 3) 只读比较（不扫描、不写表）
qfs plan D:\source qfs://192.168.1.20:7443/backup --delete --no-pager
# 4) 两端各自本地刷新并输出干跑计划
qfs sync D:\source qfs://192.168.1.20:7443/backup --dry-run
# 5) 直接复用两端已有表预览（不扫描/不重算）
qfs sync D:\source qfs://192.168.1.20:7443/backup --dry-run --use-existing-tables
# 6) 完整远端同步（源表与远端 dst 表先本地刷新，再推送差异文件）
qfs sync D:\source qfs://192.168.1.20:7443/backup
qfs sync D:\source qfs://192.168.1.20:7443/backup --delete --yes
qfs sync D:\source qfs://192.168.1.20:7443/backup --delete --force --no-quarantine --yes
```

- `qfs://HOST[:PORT]/ALIAS[/SUBPATH]` 中 `ALIAS` 为 agent 配置的根别名；`SUBPATH` 对应允许根内的真实目录，哈希表与状态目录位于该目标目录自己的 `.qfs` 下（例如 `.../backup/photos` 使用 `D:\backup\photos\.qfs`）。
- 默认同步先本地刷新 `src` 表、再请求远端 agent 本地刷新 `dst` 表并取回可移植快照，在 `src` 本机按目标端路径规则比较；确认后发送源快照、目标表基线与计划指纹，agent 重新校验/生成同一计划后，按块流式接收差异文件（支持新文件、覆盖、空文件、目录创建），每块写入 `.qfs/partial/<job_key>.part`，按检查点刷盘、写入便携 JSON 状态后合并补充信用；最终以目标端重新计算的 BLAKE3 为准，原子替换并设置原始 `mtime`。完成后 agent 更新目标 `.qfs` 表，再按选项删除多余项、清除当前隔离区。任何文件失败或断线/取消都会跳过镜像删除并保留检查点、未完成记录与隔离区。
- `--use-existing-tables` 跳过两端哈希扫描与重算，直接使用已有表；远端缺表、排除规则不一致、存在未完成执行记录或两端表过期风险会报错/警示，默认推荐刷新。执行阶段仍会按实际结果更新目标表。
- `--delete`/`--force`/`--no-quarantine` 与本地语义一致，受远端根权限约束：`rw` 可写入/覆盖但拒绝删除类操作；`full` 才允许破坏性操作；`ro` 在建立执行会话前即被拒绝。交互式删除确认与本地一致，非 TTY 须 `--yes`。`--no-quarantine` 直接删除冲突项且不保留隔离副本，确认信息与计划均明确警告不可恢复。
- 远端传输复用现有 `TransferControl` 与 Rich 仪表盘/热键（空格两段暂停、`S` 速度档、`↑/↓` 手动并发、`H/?` 帮助、`Q` 两次取消、`Esc` 撤销、自动→全速→中速→低速）；限速作用于网络发送字节；取消时保留已完成文件与检查点。远端模式下自动档仅监控本机 CPU、内存与发送吞吐，不包含远端磁盘活动保护，CLI 会明确提示该降级。
- **远端哈希进度回传**：agent 在哈希 RPC 期间用既有 TLS 连接推送 `scanning`/`hashing`/`done` 控制帧（文件数、字节数、总量），发送端据此显示**双端进度**（源端与目标端各一行，含速率与 ETA）；远端较慢时不会只看到源端 100% 后长时间无状态。
- **两端哈希并行**：源端本地建表与远端 agent 建表同时进行，墙钟时间取较慢一侧；远端失败或发送端取消会立即中止另一侧，不再空等。
- 断线、进程退出或取消后重新执行同一命令（默认刷新两端表）会清除旧未完成记录并从目标端已确认的检查点偏移续传，已完成文件不会重传；`--use-existing-tables` 在存在未完成记录时被拒绝。同一目标根的执行会话持锁，第二个执行明确报“正被其他操作占用”。

### 向导远端流程

在 `qfs wizard` 的配置页把“目标类型”切换为“远端设备（已配对 agent）”即可复用整套向导：

- 可先在“配对设备…”中完成配对，或从已配对设备列表选择；配置页后台读取允许根并展示 `ro`/`rw`/`full` 权限。`ro` 根在进入预览前即因权限不足给出错误（不会写目标）；`rw` 可执行无删除的推送；`full` 才可执行 `--delete`/`--force`/`--no-quarantine`。
- 子路径可手动输入或通过远端目录浏览器选择；浏览器只显示当前允许根内的目录内容，不允许越出根目录。
- “生成计划”在后台完成本地 `src` 哈希、远端 agent 本地 `dst` 哈希、快照交换与本地比较；预览页、确认框（覆盖/删除/隔离警告、冲突自动启用删除与强制隔离）、执行页仪表盘/热键、取消回预览、暂停并退出、临时退出与恢复均与本地向导一致。执行阶段使用同一套远端推送/检查点/执行记录/隔离区逻辑，失败或临时退出保留未完成记录与检查点；恢复会话会重新校验并重算计划。
- 会话列表显示远端 URI（`qfs://HOST:PORT/ALIAS[/SUBPATH]`），搜索覆盖设备名、设备指纹、根别名与子路径；恢复/复用/重命名/删除均保留远端目标配置。会话文件只保存设备指纹/显示名/端点/根别名/子路径与权限显示值，不含私钥、证书或配对码。

### 离线签名快照（导出、导入与离线规划）

适合两端无法同时在线或只能通过存储介质/人工搬运交换元数据的场景：

```powershell
# 两端先各自在本地建立角色哈希表（qfs hash ... --role src|dst），再导出签名的 .qfsnap
qfs snapshot export D:\source --role src --output E:\xfer\source.qfsnap --valid-for-hours 24
qfs snapshot export D:\backup --role dst --output E:\xfer\backup.qfsnap

# 传到对端后在本地导入区验签导入（按文件哈希幂等拒绝重复导入；不覆盖 .qfs 角色表）
qfs snapshot import E:\xfer\source.qfsnap
qfs snapshot import E:\xfer\backup.qfsnap
qfs snapshot list
# 引用导入快照做只读离线比较（src/dst 角色必须匹配）
qfs plan snapshot:snap-0123456789abcdef snapshot:snap-fedcba9876543210 --delete --no-pager
# 也支持一端导入快照、另一端本地表/远端 URI
qfs plan D:\source snapshot:snap-fedcba9876543210 --no-pager
qfs plan snapshot:snap-0123456789abcdef qfs://192.168.1.20:7443/backup --no-pager
qfs snapshot remove snap-0123456789abcdef
```

- **格式与签名**：`.qfsnap` 含魔数/版本、规范 JSON 签名头（角色、设备指纹、自签证书 PEM、创建时间、可选过期时间）、Ed25519 签名与压缩可移植快照负载。导出使用本机客户端设备身份（`QFS_CLIENT_STATE_DIR`，不存在时创建）读取已有角色表导出；导入用签名头中的证书验签并核对设备指纹，再严格解码快照、校验内容摘要/大小/条目/路径与角色一致性。头部或负载任一字节被改写都会因签名/完整性校验失败而被拒绝。
- **不加密元数据**：签名只证明来源与完整性，**不加密文件名或路径**；快照文件应通过可信渠道传递，并在两端人工核对设备指纹。导入时若签名设备是本机或已配对设备会标记为可信；未知设备仍可导入但明确警告并记录指纹；过期时间（`--valid-for-hours N` 可选，不设置则不过期）默认只在导入与离线规划时提示，不阻止使用；在 `snapshot import` 或 `qfs plan` 上加 `--require-trusted-snapshot` 与/或 `--reject-expired-snapshot` 可强制要求当前签名设备可信且快照未过期。
- **导入区**：默认位于客户端状态目录 `snapshots/`（可用 `QFS_SNAPSHOT_STORE_DIR` 覆盖），索引与快照文件私有权限原子写入；不覆盖 `.qfs/hashes-*.sqlite3`。`snapshot list` 列出引用、角色、条目数、设备状态、导入时间与过期状态；`snapshot remove REF` 删除条目与文件。
- **离线规划边界**：`qfs plan` 仅基于导入快照元数据给出差异预览，不会写目标、不会自动执行同步，也不能证明目标端当前内容未变化；**真正执行（`qfs sync`/向导）仍需连接目标端并核对基线**或重新哈希。离线规划同样校验两端排除规则一致与目标端路径规则碰撞。

### 当前限制与后续阶段

- 首期按 Windows↔Windows 验收；路径规则已抽象为 `windows`/`posix`/`macos`（`path_key` 不跨设备直接搬 SQLite 表，而是通过可移植快照按目标端规则重算键；源端路径在目标规则下碰撞会报错）。Windows 不接受的 POSIX 名称（如含 `:` 或尾随点）可存在于本地 `posix` 表与快照，但发往 Windows 目标或作为远程 URI 子路径时会被拒绝。
- 远端哈希/规划请求在向导后台线程执行；远端哈希 RPC 为单个任务，在哈希完成前 `Ctrl+X` 临时退出会等待该任务返回（本地哈希可在任务边界更快停止）。
- 协议无自动发现、无自动重连（能力协商心跳仅用于存活与空闲检测），进程退出释放根锁；远端目标盘的读写压力/剩余空间仅在建立会话与关键点检查，自动档无远端磁盘活动监控；旧未完成执行留下的隔离区目录会保留用于人工恢复，新的成功执行只清除本次执行的隔离区。
- 离线快照只支持 `qfs plan` 只读比较，不直接用于 `qfs sync` 写入；签名设备过期证书的快照会被拒绝；导入区不做自动过期清理，可用 `snapshot list` 查看后 `snapshot remove` 手动移除。

## 传输仪表盘

仅在交互式终端（标准输出为 TTY）启用，使用 `rich.live` 原地重绘，不进入备用全屏；光标由 Rich 隐藏并恢复。每帧从同一份加锁快照重建**完整界面**，总进度和所有活动文件行一起刷新，不存在只更新第一行、下面行保留旧画面的情况。终端高度不足时仅显示能放下的活动行，并明确显示“另 N 个活动线程未显示”。

- 第一行：总进度条、百分比、已完成/总大小、平滑总速率、预计剩余时间。
- 以下每个活动传输线程一行：线程编号、仅文件名、文件进度条、百分比、已写/文件大小、文件速率、该文件 ETA。
- 文件名只显示 basename，并按终端宽度自适应裁剪到**固定长度**：保留最后的扩展名，剩余预算按头尾各半分配、中间以 `…` 省略；若扩展名本身过长则忽略扩展名、对整个文件名做头尾各半裁剪。
- **整表列宽固定**：各列宽度只由终端宽度决定，与文件名长度无关，因此文件名频繁变化不会引起表格重排或界面跳动。
- 进度口径：分母为全部待传文件完整大小；有效续传前缀在启动时即计入完成（校验失败回退时相应回退）；速率只统计本次新写入字节；ETA 使用约 3 秒平滑速率，速度未知时显示 `--:--:--`。
- 暂停时停止速率统计与显示（速率显示 `--`、ETA 显示 `--:--:--`），恢复后清空平滑状态，用恢复后的新样本重新预热计算。
- 正在重试的文件在行首显示 `↻已重试/总尝试`（如 `↻2/3`），成功后清除标记。
- 非 TTY 输出不启动实时仪表盘，也不读取按键；仍输出彩色阶段与最终汇总。

### 按键

仅在传输阶段、且标准输出和标准输入都是 TTY 时生效。

| 按键 | 功能 |
| --- | --- |
| 空格 | 运行中第一次按：提示等待当前文件完成再暂停，不再派发新文件；等待期间再按一次：当前文件在下一个数据块边界立即暂停。已暂停时按空格继续，并恢复先前档位 |
| `S` | 循环切换档位：自动 → 全速 → 中速 → 低速 → 自动 |
| `↑` / `↓` | 手动增减并发线程数（1 到上限，每次 ±1）；进入手动模式后自动调度逻辑停用，按 `S` 切换速度档位即恢复自动控制 |
| `H` 或 `?` | 打开/关闭按键与状态帮助 |
| `Q` | 第一次按进入取消确认；再按一次 `Q` 才取消剩余任务并保留断点与有效续传进度；其他键撤销确认 |
| `Esc` | 关闭帮助、撤销取消确认，或取消尚未生效的“等待当前文件完成”暂停请求 |
| `Ctrl-C` | 强制中断；有效检查点保留，下次从检查点继续 |

## 速度档位与保护

启动默认是**自动**档，先以较小并发起步，每个监控窗口将并发加 1，直到达到最大并发（由资源预算与 `--jobs` 决定）或没有排队任务；不再因单步吞吐提升不明显而停止或回退。校准期间持续记录最高平滑吞吐及对应并发作为 `peak_rate` 与 `peak_workers`，之后中速/低速的限速按该峰值动态计算，不使用固定限速常数。

| 档位 | 并发 | 整体限速 | 系统保护 |
| --- | --- | --- | --- |
| 自动 | 校准期逐级增加到上限或队列清空；校准结束后采用 `peak_workers`，有压力时逐级降低，恢复后逐级回升（不超过 `peak_workers`） | 不限速 | 连续两个窗口 CPU ≥ 75%、可用内存 < 15% 或磁盘活动时间 ≥ 85% 时降低并发；CPU ≤ 55%、内存 ≥ 15% 且磁盘活动 ≤ 60% 连续两个窗口后恢复 |
| 全速 | 校准期逐级增加到上限或队列清空；校准结束后采用 `peak_workers`（不再自动增加/降低并发） | 不限速 | **完全忽略** CPU、内存与磁盘活动保护 |
| 中速 | `max(1, peak_workers // 2)` | `peak_rate × 50%` | 不启用自动负载保护，按固定并发与整体限速运行 |
| 低速 | `1` | `peak_rate × 10%` | 不启用自动负载保护，单线程运行 |

- 限速是**所有传输线程合计**的令牌桶速率，只限制新写入字节；续传前缀的校验读取不计入限速。
- 若在校准完成前切到中速/低速，选择会被记住，校准继续，结束后立即应用相应并发与限速；界面的状态会标明“校准中/待校准后生效”。
- 磁盘活动时间优先读取系统计数器：Windows 使用 PDH `\PhysicalDisk(_Total)\% Idle Time`，Linux 使用 `/proc/diskstats` 的 `io_ticks`。读取不可用时安全退化，不影响传输；全速档不使用这些计数器，也不受保护限制。
- 自动档的 CPU/内存/磁盘保护只作用于传输并发；`--jobs` 仍是额外的硬上限。

## 安全与一致性

- **内容判定**：BLAKE3 32 字节摘要。默认缓存仅在 `kind`、`size`、`mtime_ns`、`ctime_ns` 一致且记录的 file_id 相符时复用（任一方缺少 file_id 时回退旧三项）；刻意保持全部缓存元数据不变的内容变化需用 `--rehash` 才能发现。
- **源端只读**：除 `SRC/.qfs` 的状态目录（哈希表、建表临时文件、进程锁）外，qfs 不写入、不修改任何源文件。源目录必须可创建 `.qfs`；只读源盘会报错。
- **哈希表**：每端独立 SQLite；建表先写临时数据库再原子替换。`meta` 保存模式版本、角色、`rules_json`、`rules_sha256`、版本、时间；schema v2 还为每个条目保存 `ctime_ns` 与 `file_id` 缓存指纹。`qfs hash` 与默认 `sync` 刷新遇到 v1 表会自动重建；其他读取入口会提示需要重新哈希。
- **目录**：根目录必须是真实目录；相同、父子嵌套或重叠挂载的根会被拒绝。并发运行用 `.qfs/lock` 非阻塞独占锁互斥。
- **特殊项**：符号链接、目录联接、其他重解析点及非普通文件不跟随、不复制、不删除，只警告并作为类型冲突障碍记录。
- **规划冲突**：同一路径两端类型不同，或目标为特殊项，默认在写入任何目标文件前中止整次同步。
- **删除确认**：`--delete` 只按目标哈希表明确列出的多余文件删除，再自底向上尝试移除空目录；含被排除内容、特殊项或新内容的目录保留并说明。类型障碍只有在 `--delete --force` 且确认后才移入 `.qfs/quarantine/<run-id>` 隔离；全部传输成功后才清除隔离区，任何失败都会保留隔离区并报告路径。若同时启用 `--no-quarantine`，冲突项在传输前被永久删除而不保留隔离副本；CLI 确认文案会明确警告不可恢复，向导则在确认框中显示“直接删除冲突项（不隔离）”及无隔离副本警告。
- **隔离内容限制**：若冲突目录含被排除项、特殊项、不可读项或未纳入删除计划的内容，则不能安全隔离或直接删除，同步报错而不清除；`--no-quarantine` 在删除过程中还会再次校验每项仍属于快照计划且类型未变，发现链接、特殊项或计划外内容立即停止。
- **原子传输**：写目标端 `.qfs/partial/<job>.part`，边写边算 BLAKE3；每 32 MiB 或约 2 秒先 `fsync` 临时文件，再原子写进度 JSON；最终摘要必须等于计划源摘要，随后设置源 `mtime` 并原子替换目标，目标路径从不暴露半成品。
- **续传**：恢复时校验任务键、路径、摘要、大小和进度；多余尾部截回检查点，缺失/损坏则从头开始。续传会只读回读前缀并送入哈希器，最终摘要同时校验旧前缀与新内容；若前缀校验导致摘要不符，丢弃并从零重试一次。源文件在规划后变化（大小/内容）会跳过并保留既有目标，不擅自覆盖。
- **失败策略**：单文件自动重试（指数退避加抖动）；重试耗尽后警告一次并跳过，其他文件继续。任何文件失败或取消都会跳过镜像删除，并保留有效续传进度与隔离区。下次运行自动清理不再对应待办任务的孤立续传文件。
- **中断/取消**：退出码 130；已完成的原子替换保留，目标哈希表会更新已完成项；源变化、读写失败等保留原目标。

## 退出码

| 退出码 | 含义 |
| --- | --- |
| `0` | 成功或无事可做 |
| `1` | 存在文件传输/删除失败、被跳过或哈希表更新失败 |
| `2` | 参数、根目录、哈希表、预检、冲突或删除确认错误 |
| `130` | 用户取消、中断或 `Ctrl-C` |

## 测试与验收

自动测试可由 AI 代跑并定位修复失败（当前项目已授权）；也可在本地终端自行执行。运行前必须显式指定测试目录（建议使用内存盘 `R:`，避免消耗 SSD 写入寿命）。如果既未通过环境变量传入、也未手动指定，pytest 会在运行任何测试前终止并提示（退出码 `4`）。

方式一：环境变量（`QFS_TEST_DIR`，别名 `QFS_TEST_TMP`）：

```powershell
$env:QFS_TEST_DIR = "R:\qfs-test-tmp"
uv run pytest -p no:cacheprovider
```

方式二：手动指定（`--basetemp`，优先级高于环境变量）：

```powershell
uv run pytest --basetemp=R:\qfs-test-tmp -p no:cacheprovider
```

- 测试根目录与每个用例的 `tmp_path` 会自动创建；各用例所需的测试文件均由测试代码自动生成在该目录下，不再落到系统临时目录。
- **只有全部测试通过**（无失败/错误）时，pytest 退出前才会自动递归清理整个测试目录，并在末尾输出清理结果；存在失败、错误、取消或未收集测试时会保留目录与测试文件，并输出保留路径以便排查。
- 安全校验：测试目录不能是磁盘根目录、当前工作目录或其上级、用户主目录或其上级、普通文件，也不能是符号链接、联接或重解析点；绝对路径的每个已存在祖先都会在 `resolve()` 跟随链接之前用 `lstat` 逐级检查，清理前再次复核父链。已存在的非空目录仅允许只包含 `test_*` 条目（pytest 旧临时目录），否则终止测试以避免误删。

仓库包含 `tests/` 下的排除、规划、SQLite 角色/缓存、可移植快照编解码与目标端路径规则、终端转义净化与安全渲染、跨 profile/URI/快照/表/规划/Agent 执行的统一相对路径规则、配色、档位控制器与逐级至上限的并发校准、暂停阶段、文件名定长与仪表盘固定列宽布局、并发手动调整、重传状态提示、续传/覆盖安全、确认删除、冲突隔离与 `--no-quarantine` 直接删除、失败跳过删除、语言探测/递归翻译目录完整性与本地化帮助、计划翻页器的换行/滚动状态/缩放锚点/帮助覆盖/`--no-pager`，会话存储/搜索筛选排序/选项模式/重命名，向导 TUI 语言与首页/会话列表/新建/配置冒烟及执行确认/冲突自动启用/不隔离直接删除，以及设备身份、私有状态权限/重解析点约束与信任存储、文件身份 TOCTOU 校验（`safeio`，含 Windows 句柄校验、8.3 短路径归一与注入符号链接竞态）、帧/消息分片重组与上限、URI 解析、TLS 1.3 + SPAKE2 一次性配对（含错码、重放、过期、证书不匹配、未受信任客户端、按来源失败预算与畸形请求限流）、能力协商/心跳/连接与重组限额/信任撤销、agent 配置/根目录/审计及审计链校验/轮转/篡改/并发、远端哈希/计划/`--dry-run`/`--use-existing-tables`/权限与规则错误/锁占用，远端实际推送（多文件并发/空文件/目录/覆盖/镜像删除）、冲突隔离与 `--no-quarantine`、不安全障碍拒绝、失败/断线保留执行记录与隔离区、检查点续传偏移、基线过期/计划不匹配/根锁占用、向导远端目标与配对/允许根与权限显示/远端目录浏览/确认执行/权限拒绝/过期基线/恢复/临时退出、离线签名快照导出/验签导入/篡改拒绝/未知设备与过期提示/重复导入/导入区管理/离线规划与规则及角色校验、构建工具路径/命令/清理/安全校验/隔离环境冒烟验证与产物组织、版本与 tag 映射、动态包元数据、`--version` 构建信息、双语更新日志/发布说明/README/SECURITY 一致性守卫、发布工具 `prepare` 迁移与骨架生成/`verify`/签名 tag 前置条件/构建产物元数据与校验和、工具统一入口、演示树场景与安全清理、`devtool` 状态/已合并分支/文本卫生/签名头/allowlist 与 web-flow 策略/临时 GPG 集成/GPG 健康检查、证书有效期与告警、快照严格信任/过期开关、结构化日志/脱敏/健壮性异常收窄、固定种子协议与路径 fuzz 边界、构建锁定与校验和边界、GitHub 工作流与社区配置断言、四语言帮助，服务端目录分页/表快照/规则限额，和测试目录选择、安全校验（含对任意已存在祖先的注入重解析属性、目录符号链接与 Windows 联接检查）、自动清理（含 Windows 只读 Git 对象）与 `tmp_path` 落点等测试（当前 289 项）。AI 可代跑测试套件并定位修复失败，但性能/磁盘压力基准、真实大文件同步、真实双机网络传输与真实 TTY 交互验收仍由人工执行；提交前仍做 `--help` 启动检查和 Git 签名核验。建议另在临时目录用少量小文件手工验证真实热键、终端缩放、向导全流程、断点续传，以及两台设备的本机回环/局域网配对、远端哈希与加密推送同步。

维护与验收工具集中在 `tools/`（详见 [tools/README.md](tools/README.md)）：既保留 `python tools/<脚本>.py` 的直接调用，也提供统一入口 `python -m tools <build|release|demo|devtool> [参数...]`，并统一退出码约定（0 成功 / 1 检查失败 / 2 参数或确认缺失 / 130 中断）。

- **演示树**：`python tools/make_demo_tree.py --root R:/qfs-pager-demo [--scenario pager|wizard|resume] [--seed N]` 生成 `src`/`dst` 与 `.qfs-demo-root.json` 标记（`pager` 为默认长路径计划演示 5 相同/10 新增/10 覆盖/12 多余/18 冲突；`wizard` 为小规模向导演示；`resume` 为少量确定性二进制文件便于断点续传演示，总量约 2 MiB）。工具只创建目录结构，不生成哈希表；`--clean` 仅清理带合法标记且无链接/重解析点的演示根，标记缺失或不匹配一律拒绝，非空未标记目录不会被删除。
- **仓库维护**：`python tools/devtool.py status [--json]` 查看分支/工作树/上游/最近 tag/已合并与未合并分支；`merged-branches [--base main] [--prune --yes]` 默认 dry-run 列出已合并分支，实际删除需同时加 `--prune --yes`（仅 `git branch -d`）；`check-text [--path ...]` 只读报告 UTF-8/BOM/孤立 CR/混合行尾/尾随空白/末尾换行问题（二进制跳过）；`check-signatures [--base REV] [--limit N] [--crypto] [--mode pr|main --allowed-signers-file PATH]` 检查 `gpgsig` 头并在 `--crypto` 下通过 `git verify-commit --raw` 验签；严格模式按可信 base allowlist 核对 `VALIDSIG` 指纹，并限制 web-flow 密钥仅用于合并提交或 Dependabot 提交；`gpg-health` 检查 `gpg`/`gpgconf` 并可给出 `gpgconf --kill gpg-agent keyboxd` 恢复提示。
- **构建与发布增强**：`python tools/release.py verify --dist DIR` 额外校验 `qfs` wheel/sdist 的文件名与内嵌元数据版本；`python tools/release.py checksums --dist DIR [--write | --check]` 输出、原子写入或校验 `SHA256SUMS.txt`；仅接受顶层普通文件，校验会拒绝额外文件、子目录、链接/重解析点、重复或非顶层清单条目以及缺失/哈希不匹配。
- 工具测试纳入 pytest（`test_build_tool.py`、`test_release_tool.py`、`test_demo_tree.py`、`test_devtool.py`、`test_tools_entry.py`），使用 `tmp_path`、临时 Git 仓库与 `monkeypatch`，不依赖真实私钥、不运行磁盘压力基准；测试目录清理兼容 Windows 上 Git 对象文件的只读属性。

## 已知边界

- 跨设备同步分阶段计划中的阶段 1–4 均已实现：配对、远端本机哈希、快照交换、只读计划与 `--dry-run` 预览，经 TLS 1.3 单连接的流式推送写入、覆盖、删除、冲突隔离与检查点续传，向导内配对、远端目标/允许根/子路径选择、权限显示与远端预览/执行/暂停恢复，以及签名 `.qfsnap` 离线快照导出、导入与 `qfs plan` 离线比较。本地路径同步保持原有能力。
- 不保存/同步 ACL、权限位、隐藏属性、稀疏布局；只同步文件内容，并在写入时设置源修改时间。
- 链接、联接与重解析点不自动同步或删除，需要人工处理。
- 单文件不拆块并行；文件级并发，单个大文件的 BLAKE3 哈希通过校验后的描述符顺序计算（不再使用 memory map）。
- 实时仪表盘与热键要求 TTY；重定向/管道场景只有普通彩色文本输出。
- 统计缓存存在已知理论盲区，对不可信或刻意保持大小与时间的变更请使用 `--rehash`。
- 磁盘活动保护依赖系统计数器；取不到数值时自动只使用 CPU/内存指标与吞吐自适应。

## 许可证

Copyright 2026 ProgrammerMAX。

本项目以 Apache License 2.0 授权；你可以在遵守该许可证的前提下使用、修改与分发本项目。完整条款见根目录 [LICENSE](LICENSE)，所有源码、测试与脚本文件头部均已注入相应许可证声明。
