# qfs 安全态势与人工核验清单

> 整理日期：2027-01-02（`0.1.0-beta.3` 发布后复核）。当前发布：`0.1.0-beta.3`（标签对象 `e37b7f95` → 合并提交 `84bda6d6`）；复核时 `main` 为 `9ed1c717`（PR #10 升级 artifact actions）。
> 本文件记录可复核的部署边界、仓库设置证据与必须人工执行的核验项；自动化测试覆盖范围见 `README.md` / `README.zh-CN.md`。`0.1.0-beta.3` 发布时第 5 节人工清单尚未完成，发布后复核结果见对应小节。

## 1. 监听暴露与网络边界

- **默认监听**：`qfs agent` 默认只监听 `127.0.0.1:7443`，不暴露到局域网；无 UDP 广播、无自动发现、无自动重连。
- **跨设备使用**：需要显式监听局域网/指定网卡地址（例如 `qfs agent --listen 192.168.1.20:7443`）并在主机防火墙仅放行可信网段访问 TCP 7443；不要将端口直接映射到公网或不可信网络。
- **传输与身份**：TLS 1.3 双向认证（mTLS）+ 一次性配对码（5 分钟、单次使用）+ SPAKE2；配对尝试按规范化来源地址与邀请隔离预算，畸形请求按来源令牌桶限流（`QFS_NET_LIMITS` 可收紧连接/握手/空闲/发送超时等限额）。
- **根权限**：按允许根配置 `ro` / `rw` / `full`；删除、覆盖冲突、隔离区清理仅在 `full` 下执行，`ro` 允许在根内写 `.qfs` 元数据、表与锁。
- **建议上线前核对**：
  - `qfs agent config show` 确认监听地址与根权限；
  - `qfs agent peer list` 确认仅保留已配对设备；
  - 防火墙/安全组只允许受信管理网段访问监听端口；
  - 状态目录 `QFS_AGENT_STATE_DIR` / `QFS_CLIENT_STATE_DIR` 位于 NTFS（或 POSIX 私有权限路径），且不位于共享/重解析点路径下。

## 2. 分支保护与仓库设置证据

**最近一次由 `gh api` 核对：2027-01-02（发布后复核，核对时 `main` = `9ed1c717`；`0.1.0-beta.3` 发布前尚未重查，以下命令应在每次发布前重跑并记录结果）。**

```bash
gh api repos/ProgrammerMAX114514/qfs/branches/main/protection
gh api repos/ProgrammerMAX114514/qfs --jq '{allow_merge_commit,allow_squash_merge,allow_rebase_merge,delete_branch_on_merge,allow_auto_merge,security_and_analysis}'
gh api repos/ProgrammerMAX114514/qfs/collaborators --jq '.[] | {login, permissions}'
gh api repos/ProgrammerMAX114514/qfs/actions/workflows --jq '.workflows[] | {name,path,state}'
```

预期字段（2027-01-02 核对值）：

| 项目 | 期望值 |
| --- | --- |
| `required_status_checks.strict` | `true` |
| `required_status_checks.contexts` | `["Verify and test"]` |
| `required_pull_request_reviews.required_approving_review_count` | `1` |
| `require_code_owner_reviews` | `true` |
| `dismiss_stale_reviews` | `true` |
| `require_last_push_approval` | `true` |
| `enforce_admins` | `true` |
| `restrictions` | `null` |
| `allow_force_pushes` / `allow_deletions` | `false` |
| `required_linear_history` | `false` |
| 合并策略 | 仅 merge commit；关闭 squash/rebase、auto-merge；合并后删除分支 |
| 协作账号 | `@BuddyPRReviewer` 为 write 协作者（CODEOWNERS 审批生效） |
| 安全设置 | private vulnerability reporting、secret scanning、push protection、Dependabot security updates 开启 |

> 说明：GitHub 分支保护是双层防护的一部分；即使仓库设置被误改，CI 仍会对每个 PR / `main` 推送执行严格的签名、lint 与测试校验。

