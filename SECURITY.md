# Security Policy

## Supported versions

| Release line | Canonical version | Status |
| --- | --- | --- |
| `0.1.0-beta.2` | `0.1.0b2` | Current release line; receives security fixes |
| `0.1.0-beta.1` | `0.1.0b1` | Superseded by `0.1.0-beta.2`; reference only |
| `0.1.0-beta` | `0.1.0b0` | Historical reference only |

During the beta phase only the current release line (`0.x`) receives security fixes; from `1.0.0` onward the supported-version table follows SemVer.

## Reporting a vulnerability

Report vulnerabilities privately through **GitHub Security Advisories**:

<https://github.com/ProgrammerMAX114514/qfs/security/advisories/new>

Do **not** open a public issue for a suspected vulnerability, and do not include private keys, pairing codes, or unsanitized file contents in public channels. We aim to acknowledge reports as soon as possible and will publish an advisory after a fix ships.

Please include: affected version (`qfs --version` output), reproduction steps or a proof of concept, impact, whether remote agent/pairing/permissions/offline snapshots are involved, and sanitized logs or audit excerpts.

## Security boundary summary

- Remote connections use TLS 1.3 with mutual certificate authentication; first-time pairing binds certificate fingerprints through a one-time code and SPAKE2. Pairing confirmation attempts are budgeted per source address and invitation, malformed requests are rate-limited per source, and revoking a client disconnects active sessions and blocks execution checkpoints.
- Remote roots are authorized as `ro` / `rw` / `full`; destructive operations require sender confirmation and are recorded in the audit log.
- The agent audit log is an HMAC-SHA256 hash chain with a signed head and private key file, appended under a cross-process lock; `qfs agent audit verify` detects tampering, truncation, and missing or corrupt key/head state. `exec_begin` is written before cleanup and a pre-finalization `exec_finish` precedes table updates, deletions, quarantine purge, and record removal; failed audit writes reject the operation and preserve state. Remote directory listings are cursor-paginated (10,000-entry cap for legacy full listings), oversized table snapshots return `snapshot_too_large`, and rule sets are bounded.
- File hashing, local transfers, and remote uploads read only from descriptors opened and validated relative to the scan root (POSIX `openat`/`O_NOFOLLOW` with `fstat` identity checks, Windows handle final-path/attribute checks), destination sink commits revalidate parent chains and parent identity before replacement, and directory creation, quarantine moves, and deletions recheck parent chains first.
- Portable snapshots and offline `.qfsnap` files are signed for integrity and origin only; **file names and paths are not encrypted**. Distribute them over trusted channels and compare device fingerprints manually.
- Device private keys, certificates, and trust state live in per-user private state directories (`QFS_AGENT_STATE_DIR` / `QFS_CLIENT_STATE_DIR`); they are never written to session files or general logs. Permission restrictions fail closed: POSIX `chmod` errors, Windows `icacls` errors, volumes without persistent ACL support, and reparse points in the target or any existing ancestor of Windows state/identity directories are rejected, and private files are verified through `lstat` and validated handles.
- The agent is a foreground process with no auto-discovery and no automatic reconnect; capability-negotiated heartbeats are used only for liveness, and idle watchdogs close silent sessions and executions. Unauthenticated connections, TLS handshakes, pairing attempts, frame reassembly, and remote waits are bounded as documented in the README; an unreadable or corrupt trust store fails closed. Do not expose the listening port to untrusted networks.
- `--delete`, `--force`, and especially `--no-quarantine` are destructive; verify the plan and target root before running, and keep backups of important destination data.

---

# 安全策略

## 受支持的版本

| 版本线 | 标准版本号 | 状态 |
| --- | --- | --- |
| `0.1.0-beta.2` | `0.1.0b2` | 当前版本线，接收安全修复 |
| `0.1.0-beta.1` | `0.1.0b1` | 已被 `0.1.0-beta.2` 取代，仅参考 |
| `0.1.0-beta` | `0.1.0b0` | 仅历史参考 |

Beta 阶段仅当前版本线（`0.x`）提供安全修复；`1.0.0` 起按 SemVer 维护受支持版本表。

## 漏洞报告

请通过 **GitHub Security Advisories** 私密报告漏洞：

<https://github.com/ProgrammerMAX114514/qfs/security/advisories/new>

**不要**为疑似漏洞创建公开 issue，也不要在公开渠道附带私钥、配对码或未脱敏的文件内容。我们会尽快确认报告，并在修复发布后公开安全公告。

报告时建议包含：受影响版本（`qfs --version` 输出）、复现步骤或 PoC、影响范围、是否涉及远端 agent/配对/权限/离线快照等模块，以及已脱敏的日志或审计片段。

## 安全边界摘要

- 远端连接使用 TLS 1.3 双向证书认证；首次配对通过一次性配对码与 SPAKE2 绑定证书指纹。配对确认尝试按来源地址与邀请隔离预算，畸形请求按来源限流，撤销客户端会断开其活跃会话并阻断执行检查点。
- 远端根目录按 `ro` / `rw` / `full` 分级授权，破坏性操作需发送端确认并记录审计日志。
- agent 审计日志采用带签名 head 与私有密钥文件的 HMAC-SHA256 链，在跨进程锁内追加；`qfs agent audit verify` 可检测篡改、截断以及密钥/head 缺失或损坏。`exec_begin` 在清理前写入，收尾前的 `exec_finish` 预审计先于表更新、删除、隔离区清理与记录移除；审计写入失败会拒绝操作并保留状态。远端目录列表使用游标分页（旧式全量客户端上限 10000 条），过大的表快照返回 `snapshot_too_large`，规则集合设有上限。
- 文件哈希、本地传输与远端上传只从相对扫描根打开并校验后的描述符读取（POSIX `openat`/`O_NOFOLLOW` 配合 `fstat` 身份校验，Windows 句柄最终路径/属性校验）；目标落盘提交在替换前复核父链与父目录身份，目录创建、隔离移动与删除前先复核父链。
- 可移植快照与离线 `.qfsnap` 仅对完整性/来源签名，**不加密文件名或路径**；请通过可信渠道分发并人工核对设备指纹。
- 设备私钥、证书与信任状态位于用户隔离状态目录（`QFS_AGENT_STATE_DIR` / `QFS_CLIENT_STATE_DIR`）；不会写入会话文件或通用日志。权限限制按失败关闭处理：POSIX `chmod` 失败、Windows `icacls` 失败、卷不支持持久 ACL，以及 Windows 状态/身份目录目标自身或任意已存在祖先为重解析点均被拒绝；私有文件通过 `lstat` 与校验后的句柄验证。
- agent 为前台进程，无自动发现、无自动重连；能力协商心跳仅用于存活检测，空闲看门狗会关闭无活动会话与执行。未认证连接、TLS 握手、配对尝试、帧重组与远端等待均按 README 说明设置上限；信任状态不可读或损坏时按失败关闭处理。不要把监听端口暴露到不可信网络。
- `--delete`、`--force`，尤其是 `--no-quarantine` 属于破坏性操作；执行前请核对计划与目标根，并为重要目标数据保留备份。
