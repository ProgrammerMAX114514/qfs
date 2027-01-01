# 更新日志

本文件记录 qfs 的重要变更。

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，包元数据使用 PEP 440 规范版本（`0.1.0b2`），Git 发布标签采用 `0.1.0-beta.2` 这类形式。

## [Unreleased]

### Changed

- 发布工作流的产物行动作更新为固定完整 SHA 的 `actions/upload-artifact` v7.0.2 与 `actions/download-artifact` v8.0.2，并同步工作流契约测试与文档。

## [0.1.0-beta.3] - 2027-01-01

### Added

- 客户端与 agent 支持能力协商与心跳；配对失败按来源隔离预算，畸形请求按来源令牌桶限流，并新增 `rate_limited` 配对错误。
- 可通过 `QFS_NET_LIMITS` 配置网络限额（连接上限、TLS 握手超时、会话与执行空闲超时、RPC 与长操作截止时间、心跳间隔、发送停滞超时与旧版 agent 超时）。
- 跨进程信任快照：被撤销的客户端会从活跃会话断开并在执行检查点被拒绝；信任状态不可读或损坏时按失败关闭处理。
- 新增 `qfs agent audit verify`，校验 agent 审计链（仅在锁内恢复尾部未完成行）并报告当前/上一段记录数，发现篡改或损坏时报告错误。
- 远端目录列表支持稳定的游标分页（`limit`/`cursor`，1–10000 条），返回 `next_cursor` 与 `truncated`；向导远端目录浏览器按需加载后续页。
- 表快照响应超过限制时返回新的 `snapshot_too_large` 远端错误，而不再是一般性表错误。

- `hashes-*.sqlite3` schema v2 为每个条目保存 `ctime_ns`/`file_id` 缓存指纹；`qfs hash` 与默认 `sync` 会自动重建旧 v1 表，其他读取入口会提示需要重新哈希。
- `qfs plan`（含远端规划）与 `qfs snapshot import` 新增 `--require-trusted-snapshot` 与 `--reject-expired-snapshot`；严格信任在加载时按当前本机身份与已配对设备重新计算，信任状态不可读时按失败关闭处理。
- 新设备证书默认有效期 730 天（`QFS_IDENTITY_VALIDITY_DAYS` 或 `validity_days`，1–3650 天）；旧 10 年证书继续接受，不会自动轮换身份；临近过期或已过期的证书会在 Agent 启动、peer list 命令与首次客户端会话时告警。
- 可选结构化 JSON 日志：`QFS_LOG_LEVEL`/`QFS_LOG_FILE`/`QFS_LOG_MAX_BYTES`，支持关联 ID、路径哈希、密钥/PEM/配对码/载荷脱敏、私有权限、轮转，以及失败时告警一次并禁用而不阻塞主流程。
- 严格提交签名校验：`devtool check-signatures --crypto --mode pr|main --base ... --allowed-signers-file ...` 通过 `VALIDSIG` 指纹核对可信 base allowlist，web-flow 密钥仅允许合并提交与 Dependabot 提交；新增 `.github/gpg-allowed-signers`、`.github/gpg-web-flow.asc`、固定完整 SHA 的工作流 action 与按周分组的 Dependabot 更新。

### Changed

