# Changelog

All notable changes to qfs are documented in this file.

This project follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and uses PEP 440 canonical versions in package metadata (`0.1.0b0`) together with Git release tags such as `0.1.0-beta`.

## [Unreleased]

Nothing yet.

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