2027-01-02 发布后复核结果：上述分支保护字段、仓库合并策略（仅 merge commit、关闭 squash/rebase/auto-merge、合并后删除分支）、协作者（`ProgrammerMAX114514` admin、`BuddyPRReviewer` write）、工作流状态（CI/Release active）与安全设置（secret scanning、push protection、Dependabot security updates 启用；`private-vulnerability-reporting` 返回 `{"enabled": true}`，`vulnerability-alerts` 返回 204）均与预期一致。发布 tag `0.1.0-beta.3` 对象 `e37b7f95` 签名验证 `verified=true`，`main` HEAD `9ed1c717` 签名验证 `verified=true`；Release `506037407` 为 prerelease，含 5 个资产（wheel、sdist、single exe、win64 zip、`SHA256SUMS.txt`）。

## 3. 提交签名、CI 与发布供应链

- **提交签名验证**（`.github/workflows/ci.yml`）：
  - PR 检出 `github.event.pull_request.head.sha`（不使用 GitHub 合成合并提交），并抓取 base 提交；`main` 推送验证 `before..HEAD` 并确保 HEAD 被覆盖。
  - 可信维护者指纹来自 base 提交的 `.github/gpg-allowed-signers`（allowlist 合并前由 base 的 `.github/gpg-public-key.asc` 引导提取指纹）。
  - `devtool.py check-signatures --crypto --mode pr|main --base ... --allowed-signers-file ...` 通过 `git verify-commit --raw` 的 `VALIDSIG` 指纹判定：维护者密钥可签署任意提交；GitHub web-flow 指纹仅允许用于合并提交（≥2 parents）或 Dependabot 提交；其他非合并提交必须由 allowlist 内维护者密钥签名。allowlist 缺失、为空或格式非法一律失败关闭。
  - 维护者公钥与 web-flow 公钥导入独立 `GNUPGHOME`；Release tag 验签保持独立 keyring（仅 `.github/gpg-public-key.asc`），不导入 web-flow 或 allowlist。
  - web-flow 公钥包含 GitHub 旧 key（`5DE3E0509C47EA3CF04A42D34AEE18F83AFDEB23`）与当前 key（`968479A1AFF927E37D1A566BB5690EEEBB952194`）；Devtool 仅接受硬编码的两个指纹。
- **Actions 固定完整 SHA**（人工升级时需同步更新注释中的版本号与测试）：

  | Action | 固定版本 | Commit SHA |
  | --- | --- | --- |
  | `actions/checkout` | `v7` | `3d3c42e5aac5ba805825da76410c181273ba90b1` |
  | `astral-sh/setup-uv` | `v10.4.2` | `36300bab3f61b84e19f32b6bd26b7897f3c7e951` |
  | `actions/upload-artifact` | `v7.0.2` | `cf430e030ddbb5b0abf93d22962f4752f3646cd9` |
  | `actions/download-artifact` | `v8.0.2` | `9000827ccba6bdab643e8b6fd33ac0654aef8333` |

