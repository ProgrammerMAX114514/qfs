# Changelog

All notable changes to qfs are documented in this file.

This project follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and uses PEP 440 canonical versions in package metadata (`0.1.0b2`) together with Git release tags such as `0.1.0-beta.2`.

## [Unreleased]

### Changed

- Updated the release workflow's artifact actions to SHA-pinned `actions/upload-artifact` v7.0.2 and `actions/download-artifact` v8.0.2, with matching workflow contract tests and documentation.

## [0.1.0-beta.3] - 2027-01-01

### Added

- Capability negotiation and heartbeat frames between clients and agents, with per-source pairing attempt budgets, per-source malformed-request token buckets, and a `rate_limited` pairing error.
- Configurable network limits via `QFS_NET_LIMITS` (connection caps, TLS handshake timeout, session and execution idle timeouts, RPC and long-operation deadlines, heartbeat interval, send-stall timeout, and legacy-agent timeouts).
- Cross-process trust snapshots: revoked clients are disconnected from active sessions and rejected at execution checkpoints, and unreadable or corrupt trust state fails closed.
- `qfs agent audit verify` verifies the agent audit chain (recovering only a trailing partial line under the lock) and reports current/rotated record counts or a tamper/corruption error.
- Remote directory listings support stable cursor pagination (`limit`/`cursor`, 1–10,000 entries) with `next_cursor` and `truncated`; the wizard remote browser loads additional pages on demand.
- Oversized table snapshot responses return the new `snapshot_too_large` remote error instead of a generic table error.

- `hashes-*.sqlite3` schema v2 stores per-entry `ctime_ns`/`file_id` cache fingerprints; `qfs hash` and default `sync` rebuild legacy v1 tables automatically while other readers report that a rehash is required.
- `qfs plan` (including remote planning) and `qfs snapshot import` accept `--require-trusted-snapshot` and `--reject-expired-snapshot`; strict trust is recomputed from the current local identity and paired devices at load time and fails closed on unreadable trust state.
- New device certificates default to 730 days (`QFS_IDENTITY_VALIDITY_DAYS` or `validity_days`, 1–3650 days); legacy ten-year certificates remain accepted, identities never rotate automatically, and near-expiry or expired certificates warn at agent startup, peer list commands, and the first client session.
- Opt-in structured JSON logging via `QFS_LOG_LEVEL`/`QFS_LOG_FILE`/`QFS_LOG_MAX_BYTES` with correlation IDs, path hashing, secret/PEM/pairing-code/payload redaction, private permissions, rotation, and non-blocking disabling with a one-time warning.
- Strict commit-signature verification (`devtool check-signatures --crypto --mode pr|main --base ... --allowed-signers-file ...`) using `VALIDSIG` fingerprints against the trusted base allowlist, with web-flow keys restricted to merge and Dependabot commits; includes `.github/gpg-allowed-signers`, `.github/gpg-web-flow.asc`, SHA-pinned workflow actions, and grouped weekly Dependabot updates.

### Changed