- agent 全局与按 IP 限制并发连接（另限配对连接），启用有界 TLS 握手与空闲看门狗，串行化套接字读写以安全复用连接，并断开被撤销或不受信任的会话；不支持心跳协商的旧客户端仍可工作，但受空闲超时约束。
- 协议限制每个流与总的未完成消息重组缓冲；配对通道使用更严格的帧与消息上限。
- 执行清理与文件替换检查协作式取消检查点，中止或断线时释放根锁且不会产生部分删除。
- 相对路径校验统一覆盖本地扫描、快照、哈希表、规划、URI 解析与 agent 执行：所有平台均拒绝 C0/C1/DEL 控制字符、绝对路径、空段或 `.`/`..` 段、任意 `.qfs` 段（大小写无关；根 `.qfs` 忽略，嵌套保留名称在扫描时警告并跳过，而快照、表、规划与 URI 直接拒绝）以及超过 32768 个 UTF-8 字节的路径；Windows 专属规则（非法字符、尾随空格/点、保留设备名）仅作用于 Windows profile 与严格 URI 子路径。远程 URI 子路径在所有平台保持严格，而 agent 按本机文件系统 profile 校验解析后的子路径；POSIX 特殊名称仍可用于本地 `posix` 表与快照，但发往 Windows 目标或通过远端 URI 时会被拒绝。
- 私有状态按失败关闭处理：Windows 上状态目录与身份目录拒绝目标自身或任意已存在祖先的重解析点，拒绝不支持持久 ACL 的卷，`icacls` 失败会报错，私有文件通过校验后的句柄读取；POSIX 保留最终组件的 `O_NOFOLLOW` 检查，并允许 `/tmp` 等系统父级符号链接。
- 文件读写打开时校验身份：哈希、本地传输与远端上传均从校验后的描述符读取（POSIX `openat`/`O_NOFOLLOW`，Windows 句柄最终路径与属性校验），落盘提交前复核父链与父目录身份，目录创建、隔离移动与删除前先复核父链。
- agent 审计日志采用 HMAC-SHA256 链、签名 head、私有密钥文件、跨进程锁、完整写循环、带校验的轮转与 legacy 锚点，以及锁内尾行恢复；`exec_begin` 在清理前写入，收尾前预写 `exec_finish` 后才执行表更新、删除、隔离区清理与记录移除，审计失败会保留状态。
- 远端目录列表、快照与规则均设上限：目录列表使用有界内存堆扫描（仍完整遍历目录一次）与游标分页（旧式全量客户端上限 10000 条），过大的表快照在导出前被拒绝，规则最多 512 条、每条 1024 字符、总计 65536 个 UTF-8 字节；审计记录写入前校验目标别名与子路径。

- 构建与发布供应链固定且隔离：`build-system.requires` 与 build 依赖组同时固定 `hatchling==1.33.0`，`tools/build.py` 通过 `UV_PROJECT_ENVIRONMENT` 与 `uv sync --frozen --no-dev --group build` 使用锁定环境，`uv build --no-build-isolation` 构建发行包，校验和校验仅允许顶层普通发布文件（拒绝额外文件、目录、链接、重复或嵌套清单条目），Release 拆分为只读构建 job 与最小权限 `contents: write` 发布 job（`gh release create --verify-tag`），所有 GitHub Actions 固定完整 SHA。
- server、execution、audit、identity、pairing、client dispatcher、execution client、hashing 与 remote sync 中的高风险宽泛异常已收窄或记录上下文；不再吞掉 `BaseException`，意外异常会传播，同时保留用户可见边界。
- 开发工具固定 `ruff==0.17.8` 并配置 `E4,E7,E9,F,BLE`（仅对 legacy 文件清单忽略 `BLE001`，已审查边界显式标注），修复未使用导入/变量与延迟求值注解缺失的 `threading` 导入，CI 增加 lint 步骤，并新增固定种子 200 轮协议/路径边界 fuzz 测试且缓冲区保持有界。
- 更新安全态势、部署暴露面、Windows ACL/跨平台人工核验清单、外部贡献者密钥登记流程与发布/CI 工作流文档（`docs/security-posture.md`、README/SECURITY、发布清单、CONTRIBUTING）。

### Fixed

- 发布资产暂存只从 `dist/python` 复制 wheel 与 sdist，uv 生成的 `.gitignore` 不再作为 Release 资产上传。
- 未受信任客户端 TLS 拒绝测试兼容 Windows 回环下连接在首次发送或接收阶段被重置的情况。
- 控制台输出、计划、确认提示、远端警告/错误、快照与 agent 命令行动态字段，以及向导/翻页器中的动态文本在渲染前统一净化：C0/C1 控制字符、ESC/OSC/CSI 序列、换行与双向覆盖符均以安全转义显示，仅输出 qfs 自身调色板 SGR 序列，翻页器与向导不会把数据解析为 ANSI。
- 测试目录校验在解析前用 `lstat` 逐级检查所有已存在祖先，清理前再次复核父链，拒绝符号链接、目录联接及其他重解析点，避免配置为链接的测试目录导致链接目标被清理。

- 在句柄路径比较前用 `GetLongPathNameW` 展开 Windows 8.3 短路径，短 `TMP` 或状态目录根下的哈希与审计状态不再因句柄路径不匹配而失败。

## [0.1.0-beta.2] - 2026-12-26

### Added