- **最小权限**：CI 工作流顶层 `permissions: contents: read`；Release 顶层 `contents: read`，仅 `publish` job 拥有 `contents: write`。
- **Release 构建/发布拆分**：`build` job（Windows，只读）校验签名 tag 与文档、运行测试、构建 wheel/sdist 与 PyInstaller 产物、生成并校验 `SHA256SUMS.txt`、上传 `qfs-release-assets` 与 `qfs-release-body` 工件；`publish` job（Ubuntu，`contents: write`）下载工件、用 `sha256sum -c SHA256SUMS.txt` 复核，再执行 `gh release create --verify-tag`（tag 含 `-` 时追加 `--prerelease`）。释放资产只允许顶层普通文件，校验和验证拒绝额外文件、子目录、链接/重解析点、重复或非顶层条目。
- **构建链固定**：`build-system.requires = ["hatchling==1.33.0"]` 与 `build` 依赖组同时固定 `hatchling==1.33.0`、`pyinstaller==6.22.3`（`uv.lock` 锁定）；`release.yml` 使用 `uv build --no-build-isolation`；`tools/build.py` 通过 `UV_PROJECT_ENVIRONMENT` + `uv sync --frozen --no-dev --group build` 按锁文件哈希安装隔离构建环境。
- **代码质量门禁**：dev 组固定 `ruff==0.17.8`；CI 运行 `ruff check src tests tools`（`E4,E7,E9,F,BLE`；`BLE001` 仅对旧模块清单与带注释的明确边界忽略）以及 `release.py verify`、完整 pytest、`devtool check-text`、严格签名校验。
- **依赖更新**：`.github/dependabot.yml` 每周按组更新 `github-actions` 与 `uv` 依赖，最多 5 个开放 PR；Dependabot 非合并提交由 web-flow 签名策略单独允许。

## 4. 数据与凭据生命周期

- **设备证书**：新生成 Ed25519 自签证书默认有效期 730 天（`QFS_IDENTITY_VALIDITY_DAYS` 或 `validity_days` API 可配置 1–3650 天）；旧 10 年证书继续接受；不会自动轮换既有身份。剩余 ≤30 天在 Agent 启动、`qfs peer list`、`qfs agent peer list` 以及首次客户端会话（每进程每证书一次）告警，过期设备证书在认证/配对/快照验签时被拒绝。轮换身份需重新配对。
- **快照**：`.qfsnap` 只签名完整性与来源，**不加密文件名或路径**；`qfs plan` 与 `qfs snapshot import` 提供 `--require-trusted-snapshot`（实时按本机身份 + `PeerStore` 重算可信，状态损坏/不可读 fail-closed）与 `--reject-expired-snapshot`（按当前时钟拒绝过期）；默认仍只警告。导入区不覆盖角色表，不自动清理过期快照。
- **哈希表缓存指纹**：`hashes-*.sqlite3` schema v2 记录 `ctime_ns`/`file_id`；缓存命中要求 `kind/size/mtime_ns/ctime_ns` 与 `file_id`（双方均有值时）一致，降低仅靠时间戳/大小被绕过的风险；v1 表在 `hash`/默认 `sync` 时自动重建，其他读取返回重建提示；`portable` 快照不携带新字段。
- **私有状态与文件身份**：状态目录/文件权限 fail-closed（POSIX `0700/0600`、Windows `icacls`、卷 ACL 不支持即拒绝）；Windows 目标与已存在祖先的链接/重解析点拒绝；文件读写经句柄最终路径归一（含 8.3 短路径）与父链 dev/ino 复核，防 TOCTOU。
- **结构化日志（可选）**：默认完全关闭（不产生 stderr/文件）。通过 `QFS_LOG_LEVEL`（`debug/info/warning/error/critical` 或 `off`）与 `QFS_LOG_FILE` 启用；`QFS_LOG_MAX_BYTES` 控制轮转阈值（默认 10 MiB，轮转为 `.1`）。JSON 行包含时间、级别、组件、事件、关联 ID 与异常类型/净化消息；路径字段及文本中的绝对路径经 SHA-256 截短，密钥/证书 PEM/配对码/令牌/载荷等敏感字段替换为 `[REDACTED]`，字节字段只记录长度。日志文件创建为 `0600`（Windows 私有 ACL），轮转后新建的活跃文件在写入前重新收紧权限；写入/轮转/权限失败仅向 stderr 告警一次并自动禁用，不阻塞主流程。无文件而显式开启时输出 JSON 行到 stderr。

## 5. 人工/平台核验清单

自动测试覆盖确定性代码路径、注入故障、固定种子 fuzz 与临时 GPG/键环；以下项目依赖真实平台或交互，必须在发布前人工核验。`0.1.0-beta.3` 发布时以下 11 项均未完成；2027-01-02 发布后已补做第 11 项 GitHub 取证，其余 10 项仍待人工核验，完成后请勾选并注明日期与环境。