- Agents cap simultaneous connections globally and per IP (plus pairing connections), enforce bounded TLS handshakes and idle watchdogs, serialize socket reads and writes for safe multiplexing, and close revoked or untrusted sessions; older clients without heartbeat negotiation keep working but are subject to idle timeouts.
- The network protocol caps incomplete stream reassembly per stream and in total; pairing channels use tighter frame and message limits.
- Execution cleanup and file replacement check cooperative cancellation checkpoints so aborted or disconnected runs release root locks without partial deletions.
- Relative path validation is unified across local scans, snapshots, tables, planning, URI parsing, and agent execution: C0/C1/DEL control characters, absolute paths, empty or `.`/`..` segments, any `.qfs` segment (any case; the root `.qfs` is ignored and nested reserved segments are skipped with a warning during scans, while snapshots, tables, plans, and URIs reject them), and paths over 32,768 UTF-8 bytes are rejected on every platform, while Windows-only rules (invalid characters, trailing spaces/dots, reserved device names) apply to the Windows profile and strict URI subpaths. Remote URI subpaths remain strict on every platform, while an agent validates resolved subpaths against its local filesystem profile; POSIX names remain valid for local `posix` tables and snapshots but are rejected for Windows targets and remote URIs.
- Private state is fail-closed: on Windows, state and identity directories reject reparse points in the target or any existing ancestor, volumes without persistent ACL support are rejected, `icacls` failures raise errors, and private files are read through validated handles; POSIX keeps final-component `O_NOFOLLOW` checks and allows system parent symlinks such as `/tmp`.
- File reads and writes verify identity at open: hashing, local transfers, and remote uploads read from validated descriptors (POSIX `openat`/`O_NOFOLLOW`, Windows handle final-path and attribute checks), sink commits revalidate parent chains and parent identity, and directory creation, quarantine moves, and deletions recheck parent chains first.
- The agent audit log is an HMAC-SHA256 hash chain with a signed head, private key file, cross-process lock, full-write loops, verified rotation and legacy anchors, and locked trailing-line recovery; `exec_begin` is recorded before cleanup and a pre-finalization `exec_finish` precedes table updates, deletions, quarantine purge, and record removal, with failures preserving state.
- Remote listings, snapshots, and rules are bounded: directory listings use a bounded-memory heap scan (still one full directory traversal) with cursor pagination (10,000 entries for legacy full-list clients), oversized table snapshots are rejected before export, and rules allow at most 512 patterns of 1,024 characters and 65,536 UTF-8 bytes in total; audit records validate the target alias and subpath before writing.

- Build and release supply chain is pinned and isolated: `hatchling==1.33.0` in `build-system.requires` and the build dependency group, isolated `tools/build.py` using `UV_PROJECT_ENVIRONMENT` with `uv sync --frozen --no-dev --group build`, `uv build --no-build-isolation`, checksum verification restricted to top-level regular release files (rejecting extra files, directories, links, duplicate or nested manifest entries), read-only build and minimal `contents: write` publish jobs using `gh release create --verify-tag`, and SHA-pinned GitHub Actions.
- High-risk broad exception handling in server, execution, audit, identity, pairing, client dispatcher, execution client, hashing, and remote sync was narrowed or logged with context; `BaseException` is never swallowed and unexpected errors propagate while user-facing boundaries remain intact.
- Development tooling pins `ruff==0.17.8` with `E4,E7,E9,F,BLE` (legacy-only `BLE001` ignores plus annotated reviewed boundaries), fixes unused imports/variables and a deferred `threading` import, adds a CI lint step, and adds fixed-seed 200-round protocol/path fuzz tests with bounded buffers.
- Security posture, deployment exposure, Windows ACL/cross-platform manual checklists, external contributor key registration, and release/CI workflow documentation were updated (`docs/security-posture.md`, README/SECURITY, release checklist, CONTRIBUTING).

### Fixed

- Release asset staging copies only the wheel and sdist from `dist/python`, so uv's generated `.gitignore` is no longer uploaded as a release asset.
- The untrusted-client TLS rejection test now accepts a connection reset during either the first send or the receive on Windows loopback.
- Dynamic text in console output, plans, confirmations, remote warnings/errors, snapshot and agent CLI output, and the wizard/pager is sanitized so C0/C1 controls, ESC/OSC/CSI sequences, newlines, and bidirectional overrides cannot inject terminal escapes; only qfs's own palette SGR sequences are emitted and pager/wizard data is never parsed as ANSI.
- Test directory validation checks every existing ancestor with `lstat` before resolving and repeats the parent-chain check before cleanup, rejecting symbolic links, junctions, and other reparse points so a configured link cannot cause its target to be cleared.

- Windows 8.3 short paths are expanded with `GetLongPathNameW` before handle-path comparison, so hashing and audit state under short `TMP` or state roots no longer fail with a handle path mismatch.

## [0.1.0-beta.2] - 2026-12-26

### Added