- 统一维护入口 `python -m tools`（`build`、`release`、`demo`（别名 `make-demo-tree`）、`devtool`），并保持直接运行脚本兼容。
- 仓库维护工具 `tools/devtool.py`：仓库状态、已合并分支列出与安全清理、只读文本卫生检查、提交签名头检查与 GPG 健康检查。
- 演示树场景（`pager`、`wizard`、`resume`）、可复现种子、标记文件与仅清理带标记演示根的 `--clean`。
- 发布工具增强：`verify --dist` 校验 wheel/sdist 元数据版本，`checksums` 写入或校验 `SHA256SUMS.txt`。
- 公开仓库文档与自动化：英文主 README 与中文译本、双语 CONTRIBUTING/SECURITY、NOTICE、AGENTS.md、双账号审查流程、Issue/PR 模板、CODEOWNERS、GPG 公钥以及 GitHub Actions CI 与 Release 工作流。
- 元数据与社区文件：项目 URL、作者、关键词、分类器、`.gitattributes` 行尾规则与更多 Git 忽略项。

### Changed

- 文档守卫同时校验英文与中文 README 版本行；`tools/release.py prepare` 在迁移时同步维护 CHANGELOG 末尾 compare 链接定义。

## [0.1.0-beta.1] - 2026-12-25

### Added

- 远端哈希进度回传：agent 通过既有 TLS 连接推送扫描、哈希与完成状态，发送端显示源端/目标端双端哈希进度（含速率与 ETA）。
- 远端目标两端哈希并行：源端表与 agent 端目标表同时建立，远端失败或发送端取消会立即中止另一侧。
- 传输手动并发：方向键增减工作线程数，手动模式下停用自适应调度，按 `S` 切换速度档位即恢复自动控制。
- 稳定的仪表盘布局：列宽只由终端宽度决定，文件名裁剪为固定长度——保留最后扩展名，其余预算按头尾各半分配。
- 重传状态提示：正在重试的文件在仪表盘行首显示尝试次数（如 `2/3`）。

### Changed

- 远端哈希 RPC 新增 `hash_progress` 控制帧，发送端需连接同版本或更新版本的 agent 才能看到远端哈希进度。

## [0.1.0-beta] - 2026-12-25

### Added

- 基于 BLAKE3 的单向增量同步：各端独立 SQLite 角色哈希表与元数据缓存、Git 风格排除规则、原子传输、重试与 32 MiB 检查点续传。
- Rich 传输仪表盘：暂停/继续、速度档位、帮助、取消、计划翻页器与有界并发工作线程。
- Textual 交互式向导：多会话持久化、重命名/搜索/筛选/排序、远端目标选择、内嵌配对、允许根内目录浏览与权限显示。
- 跨设备加密同步：Ed25519 设备身份、一次性配对码 + SPAKE2、TLS 1.3 双向认证、前台 agent、根权限与审计、远端哈希/规划/推送传输，以及签名离线 `.qfsnap` 快照。
- 四语言界面（`en_US`、`zh_CN`、`zh_TW`、`zh_HK`）、本地化命令帮助与错误，以及显式 pytest 测试目录机制与全通过后自动清理。
- 版本与发布基础体系：单一 `__version__` 来源、动态包元数据、带可选 Git 构建信息的 `--version`、中英双语更新日志与发布说明、发布校验工具，以及可复现的免 Python 单文件/普通目录构建流程。

### Changed

- 并发校准改为逐级增加至最大并发或队列清空，不再因吞吐增益不足阈值而提前停止，同时记录最高吞吐与对应并发。
- 可移植快照与目标端路径规则支持跨设备比较，无需搬运 SQLite 表，也无需经网络重新读取文件内容。

### Fixed

- 修复计划翻页器的 PageDown/VT 按键处理，以及本地同步中类型冲突隔离项的传输调度问题。
- 修复 Windows 前台 agent 按 Ctrl+C（msvcrt `\x03`）无法退出，以及私有状态二进制写入在 Windows 被追加换行字节的问题。

[Unreleased]: https://github.com/ProgrammerMAX114514/qfs/compare/0.1.0-beta.3...HEAD
[0.1.0-beta.3]: https://github.com/ProgrammerMAX114514/qfs/compare/0.1.0-beta.2...0.1.0-beta.3
[0.1.0-beta.2]: https://github.com/ProgrammerMAX114514/qfs/compare/0.1.0-beta.1...0.1.0-beta.2
[0.1.0-beta.1]: https://github.com/ProgrammerMAX114514/qfs/compare/0.1.0-beta...0.1.0-beta.1
[0.1.0-beta]: https://github.com/ProgrammerMAX114514/qfs/releases/tag/0.1.0-beta