- [ ] **Windows NTFS ACL**：`qfs agent`/客户端启动后，用 `icacls` 检查状态目录/文件仅当前用户可访问；`qfs agent audit verify` 与正常配对/同步通过。
- [ ] **Windows 非 NTFS / 非 ACL 卷**：将 `QFS_AGENT_STATE_DIR` / `QFS_CLIENT_STATE_DIR` 指向 FAT32/exFAT 或 subst/映射盘，确认拒绝且错误可操作（提示改到 NTFS）；不得存在静默降级开关。
- [ ] **Windows 重解析点/联接**：在状态目录或已存在父链放置联接/重解析点，确认拒绝；清理/删除路径不会跟随链接。
- [ ] **Windows 8.3 短路径**：使用 `C:\Users\PROGRA~1\...` 等短路径作为源根、状态目录与 `TEMP/TMP`，确认哈希、审计、同步均正常（句柄最终路径归一）。
- [ ] **Windows PDH 磁盘活动保护**：在可用与不可用 PDH 计数器的环境分别运行仪表盘，确认自动降级为 CPU/内存/吞吐适应且不崩溃。
- [ ] **POSIX ↔ Windows 路径规则**：POSIX 本地表/快照允许 `a:b`、`CON`、`foo.` 等名称，但发往 Windows 目标或作为远端 URI 子路径必须拒绝；快照按 profile 校验。
- [ ] **真实终端（TTY）**：验证仪表盘热键（空格暂停、S 档位、↑/↓ 并发、H 帮助、Q 二次确认、Esc）、翻页器、向导全流程与 `Ctrl+E`/`Ctrl+X`；用含控制字符/双向覆盖符的文件名确认不会注入终端转义。
- [ ] **真实双机大负载**：局域网两台 Windows 设备完成大目录哈希、差异推送、断线续传（检查点 32 MiB）、冲突隔离、镜像删除与撤销即时断开；确认速度/ETA/暂停恢复/重试计数显示正确。
- [ ] **PyInstaller 产物一致性**：`tools/build.py` 在干净提交上构建，确认单文件版与目录版 `--version`/`--help` 在无 Python 环境输出与源码版本一致，SHA-256 与发布资产一致。
- [ ] **日志文件权限与故障**：启用 `QFS_LOG_FILE` 后确认文件权限私有、轮转生效、日志不含路径原文/配对码/PEM/载荷；指向不可写路径时仅告警一次且业务继续成功。
- [x] **发布前 GitHub 取证**（2027-01-02 发布后补做，`0.1.0-beta.3` 发布前未完成）：重跑第 2 节 `gh api` 命令核对分支保护与仓库设置；确认严格签名步骤通过（含 allowlist 提取/引导逻辑）；确认 tag 由独立 keyring 验签、Release 资产经 `SHA256SUMS.txt` 校验后由 `publish` job 发布。核对结果见第 2 节。

## 6. 残余风险与边界

- 仓库保护设置、GitHub Actions 运行环境与 runners 由 GitHub 托管；CI 的严格签名/allowlist 仅约束通过本仓库工作流执行的检查，管理员误操作或仓库设置变更仍需人工复核。
- 首次将 allowlist / web-flow 公钥文件合并到 `main` 之前，CI 使用 base 的维护者公钥引导 allowlist；此后应以 base 中已合并的 `.github/gpg-allowed-signers` 为准并在发布前确认其内容。
- 离线快照与可移植快照不加密元数据；依赖可信传输通道与设备指纹人工核对。
- 非 ACL 卷、受限容器、无 PDH 的 Windows 环境与代理/网络受限环境可能阻断部分功能或需要显式配置；这些环境按失败关闭处理，不会自动降低安全性。
- 性能/磁盘压力基准、真实大文件同步、真实双机网络与真实 TTY 验收不在自动测试范围内，必须按第 5 节人工完成。