- Unified maintenance entry point `python -m tools` with `build`, `release`, `demo` (alias `make-demo-tree`), and `devtool`, keeping direct script invocation compatible.
- Repository maintenance tool `tools/devtool.py`: repository status, merged-branch listing and safe pruning, read-only text hygiene checks, commit signature-header inspection, and GPG health checks.
- Demo tree scenarios (`pager`, `wizard`, `resume`) with reproducible seeds, marker files, and marker-checked `--clean` cleanup.
- Release tooling extras: `verify --dist` checks wheel/sdist metadata versions, and `checksums` writes or verifies `SHA256SUMS.txt`.
- Public repository documentation and automation: English README with a Chinese translation, bilingual CONTRIBUTING/SECURITY, NOTICE, AGENTS.md, dual-account review workflow, issue/PR templates, CODEOWNERS, GPG public key, and GitHub Actions CI and Release workflows.
- Metadata and community files: project URLs, authors, keywords, classifiers, `.gitattributes` line-ending rules, and additional Git ignore patterns.

### Changed

- Release documentation guards validate both English and Chinese README version lines, and `tools/release.py prepare` maintains trailing changelog compare-link definitions during migration.

## [0.1.0-beta.1] - 2026-12-25

### Added

- Remote hash progress streaming: the agent reports scanning, hashing, and completion over the existing TLS connection, and the sender shows dual source/destination hash rows with rate and ETA.
- Parallel hash tables for remote targets: the source table and the agent-side destination table are built at the same time, and a remote failure or a sender cancellation stops the other side immediately.
- Manual transfer concurrency: the arrow keys raise or lower the worker count, and manual mode disables the adaptive scheduler until the speed mode is switched again.
- Stable dashboard layout: column widths depend only on the terminal width, and file names are trimmed to a fixed length by keeping the final extension and splitting the remaining budget between the head and the tail.
- Retry indicator: files that are being retried show their attempt counter (for example `2/3`) next to the thread id in the dashboard.

### Changed

- The remote hash RPC now carries `hash_progress` control frames, so a sender only sees remote hash progress when it talks to an agent of the same or a newer version.

## [0.1.0-beta] - 2026-12-25

### Added

- BLAKE3-based one-way incremental sync with per-role SQLite hash tables, metadata cache, Git-style excludes, atomic transfers, retries, and 32 MiB resumable checkpoints.
- Rich transfer dashboard with pause, speed modes, help, cancellation, plan pager, and concurrent bounded workers.
- Textual interactive wizard with multi-session persistence, rename/search/filter/sort, remote target selection, built-in pairing, allowed-root browsing, and permission display.
- Cross-device encrypted sync: Ed25519 device identity, one-time code + SPAKE2 pairing, TLS 1.3 mutual authentication, foreground agent, root permissions and audit log, remote hashing/planning/push transfer, and signed offline `.qfsnap` snapshots.
- Four-language interface (`en_US`, `zh_CN`, `zh_TW`, `zh_HK`), localized command help/errors, and an explicit pytest test-directory mechanism with automatic cleanup on success.
- Versioning and release foundation: single `__version__` source, dynamic package metadata, `--version` with optional Git build info, bilingual changelogs and release notes, release verification tool, and reproducible standalone build workflow.

### Changed

- Concurrency calibration now ramps up until the maximum worker count or queue exhaustion instead of stopping on a throughput-gain threshold, while recording peak throughput and workers.
- Portable snapshots and destination path profiles allow cross-device comparison without copying SQLite tables or re-reading file contents over the network.

### Fixed

- Fixed PageDown/VT key handling in the plan pager and type-conflict quarantine scheduling in local sync.
- Fixed Windows foreground agent not exiting on Ctrl+C (msvcrt `\x03`) and binary private-state writes adding line-ending bytes on Windows.

[Unreleased]: https://github.com/ProgrammerMAX114514/qfs/compare/0.1.0-beta.3...HEAD
[0.1.0-beta.3]: https://github.com/ProgrammerMAX114514/qfs/compare/0.1.0-beta.2...0.1.0-beta.3
[0.1.0-beta.2]: https://github.com/ProgrammerMAX114514/qfs/compare/0.1.0-beta.1...0.1.0-beta.2
[0.1.0-beta.1]: https://github.com/ProgrammerMAX114514/qfs/compare/0.1.0-beta...0.1.0-beta.1
[0.1.0-beta]: https://github.com/ProgrammerMAX114514/qfs/releases/tag/0.1.0-beta
