# 更新日志

本文件记录 qfs 的重要变更。

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，包元数据使用 PEP 440 规范版本（`0.1.0b2`），Git 发布标签采用 `0.1.0-beta.2` 这类形式。

## [Unreleased]

### Added

- 客户端与 agent 支持能力协商与心跳；配对失败按来源隔离预算，畸形请求按来源令牌桶限流，并新增 `rate_limited` 配对错误。
- 可通过 `QFS_NET_LIMITS` 配置网络限额（连接上限、TLS 握手超时、会话与执行空闲超时、RPC 与长操作截止时间、心跳间隔、发送停滞超时与旧版 agent 超时）。
- 跨进程信任快照：被撤销的客户端会从活跃会话断开并在执行检查点被拒绝；信任状态不可读或损坏时按失败关闭处理。

### Changed

- agent 全局与按 IP 限制并发连接（另限配对连接），启用有界 TLS 握手与空闲看门狗，串行化套接字读写以安全复用连接，并断开被撤销或不受信任的会话；不支持心跳协商的旧客户端仍可工作，但受空闲超时约束。
- 协议限制每个流与总的未完成消息重组缓冲；配对通道使用更严格的帧与消息上限。
- 执行清理与文件替换检查协作式取消检查点，中止或断线时释放根锁且不会产生部分删除。
- 相对路径校验统一覆盖本地扫描、快照、哈希表、规划、URI 解析与 agent 执行：所有平台均拒绝 C0/C1/DEL 控制字符、绝对路径、空段或 `.`/`..` 段、任意 `.qfs` 段（大小写无关；根 `.qfs` 忽略，嵌套保留名称在扫描时警告并跳过，而快照、表、规划与 URI 直接拒绝）以及超过 32768 个 UTF-8 字节的路径；Windows 专属规则（非法字符、尾随空格/点、保留设备名）仅作用于 Windows profile 与严格 URI 子路径。远程 URI 子路径在所有平台保持严格，而 agent 按本机文件系统 profile 校验解析后的子路径；POSIX 特殊名称仍可用于本地 `posix` 表与快照，但发往 Windows 目标或通过远端 URI 时会被拒绝。

### Fixed

- 发布资产暂存只从 `dist/python` 复制 wheel 与 sdist，uv 生成的 `.gitignore` 不再作为 Release 资产上传。
- 未受信任客户端 TLS 拒绝测试兼容 Windows 回环下连接在首次发送或接收阶段被重置的情况。
- 控制台输出、计划、确认提示、远端警告/错误、快照与 agent 命令行动态字段，以及向导/翻页器中的动态文本在渲染前统一净化：C0/C1 控制字符、ESC/OSC/CSI 序列、换行与双向覆盖符均以安全转义显示，仅输出 qfs 自身调色板 SGR 序列，翻页器与向导不会把数据解析为 ANSI。
- 测试目录校验在解析前用 `lstat` 逐级检查所有已存在祖先，清理前再次复核父链，拒绝符号链接、目录联接及其他重解析点，避免配置为链接的测试目录导致链接目标被清理。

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

[Unreleased]: https://github.com/ProgrammerMAX114514/qfs/compare/0.1.0-beta.2...HEAD
[0.1.0-beta.2]: https://github.com/ProgrammerMAX114514/qfs/compare/0.1.0-beta.1...0.1.0-beta.2
[0.1.0-beta.1]: https://github.com/ProgrammerMAX114514/qfs/compare/0.1.0-beta...0.1.0-beta.1
[0.1.0-beta]: https://github.com/ProgrammerMAX114514/qfs/releases/tag/0.1.0-beta
