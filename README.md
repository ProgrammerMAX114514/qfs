# qfs (QuickFileSync)

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
[![CI](https://github.com/ProgrammerMAX114514/qfs/actions/workflows/ci.yml/badge.svg)](https://github.com/ProgrammerMAX114514/qfs/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/ProgrammerMAX114514/qfs?include_prereleases&sort=semver)](https://github.com/ProgrammerMAX114514/qfs/releases)

English | [简体中文](README.zh-CN.md)

A fast incremental file synchronization tool built on BLAKE3 content digests. `src` is authoritative: only missing or different files are transferred, and by default only additions and overwrites happen; extra destination files are kept. It supports local path sync as well as cross-device encrypted sync through a qfs agent: both sides hash their own trees locally, exchange portable hash snapshots over one TLS 1.3 connection, and stream only differing files, with remote deletion, quarantine, resumable transfer, and 32 MiB checkpoints.

The project is licensed under the **Apache License 2.0**; see [LICENSE](LICENSE). See [NOTICE](NOTICE) for the copyright notice, the AI-assisted development disclosure, and data-safety caveats.

Current version: **0.1.0-beta.2** (canonical version `0.1.0b2`; `qfs --version` prints `qfs 0.1.0b2`, plus a short Git hash and dirty marker inside a Git checkout).

## Requirements and installation

- Use the repository's `.venv` (Python 3.15) and `uv`; do not pollute the system Python.
- Runtime dependencies: `blake3`, `pathspec`, `rich`, `textual`, `cryptography`, `spake2`. Tests need `pytest` and `ruff==0.17.8`; the `build` dependency group pins `hatchling==1.33.0` and `pyinstaller==6.22.3`, matching `build-system.requires = ["hatchling==1.33.0"]`, for standalone builds and no-isolation Python distribution builds. Metadata snapshot compression uses the Python 3.15 standard library `compression.zstd`: no extra compression dependency, and file contents are never compressed in transit.

```powershell
uv sync --all-groups
uv run qfs --help
```

You can also run `.venv\Scripts\qfs.exe` or `uv run python -m qfs`.

## Building standalone executables

The maintained `tools/build.py` script uses an isolated virtual environment and PyInstaller to build **a single-file executable and a normal directory distribution** that embed the Python runtime and all dependencies; target machines only need the OS runtime:

```powershell
uv run python tools/build.py
```

By default it produces:

| Variant | Artifact | Notes |
| --- | --- | --- |
| Single file | `dist\single\qfs.exe` | One-file distribution; extracts to `%TEMP%` at startup and runs there; use `TEMP`/`TMP` to control the extraction directory |
| Normal | `dist\normal\qfs\qfs.exe` plus `_internal\` | onedir build: loads dependencies from the same directory, starts faster, no runtime extraction; ship the whole directory |

Build workflow and conventions:

- The project `.venv` is never modified: the script uses `uv` to create an isolated build environment under `.workbuddy\build-venv` (protected by a marker file; refuses to overwrite virtual environments not created by this script), points `UV_PROJECT_ENVIRONMENT` at that environment, installs dependencies with `uv sync --frozen --no-dev --group build` from the committed lockfile (hash-verified, including the pinned build backend), and invokes `python -m PyInstaller`.
- PyInstaller work/spec files live under `.workbuddy\build-work\<variant>`; the matching `dist\single` or `dist\normal` is cleaned before building. Both the output directory and the work directory have path-safety checks and will never clean the repository root, the home directory, or the current directory.
- After building, the script runs `--version` and `--help` for both artifacts in an environment with `PYTHONPATH`/`PYTHONHOME`/`QFS_*` removed and only the system `PATH` kept (skip with `--no-verify`), and prints artifact sizes and SHA-256 digests.
- On success the temporary build environment and work directory are removed by default; on failure they are kept with path hints for troubleshooting. Re-run with `--reuse-env` to reuse `.workbuddy\build-venv`; `--keep-work` keeps the PyInstaller work directory.
- Common options: `--variant all|single|normal`, `--dist-dir DIR`, `--work-dir DIR`, `--build-env DIR`, `--reuse-env`, `--no-clean`, `--keep-work`, `--no-verify`, `--uv PATH`.
- Artifacts are native to the build platform only (currently validated on Windows x64); `dist/` and `.workbuddy/` are git-ignored and artifacts are not committed. The first build needs network access or a warm `uv` cache; PyInstaller warnings about unresolved system DLLs (such as `pdh.dll`, `bcrypt.dll`, `ntdll.dll`) are normal exclusions—treat the isolated smoke check as authoritative.

## Versioning and releases

- **Single version source**: `__version__` in `src/qfs/__init__.py` is the only source of truth for the product version; `pyproject.toml` reads it dynamically through hatchling and carries no static `version`.
- **Version forms and tag mapping**: source, package metadata, and the lock file use canonical PEP 440 forms, while Git tags carry no `v` prefix; `0.1.0b0` maps to `0.1.0-beta`, `0.1.0bN` maps to `0.1.0-beta.N`, `0.2.0rc1` maps to `0.2.0-rc.1`, and stable releases use `X.Y.Z` directly. The mapping lives in `src/qfs/versioning.py`.
- **`qfs --version`**: inside a Git checkout it prints `qfs 0.1.0b2 (git <short-hash>)`; with uncommitted changes it appends `-dirty` as `(git <short-hash>-dirty)`. Without `.git` or a usable git executable it degrades to `qfs 0.1.0b2`, unaffected by `--lang`.
- **Changelogs and release notes**: `CHANGELOG.md` (English) and `CHANGELOG.zh-CN.md` (Chinese) follow Keep a Changelog and maintain `[Unreleased]` together; each released version has bilingual notes in `.github/release-notes/<tag>.md` and `<tag>.zh-CN.md`.
- **Policy and process documents**: branch/commit/version policy and compatibility commitments are in `CONTRIBUTING.md`, the step-by-step release process is in `docs/release-checklist.md`, supported versions and reporting boundaries are in `SECURITY.md`, the two-account review workflow is in `docs/review-workflow.md`, the security posture, deployment exposure, and manual verification checklist is in `docs/security-posture.md`, and AI agent guidance is in `AGENTS.md`. By convention, every behavior change adds English and Chinese `[Unreleased]` entries before merge; the version is bumped only at release time.
- **Release tooling** (standard library, reusing `qfs.versioning`):
  ```powershell
  python tools/release.py verify
  python tools/release.py verify --tag 0.1.0-beta.2
  python tools/release.py verify --dist dist\python
  python tools/release.py checksums --dist dist\release --write
  python tools/release.py prepare 0.1.0-beta.2 --date 2026-12-26
  python tools/release.py tag 0.1.0-beta.2
  ```
  `verify` checks the version source, dynamic metadata, bilingual changelogs and release notes, README and SECURITY consistency; with `--tag` it also verifies the signed annotated tag and a clean work tree; with `--dist` it checks wheel/sdist file names and embedded metadata versions. `checksums` prints, atomically writes, or verifies `SHA256SUMS.txt`. `prepare` migrates `[Unreleased]` into a new version section and scaffolds bilingual release notes; `tag` verifies preconditions and creates a signed annotated tag (it never commits or pushes).
- **GitHub Actions**: all action references are pinned to full commit SHAs; workflows default to `contents: read`, with `contents: write` only on the release publish job. `.github/workflows/ci.yml` runs `release.py verify`, `ruff check src tests tools`, the full pytest suite (with an explicit `QFS_TEST_DIR`), `devtool.py check-text`, and strict commit-signature verification (`--crypto --mode pr|main`) on `windows-latest` for pushes to `main` and pull requests: maintainer fingerprints must match the base `.github/gpg-allowed-signers` allowlist, while GitHub web-flow signatures are accepted only for merge commits or Dependabot commits. `.github/workflows/release.yml` runs on version tag pushes and manual dispatch in two jobs: a read-only `build` job verifies the signed tag with the repository public key and version/docs consistency, runs tests, builds wheel/sdist (`uv build --no-build-isolation`) and both PyInstaller variants, writes and verifies `SHA256SUMS.txt`, prepares release notes, and uploads assets/body artifacts; a minimal `publish` job downloads the artifacts, re-verifies `sha256sum`, and runs `gh release create --verify-tag` (`--prerelease` when the tag contains `-`). `.github/dependabot.yml` groups weekly `github-actions` and `uv` updates. Releases are not published to PyPI.
- **Compatibility promise**: during Beta, `0.x.y-beta` releases may include breaking changes noted in the changelog; from `1.0.0` onward qfs follows SemVer and breaking changes require a major bump. Format versions such as the SQLite schema, resume format, protocol, and snapshot format are managed independently of the product version.

## Commands

```text
qfs [global options] sync SRC DST_OR_URI [options]
qfs [global options] hash ROOT_OR_URI --role src|dst [options]
qfs [global options] plan SRC DST_OR_URI [--delete] [--no-pager] [--require-trusted-snapshot] [--reject-expired-snapshot]
qfs [global options] wizard [--resume [NAME] | --new]
qfs [global options] agent [--listen HOST:PORT] [--root ALIAS=PATH:MODE]...
qfs [global options] agent config show | config set-listen HOST:PORT
qfs [global options] agent root add ALIAS PATH --mode ro|rw|full
qfs [global options] agent root list | root set-mode ALIAS MODE | root remove ALIAS
qfs [global options] agent peer list | peer revoke ID
qfs [global options] pair qfs://HOST[:PORT] [--name NAME]
qfs [global options] peer list | peer remove SELECTOR
qfs [global options] snapshot export ROOT --role src|dst --output FILE [--valid-for-hours N]
qfs [global options] snapshot import FILE [--require-trusted-snapshot] [--reject-expired-snapshot]
qfs [global options] snapshot list | snapshot remove REF
```

Remote destinations use `qfs://HOST[:PORT]/ALIAS[/SUBPATH]` (port defaults to `7443`). Remote URIs are accepted by `hash ROOT`, and as the **destination** of `plan` and `sync`; remote `sync` supports full push, overwrite, mirror deletion, conflict handling, and resume; offline snapshots are referenced as `snapshot:REF` in `qfs plan`; local path behavior is unchanged.

Running bare `qfs` (no arguments): on a TTY it prints the full command help and then asks whether to enter wizard mode (`y`/`yes` enters; anything else exits with code 0); on a non-TTY it prints the help and exits with 0.

`--color` and `--lang` may also appear after a subcommand. Output uses semantic colors: truecolor when supported, falling back to 256 or 16 colors; `NO_COLOR` and `TERM=dumb` are respected, `--color never` disables all color, and `--color always` keeps color even when redirected. Command help and error messages are localized as well. Dynamic text (paths, conflict names, remote warnings/errors, snapshot and agent fields, and wizard or pager data) is escaped before rendering: C0/C1 controls, ESC/OSC/CSI sequences, newlines, and bidirectional overrides are shown as safe escape text, and only qfs's own palette SGR codes are emitted; the pager and wizard never interpret ANSI sequences embedded in data.

### Interface languages

Supported: `en_US` (English), `zh_CN` (Simplified Chinese), `zh_TW` (Traditional Chinese, Taiwan), and `zh_HK` (Traditional Chinese, Hong Kong). Proper nouns and technical identifiers (`qfs`, `BLAKE3`, `src`, `dst`, `SQLite`, option names, and paths) are left as-is.

Automatic selection order:

1. Command-line `--lang` (`auto` follows the rules below);
2. Environment variable `QFS_LANG`;
3. Terminal locale variables `LC_ALL`, `LC_MESSAGES`, `LANGUAGE`, `LANG` (in this order);
4. System user locale (Windows user locale, or POSIX locale);
5. Fall back to `en_US` when still unrecognized.

```powershell
qfs --lang en_US sync SRC DST
qfs sync SRC DST --lang zh_TW
$env:QFS_LANG = "zh_HK"; qfs plan SRC DST
```

Accepted values (case-insensitive; `.UTF-8` style suffixes are ignored): `en_US` (or `en`), `zh_CN` (or `zh`, `zh-CN`, `zh-Hans`, `zh-SG`), `zh_TW` (or `zh-TW`, `zh-Hant`), and `zh_HK` (or `zh-HK`, `zh-MO`). Any other value (for example `en_Uf`, `zh_XX`) is unsupported: `--lang` or `QFS_LANG` emits a one-line warning on stderr and falls back to automatic detection, and the command continues instead of exiting; automatic detection silently falls back to `en_US` for non-Chinese/English system locales. `--help` and argument errors also use the selected language.

### `qfs sync`

```text
qfs sync SRC DST [--exclude PATTERN]... [--rehash] [--dry-run]
                 [--delete [--force [--no-quarantine]]] [--yes] [--no-resume]
                 [--jobs N] [--retries N]
```

1. Incrementally build `SRC/.qfs/hashes-src.sqlite3` and `DST/.qfs/hashes-dst.sqlite3`; the two hash-table tasks show independent progress.
2. Compare the two hash tables; only content digests matter. Different timestamps or permissions do not trigger rewrites, and newly copied files keep the source `mtime`.
3. Transfer in parallel with an independent dashboard and summarize at the end; `--dry-run` only updates the tables and prints the plan without writing or deleting destination files.

Options:

| Option | Effect |
| --- | --- |
| `--exclude PATTERN` | Git-style exclude rule; repeatable, applied in order to POSIX paths relative to the root; supports `*`, `**`, `dir/`, leading `/`, and `!`. Root `.qfs` is always excluded and cannot be re-included by `!` |
| `--rehash` | Ignore the size/mtime cache and recompute all BLAKE3 digests |
| `--dry-run` | Only build/update hash tables and print the plan |
| `--delete` | Allow removing extra destination items; requires confirmation (non-interactive runs need `--yes`) |
| `--force` | Only with `--delete`; allows handling removable type-conflict obstacles (quarantined by default) |
| `--no-quarantine` | Only with `--delete --force`; directly deletes conflicting items without keeping a quarantine copy; irreversible |
| `--yes` | Skip delete/obstacle-removal confirmation |
| `--no-resume` | Discard matching old resume state and transfer from the beginning |
| `--jobs N` | Cap concurrency in the hashing and transfer phases |
| `--retries N` | Automatic retries per failed file after the first attempt (default 3) |
| `--use-existing-tables` | Remote-destination mode only: reuse both existing hash tables and skip hash scanning/recomputation (no table writes; the destination table is still updated from actual results during execution). Mutually exclusive with `--rehash` |

Remote destinations (`qfs://...`): by default qfs refreshes the local `SRC` table and the remote destination's own table locally on the agent in parallel, exchanges portable snapshots, compares locally on `SRC`, and prints the plan; after confirmation it streams differing files over the same TLS 1.3 connection, and the agent verifies digests locally, resumes from checkpoints, atomically commits files, performs deletion/quarantine, and updates the destination table. With `--use-existing-tables` both existing tables are read directly (unfinished execution records on the destination reject reuse until a fresh rehash). `--dry-run` only previews and creates no directories or destination files; `--delete`/`--force`/`--no-quarantine` still preflight root permissions by risk level and print the expected deletion confirmation text.

### `qfs hash`

```text
qfs hash ROOT_OR_URI --role src|dst [--exclude PATTERN]... [--rehash] [--jobs N]
```

Scans one root and atomically writes its role-specific SQLite table; `meta.role` must match the filename role, and mismatches are rejected. When `ROOT_OR_URI` is `qfs://HOST[:PORT]/ALIAS[/SUBPATH]`, the paired remote agent computes and writes the table locally under the remote root (or subpath), streaming progress back to the sender; the remote hash never reads file contents over the network.

### `qfs plan`

```text
qfs plan SRC DST_OR_URI [--delete] [--no-pager]
```

Reads existing hash tables or imported snapshots only; it scans nothing, hashes nothing, and writes no files. Both tables must use identical exclude rules; path type conflicts make the exit code 2. Both `SRC` and `DST` may reference signed offline snapshots imported into the local store with `snapshot:REF` (roles must be `src`/`dst` respectively; they can be mixed with local paths, another imported snapshot, or a remote `DST`). When an imported snapshot is used, qfs notes that it is offline metadata, expired, or from an unknown signing device; `--require-trusted-snapshot` recomputes trust against the current local identity and paired devices (failing closed on unreadable trust state), `--reject-expired-snapshot` rejects expired snapshots by the current clock, and both flags also apply when the destination is remote or when importing with `qfs snapshot import`; default behavior remains warning-only. Actual execution still needs a connection to the destination to verify the baseline. `DST` may be `qfs://...`: qfs reads the remote `dst` table read-only, transfers a portable snapshot to the local machine, and compares locally using the destination path profile (remote subpaths must be real directories inside the allowed root).

When stdout and stdin are both TTYs and the plan exceeds one screen, a `less`-style full-screen pager starts automatically and restores the original terminal screen on exit. Plans that fit, non-TTY output, redirected stdin, or `--no-pager` print directly as before. The pager preserves semantic colors, wraps to the terminal width, and rewraps while keeping the current logical line on resize.

| Key | Function |
| --- | --- |
| `Space` / `PageDown` / `F` | Next page |
| `B` / `PageUp` | Previous page |
| `J` / `↓` / `Enter` | Down one line |
| `K` / `↑` | Up one line |
| `D` / `U` | Half page down / up |
| `G` / `End`, `g` / `Home` | Jump to the end / start |
| `H` / `?` | Toggle the pager key help (any key returns to the plan) |
| `Q` / `Esc` / `Ctrl-C` | Leave the pager |

The bottom status line shows the visible line range, total lines, percentage, and common key hints, shortened automatically when the width is insufficient.

### `qfs wizard`

An interactive Textual TUI wizard that guides from path configuration through plan preview, hashing, transfer, and the result page; `SRC`/`DST` do not have to be supplied on the command line. If neither `--resume` nor `--new` is given:

- when unfinished sessions exist, it asks "Resume the previous session?" with Resume last / New session / Manage sessions;
- otherwise it opens the session list with New session / Manage sessions / Quit.

Wizard flow and conventions:

1. **Language choice**: every wizard start (including the resume prompt, session management, and restore/reuse) first shows a language page listing `en_US`/`zh_CN`/`zh_TW`/`zh_HK`, with the auto-detected language focused by default. The choice is valid for this process only and is not saved to sessions or global configuration.
2. **New session**: choose a mode and name first. The default name is `session-YYYYMMDD-HHMMSS` and can be customized; names must be unique at the same time. Modes:
   - **Simple mode**: only the source path and destination (local path or a paired remote device);
   - **Advanced mode**: additionally exposes all `sync` options: `--exclude` (one Git-style rule per line), `--delete`, `--force`, `--no-quarantine`, `--rehash`, `--no-resume`, `--jobs`, `--retries`, `--dry-run`, `--yes`.
   - The config page can switch between simple/advanced at any time; advanced settings stay in the session and are not lost when switching back to advanced.
3. **Destination path and remote targets**: type or paste a path, or click "Browse..." to pick one in a Textual directory tree (a path field switches drives/directories). The source directory must exist; if a local destination directory is missing, a dialog asks whether to create it, and source/destination overlap is rejected. The target type can switch to **remote device (paired agent)**:
   - pick from paired devices; a background thread connects and reads the agent's allowed roots with permissions (`ro` allows hashing and read-only preview only; `rw` allows creating/overwriting but no deletion or conflict handling; `full` allows deletion, quarantine, and forced conflict handling);
   - pick an allowed root and enter a subpath, or click "Browse directories..." to walk inside the allowed root (rejects `..`, escapes, and invalid subpaths; never browses outside the root);
   - the "Pair device..." dialog accepts host, port, optional name, and the one-time pairing code; failures show localized reasons, and success refreshes the device and root lists;
   - sessions store only the device fingerprint, display name, endpoint, root alias, subpath, and permission display values — never private keys or pairing codes. Remote preparation/execution run on worker threads without blocking the TUI.
4. **Preview and confirmation**: hashing and comparison run first (with an independent hash progress page), followed by a scrollable preview page showing the semantically colored sync plan (`↑/↓`, `PageUp/PageDown`, `Home/End` scroll; bottom hints and action buttons stay fixed and visible). Clicking "Start execution" always opens a confirmation dialog: when the plan includes overwrites, deletions, or quarantine, it lists the counts and warns that replaced/deleted/quarantined files are unrecoverable; for additions-only or no-op plans it simply asks "Start execution?". `--yes` is ignored inside the wizard; confirmation is always required. When type conflicts exist because `--delete`/`--force` are not enabled, confirming can automatically switch to advanced mode, enable both, recompute the plan, and execute directly; if the recomputed plan still cannot proceed, the reason is shown and the user can return to the configuration.
5. **Execution**: hashing, transfer, and deletion all happen inside the TUI, reusing the existing Rich progress rendering and key semantics (total progress row + one row per active thread, filename compression, Space two-stage pause, `S` speed modes, `H`/`?` help, `Q` double-confirm cancel, `Esc` undo), with keys captured and refreshed by Textual. After confirming cancel with `Q`, the wizard recomputes the plan and returns to the preview page without closing the session. A result page shows the transfer/delete/failure summary.
6. **Pause and temporary exit**:
   - every config/preview page offers "Pause and exit" (`Ctrl+E`): save silently and return to the shell immediately;
   - hash/transfer pages additionally offer `Ctrl+X` temporary exit: hashing stops at a task boundary, transfer stops gracefully at the current chunk boundary while keeping completed files and resume checkpoints; the session is saved and the shell returns; `Ctrl+E`/`Ctrl+C` trigger the same graceful exit;
   - every edit in a session — inputs, checkboxes, modes — is saved silently and atomically to the per-user state directory (`%LOCALAPPDATA%\qfs\wizard\sessions\*.json` on Windows; override with `QFS_WIZARD_STATE_DIR`).
7. **Resume and reuse**: restoring or reopening a session revalidates paths and options and recomputes hashes and the plan, returning first to the preview page for confirmation (existing destination files and resume checkpoints are still used). Any session can be reopened at any time to continue or re-run, updating the existing record; failed or completed sessions reopen in the unfinished state. All sessions (including completed ones) are kept by default and removed only by explicit deletion; deleting a session never touches source or destination files.
8. **Session management**: the list shows name, status, phase, mode, `source → destination`, and modification time; `Ctrl+F` or the search box searches names/paths; filter by status (all/in progress/failed/completed); sort by modification time, creation time, name, or status, ascending or descending; actions include open/reuse, rename (button or `F2`, prefilled dialog with the same empty-name/invalid-character/duplicate validation, refresh after saving), new, delete (confirmation), and back. Every keyboard action has a clickable button or control.
9. **Terminal size**: the wizard requires at least **100 columns × 30 rows**. If too small at startup it prints the requirement and current size and exits with code 2; shrinking at runtime does not exit — the session is saved and a size-warning page is shown, and the previous page resumes when the terminal grows again.
10. **Command-line options**: `--resume` (resume the latest unfinished session when no name is given, or open `--resume NAME` directly) and `--new` (skip the resume prompt and create a new session) are mutually exclusive.

## Cross-device encrypted sync (phases 1–4: pairing, remote hashing, encrypted push, wizard integration, offline snapshots)

The goal is for two devices to **maintain hash tables locally and exchange only portable hash snapshots and metadata**: the `src` host builds the source table locally, and the `qfs agent` on the `dst` host builds the destination table locally. The local host fetches the remote snapshot, compares it, and after confirmation streams only differing files over the same encrypted connection; the agent commits, deletes, and quarantines locally. No SMB/SFTP mount is needed, and file contents are never read over the network just to hash them. The wizard supports remote targets, inline pairing, allowed-root/subpath selection, permission display, and remote preview/execution/pause/resume; signed `.qfsnap` offline snapshots can be exported, verified and imported, managed in an import store, and compared in `qfs plan`.

### Security model and boundaries

- **Device identity**: agent and client each generate an Ed25519 private key and a self-signed X.509 certificate, stored in private state directories (`QFS_AGENT_STATE_DIR` / `QFS_CLIENT_STATE_DIR`; defaults on Windows are `%LOCALAPPDATA%\qfs\agent` and `%LOCALAPPDATA%\qfs\client`; on POSIX `~/.local/state/qfs/...`). Directories/files are restricted to the current user (POSIX `0700`/`0600`, Windows ACLs via `icacls`); permissions fail closed (POSIX `chmod` or Windows ACL errors, volumes without persistent ACLs, and reparse points in the target or any existing ancestor of a Windows state/identity directory are rejected), private files are verified through `lstat` and validated handles, and private keys and pairing codes never go into sessions or audit logs.
- **Certificate lifecycle**: new device certificates default to 730 days of validity (`QFS_IDENTITY_VALIDITY_DAYS` or the `validity_days` API accepts 1–3650 days); legacy ten-year certificates remain accepted and qfs never rotates existing identities automatically. Certificates within 30 days of expiry (or already expired) trigger warnings at agent startup, `qfs peer list`, `qfs agent peer list`, and the first client session (once per process per certificate); expired certificates are rejected during authentication, pairing, and snapshot verification. Replacing an identity requires pairing again.
- **One-time pairing**: pressing `P` in the foreground `qfs agent` generates a one-time pairing code (10 characters, valid for 5 minutes, single use, limited failed attempts). `qfs pair qfs://HOST[:PORT]` prompts for the code without echo; the client checks that the certificate fingerprint in the pairing response matches the actual certificate of the TLS channel, both sides authenticate the code with SPAKE2 (Ed25519 group), and bind both certificate fingerprints, roles, invitation ID, nonces, and the PAKE messages into the confirmation MAC. After the client validates the server MAC and the server validates the client MAC, each pins the other's certificate and the agent adds the client to its trust list. Wrong codes, expiry, reuse (replay), unpaired peers, and mismatched certificates are all rejected explicitly. Each source (normalized IP address, including IPv4-mapped IPv6) has its own five-attempt confirmation budget per invitation; exhausting it only blocks that source, and malformed frames, JSON, certificates, or PAKE encodings never charge the invitation budget and are limited by a per-source token bucket (burst 5, refill 5 per minute, up to 4096 tracked sources, 10-minute expiry, with excess replies using `rate_limited`). Because budgets are keyed by address, clients sharing a NAT address share that source's budget; regenerate the invitation with `P` if it is exhausted.
- **Normal sessions**: a single TCP port with **TLS 1.3** (`qfs-session/1` ALPN); the client trusts only pinned server certificates, and the server requires a trusted client certificate (mTLS), so unpaired clients cannot call any business operation. The application layer uses versioned binary frames and messages reassembled per stream (max frame payload 1 MiB, max message 300 MiB, supporting intra-stream fragmentation and interleaving across streams). Incomplete message reassembly is bounded both per stream and in total (16 partial streams and the message-size budget for sessions; pairing uses tighter 64 KiB frames, 1 MiB messages, and 2 partial streams). After the client calls `capabilities`, both sides exchange heartbeat frames (`CONTROL`, stream 0); peers that do not negotiate receive no new frames, and the protocol has no broadcasts. File contents stream in chunks (at most 1 MiB each) multiplexed across logical streams on one connection; the receiver applies per-stream window/credit backpressure, and confirmations and credit are merged only at checkpoints (default 32 MiB or 2 seconds), file completion, or errors, so control traffic never competes for bandwidth.
- **Limits, timeouts, and compatibility**: the agent admits at most 64 concurrent connections (8 per normalized peer address, 4 pairing), bounds TLS handshakes to 10 seconds, reuses TLS server contexts keyed by the SHA-256 trust snapshot, and closes idle sessions (300 seconds) or idle executions (120 seconds while not busy). Negotiated clients send heartbeats every 5 seconds (including while paused) and fail a wait after 30 seconds without any inbound frame (120 seconds for long operations such as `hash`, `table_get`, `exec_begin`, `exec_finish`); sends are chunked with cancellation checks and abort after 30 seconds without write progress. Cancelled remote transfers close the connection within `stop_join` (5 seconds) while the agent's execution thread cooperatively releases the root lock. New clients paired with older agents fall back to legacy deadlines (300 seconds for RPCs, 6 hours for long operations) and send no heartbeats; older clients paired with new agents receive no heartbeat frames but remain subject to server idle timeouts. All defaults live in `NetLimits` and can be overridden with a JSON object in `QFS_NET_LIMITS` (for example {"max_connections": 64, "handshake": 10, "session_idle": 300}).
- **Compression policy**: only portable hash snapshots use the Python 3.15 `compression.zstd` fast compression (with decompression limits and limits on entries, paths, and total size); SQLite files are never transferred, and file contents are never compressed, avoiding extra CPU, latency, and SSD write amplification.
- **Root permissions**: `qfs agent root add ... --mode ro|rw|full`. `ro` allows hashing, reading tables, directory listing, and read-only `--dry-run` preview (it may write `.qfs` metadata, tables, and locks inside the root); `rw` allows creating and overwriting files and directories but rejects every delete/quarantine/conflict removal; only `full` allows the destructive operations of `--delete`, `--force`, and `--no-quarantine`. Permissions are enforced at runtime: hashing/preview check before work, and actual writes/overwrites check the highest permission required by the plan when the execution session starts; insufficient permission rejects before any destination change.
- **Audit**: `<agent-state>/audit.jsonl` records time, device fingerprint, root alias/subpath, operation, result, error code, transferred bytes, plan digest, and quarantine ID; it never records private keys, pairing codes, file contents, or absolute paths. Each record carries `seq`, `prev`, and an HMAC-SHA256 `mac` keyed by the private `audit.key`; `audit.head.json` is an HMAC-signed head, appends take a cross-process lock with complete-write loops and field limits, rotation to `audit.jsonl.1` is chain-verified, legacy logs are anchored during upgrade, and only a trailing partial line is truncated under the lock. `qfs agent audit verify` checks the audit chain, reports current/rotated record counts and any recovered trailing bytes, and exits with code 2 on corruption. `exec_begin` is written before unfinished records or partials are cleaned, and a pre-finalization `exec_finish` audit precedes table updates, deletions, quarantine purge, or record removal; a failed audit write rejects the operation and preserves state.
- **Path safety**: roots and subpaths must be real directories and cannot traverse links or reparse points. Every root-relative path (local scans, snapshots, tables, plans, URI subpaths, and agent execution) rejects C0/C1/DEL control characters, absolute paths, empty or `.`/`..` segments, any `.qfs` segment (any case; only the exact root-level `.qfs` directory is ignored, while any other reserved-name segment—including a differently-cased root entry on case-sensitive filesystems—is skipped with a warning during scans, and snapshots, tables, plans, and URIs reject them), and paths longer than 32,768 UTF-8 bytes. Windows-only rules (backslash, `: < > " | ? *`, trailing spaces/dots, and reserved device names such as `CON`/`NUL`/`COM1`) apply to the Windows profile and to remote URI subpaths on every platform; POSIX names such as `a:b`, `CON`, or `foo.` remain valid for local `posix` tables and snapshots but are rejected when targeting Windows or through a remote URI. Remote URI subpaths stay strictly Windows-compatible on every platform, whereas the receiving agent validates a subpath over RPC against its own local filesystem profile (so a POSIX agent accepts POSIX-only names that the URI parser rejects). Snapshots validate against their declared or target profile, tables against the stored profile, and planning/agent execution against the target or local profile. Protocol errors carry only stable error codes and non-sensitive parameters such as root alias and subpath.
- **File identity (TOCTOU)**: hashing, local transfers, and remote uploads open files through `safeio` relative to the scan root (POSIX stepwise `openat` with `O_DIRECTORY`/`O_NOFOLLOW` and `fstat` identity checks; Windows handle final-path and attribute checks), then read only from the validated descriptor instead of reopening by path. Local sink commits revalidate the destination parent chain and parent directory identity before the atomic replace; directory creation, quarantine moves, obstacle deletion, and mirror deletion recheck parent chains first.
- **Response and rule limits**: `dir_list` uses a bounded-memory heap scan over directory entries (the directory is still traversed once) and supports stable name-cursor pagination (`limit`/`cursor`, 1–10,000 entries per call, `next_cursor`/`truncated`); clients without pagination parameters still receive a full listing capped at 10,000 entries, and `remote_list_dir` gathers all pages while tolerating older agents. `table_get` prechecks `DEFAULT_MAX_ENTRIES` and maps oversized payloads to `snapshot_too_large` (`table_error` remains for table failures). Hash/plan rules sent to an agent allow at most 512 patterns, 1,024 characters per pattern, and 65,536 UTF-8 bytes in total; audit records validate alias and subpath before writing.
- **Structured logging (opt-in)**: disabled by default (no stderr/file output). Enable with `QFS_LOG_LEVEL` (`debug`/`info`/`warning`/`error`/`critical`/`off`) and optionally `QFS_LOG_FILE` / `QFS_LOG_MAX_BYTES` (default 10 MiB, rotation to `.1`). JSON lines carry timestamp, level, component, event, correlation ID, and exception type/sanitized message; path fields and absolute paths in text are hashed, while key/secret/PEM/pairing-code/token/payload fields become `[REDACTED]` and byte fields record only length. Files are created with private `0600`/ACL permissions; write, rotation, or permission failures warn once and disable logging without blocking the operation. Enabling logging without a file writes JSON lines to stderr.
- **Plan binding and execution records**: after showing the plan and obtaining confirmation, the sender sends the source snapshot, destination table baseline digest, and plan fingerprint to the agent; the agent rebuilds the plan locally and checks the baseline, fingerprint, and conflict/obstacle safety conditions, rejecting execution on mismatch or stale tables. Execution state lives in `<dst-root>/.qfs/executions/*.sqlite3` (incremental batched commits): removed after full success; failures, cancellations, and disconnects keep an unfinished record, and unfinished records forbid `--use-existing-tables` until a fresh rehash. Quarantine lives in `.qfs/quarantine/<id>`, is kept on failure/interruption, and is purged only after full success of the current execution.

### Agent configuration and startup

```powershell
# Optional: override the state directory (defaults above)
$env:QFS_AGENT_STATE_DIR = "D:\qfs\agent-state"

# Persistent configuration
qfs agent config show
qfs agent config set-listen 0.0.0.0:7443
qfs agent root add backup D:\backup --mode ro
qfs agent root list
qfs agent root set-mode backup ro
qfs agent root remove backup

# Foreground start (reads persistent configuration); flags can override for this run
qfs agent --listen 0.0.0.0:7443 --root backup=D:\backup:ro
```

- Default listen address is `127.0.0.1:7443`; for cross-device use, listen explicitly on a LAN address (such as `0.0.0.0:7443` or a specific interface IP) and allow the TCP port through the firewall. There is no UDP broadcast or auto-discovery — only explicit `host:port`.
- Root aliases allow only letters, digits, dots, underscores, and hyphens (starting with a letter or digit, at most 64 characters); aliases must be unique and roots must not overlap or nest. `--root` replaces the entire root set for this run.
- Press `P` in the foreground terminal to generate and display a one-time pairing code; `Ctrl-C` exits (releasing the listener and locks). A non-TTY stdin cannot generate pairing codes.
- Trust management: `qfs agent peer list`, `qfs agent peer revoke <fingerprint-or-unique-prefix>`. Revoking a client disconnects its active sessions within one watchdog interval and blocks further execution checkpoints (`exec_begin`, file commit, `exec_finish` cleanup and table updates); an unreadable or corrupt trust store fails closed (`trust_error`). `qfs agent audit verify` checks the audit chain (reporting current/rotated record counts and any recovered trailing bytes) and exits with code 2 on corruption.

### Pairing and client management

```powershell
# After pressing P on the agent, on the client:
qfs pair qfs://192.168.1.20:7443 --name office-pc
qfs peer list
qfs peer remove office-pc
```

The client state directory can be overridden with `QFS_CLIENT_STATE_DIR`. Device identifiers are SHA-256 fingerprints of the certificate DER (64 hex characters); removal/revocation on the command line accepts a unique prefix or the display name. Reinstalling identities or replacing certificates requires pairing again.

### Remote hash, read-only plan, and encrypted push sync

```powershell
# 1) Build the dst table locally on the remote agent (no file contents over the network)
qfs hash qfs://192.168.1.20:7443/backup --role dst
# 2) Build the src table locally
qfs hash D:\source --role src
# 3) Read-only comparison (no scanning, no table writes)
qfs plan D:\source qfs://192.168.1.20:7443/backup --delete --no-pager
# 4) Refresh both sides locally and print the dry-run plan
qfs sync D:\source qfs://192.168.1.20:7443/backup --dry-run
# 5) Preview using existing tables (no scanning/rehashing)
qfs sync D:\source qfs://192.168.1.20:7443/backup --dry-run --use-existing-tables
# 6) Full remote sync (refresh source and remote destination tables locally, then push differing files)
qfs sync D:\source qfs://192.168.1.20:7443/backup
qfs sync D:\source qfs://192.168.1.20:7443/backup --delete --yes
qfs sync D:\source qfs://192.168.1.20:7443/backup --delete --force --no-quarantine --yes
```

- In `qfs://HOST[:PORT]/ALIAS[/SUBPATH]`, `ALIAS` is a root alias configured on the agent; `SUBPATH` maps to a real directory inside the allowed root, and hash tables and state live under that target directory's own `.qfs` (for example `.../backup/photos` uses `D:\backup\photos\.qfs`).
- By default, sync refreshes the `src` table locally, then asks the remote agent to refresh the `dst` table locally in parallel, retrieves a portable snapshot, and compares locally on `src` using the destination path profile. After confirmation it sends the source snapshot, destination baseline, and plan fingerprint; the agent re-verifies and regenerates the identical plan, then accepts differing files in chunked streams (new files, overwrites, empty files, directory creation), writing each chunk into `.qfs/partial/<job_key>.part`, flushing at checkpoints, and persisting the portable JSON resume state before merging credit. The destination-local BLAKE3 digest is authoritative; the file is atomically replaced and the original `mtime` is set. On completion the agent updates the destination `.qfs` table, then deletes extras or purges the current quarantine according to the options. Any file failure, disconnect, or cancellation skips mirror deletion and keeps checkpoints, unfinished records, and quarantine.
- `--use-existing-tables` skips hash scanning and recomputation and uses existing tables directly; missing tables, mismatched exclude rules, unfinished execution records, or stale-table risk produce errors or warnings, and refreshing remains the recommended default. The execution phase still updates the destination table from actual results.
- `--delete`/`--force`/`--no-quarantine` follow the same semantics as local sync and are constrained by remote root permissions: `rw` allows writes/overwrites but rejects deletions; only `full` allows destructive operations; `ro` is rejected before an execution session is created. Interactive delete confirmation matches local sync, and non-TTY runs need `--yes`. `--no-quarantine` permanently deletes conflicting items without a copy; both the plan and confirmation text warn that this is irreversible.
- Remote transfers reuse `TransferControl` and the Rich dashboard/hotkeys (Space two-stage pause, `S` speed modes, `↑/↓` manual concurrency, `H/?` help, `Q` double cancel, `Esc` undo, Auto → Full → Medium → Low); rate limits apply to network bytes sent; cancellation keeps completed files and checkpoints. In remote mode, Auto mode only monitors local CPU, memory, and send throughput and does not include remote disk activity protection; the CLI prints this limitation explicitly.
- **Remote hash progress streaming**: during the hash RPC the agent sends `scanning`/`hashing`/`done` control frames (files, bytes, totals) over the existing TLS connection; the sender renders **dual-end progress** (one row for the source and one for the destination, with rate and ETA), so a slow destination no longer shows only source 100% with no status.
- **Parallel hashing on both ends**: the local source table and the agent-side destination table are built concurrently; wall time is the slower side, and a remote failure or sender cancellation stops the other side immediately.
- After a disconnect, process exit, or cancellation, re-running the same command (with default table refresh) clears old unfinished records and resumes from the destination-confirmed checkpoint offset without retransmitting completed files; `--use-existing-tables` is rejected while unfinished records exist. Only one execution session holds the lock per destination root; a second execution reports that the root is busy.

### Wizard remote flow

In the `qfs wizard` config page, switch "Target type" to "Remote device (paired agent)" to reuse the whole wizard:

- Pair first with "Pair device..." or choose from paired devices; the config page loads allowed roots in the background and shows `ro`/`rw`/`full` permissions. An `ro` root fails with a permission error before preview (nothing is written); `rw` can execute pushes without deletion; only `full` can execute `--delete`/`--force`/`--no-quarantine`.
- Enter a subpath manually or pick it in the remote directory browser; the browser shows only directories inside the current allowed root and cannot escape it.
- "Generate plan" runs local `src` hashing, remote agent local `dst` hashing, snapshot exchange, and local comparison in the background; the preview page, confirmation dialogs (overwrite/delete/quarantine warnings, conflict auto-enabling of delete and force), execution dashboard/hotkeys, cancel back to preview, pause and exit, temporary exit, and restore all match local wizard behavior. Execution uses the same remote push/checkpoint/execution-record/quarantine logic; failures or temporary exits keep unfinished records and checkpoints; restoring a session revalidates and recomputes the plan.
- The session list shows the remote URI (`qfs://HOST:PORT/ALIAS[/SUBPATH]`), and search covers device name, fingerprint, root alias, and subpath; restore/reuse/rename/delete keep the remote target settings. Session files store only device fingerprint/display name/endpoint/root alias/subpath and permission display values, never private keys, certificates, or pairing codes.

### Offline signed snapshots (export, import, and offline planning)

Useful when the two sides cannot be online at the same time and metadata must travel by removable media or manual transfer:

```powershell
# Build role tables locally on both sides first (qfs hash ... --role src|dst), then export signed .qfsnap files
qfs snapshot export D:\source --role src --output E:\xfer\source.qfsnap --valid-for-hours 24
qfs snapshot export D:\backup --role dst --output E:\xfer\backup.qfsnap

# After carrying them over, verify and import into the local store (idempotently rejecting duplicates by file hash; role tables are not overwritten)
qfs snapshot import E:\xfer\source.qfsnap
qfs snapshot import E:\xfer\backup.qfsnap
qfs snapshot list
# Read-only offline comparison referencing imported snapshots (roles must match)
qfs plan snapshot:snap-0123456789abcdef snapshot:snap-fedcba9876543210 --delete --no-pager
# One side may also be an imported snapshot while the other is a local table or a remote URI
qfs plan D:\source snapshot:snap-fedcba9876543210 --no-pager
qfs plan snapshot:snap-0123456789abcdef qfs://192.168.1.20:7443/backup --no-pager
qfs snapshot remove snap-0123456789abcdef
```

- **Format and signatures**: `.qfsnap` contains magic/version, a canonical JSON signed header (role, device fingerprint, self-signed certificate PEM, creation time, optional expiry time), an Ed25519 signature, and a compressed portable snapshot payload. Export uses the local client device identity (`QFS_CLIENT_STATE_DIR`; created if absent) and reads the existing role table. Import verifies the signature with the certificate in the signed header, checks the device fingerprint, strictly decodes the snapshot, and validates content digest, size, entry/path limits, and role consistency. Flipping any byte of the header or payload fails signature/integrity validation and is rejected.
- **Metadata is not encrypted**: signatures prove origin and integrity only; **file names and paths are not encrypted**. Transfer snapshot files through trusted channels and compare device fingerprints manually. On import, a signing device that is this machine or a paired device is marked trusted; unknown devices can still be imported with explicit warnings and recorded fingerprints. Expiry (`--valid-for-hours N`, optional; no expiry when omitted) is reported at import and offline planning time but does not block use by default; pass `--require-trusted-snapshot` and/or `--reject-expired-snapshot` to `snapshot import` or `qfs plan` to enforce current signer trust and non-expiry.
- **Import store**: defaults to `snapshots/` inside the client state directory (override with `QFS_SNAPSHOT_STORE_DIR`); the index and snapshot files are written atomically with private permissions and never overwrite `.qfs/hashes-*.sqlite3`. `snapshot list` shows reference, role, entry count, device status, import time, and expiry status; `snapshot remove REF` deletes the entry and file.
- **Offline planning boundaries**: `qfs plan` only previews differences from imported snapshot metadata; it never writes the destination, never runs sync automatically, and cannot prove the destination's current content is unchanged. **Actual execution (`qfs sync`/wizard) still needs a connection to the destination to verify the baseline** or a fresh rehash. Offline planning also checks that both sides use identical exclude rules and that no path collisions occur under the destination path profile.

### Current limitations and later phases

- The first acceptance target is Windows ↔ Windows; path rules are abstracted as `windows`/`posix`/`macos` (SQLite `path_key` values are never moved across devices; keys are recomputed from portable snapshots using the destination rules, and source paths that collide under destination rules report an error). POSIX names that Windows rejects (for example `:` or trailing dots) may exist in local `posix` tables and snapshots, but are rejected for Windows targets and remote URI subpaths.
- Remote hash/plan requests run on background threads in the wizard; the remote hash RPC is a single task, so `Ctrl+X` temporary exit while remote hashing waits for that task to return (local hashing can stop sooner at task boundaries).
- The protocol has no auto-discovery and no automatic reconnect (capability-negotiated heartbeats exist only for liveness and idle detection); root locks are released when a process exits. Remote disk pressure and free space are checked only when establishing a session and at key points; Auto mode has no remote disk activity monitoring. Quarantine directories left by earlier unfinished executions are kept for manual recovery; a new successful execution purges only its own quarantine.
- Offline snapshots support read-only `qfs plan` comparison only, not `qfs sync` writes; snapshots signed by devices with expired certificates are rejected; the import store is not garbage-collected — inspect with `snapshot list` and remove with `snapshot remove`.

## Transfer dashboard

Enabled only on an interactive terminal (stdout is a TTY); it redraws in place with `rich.live` without entering the alternate screen, and the cursor is hidden and restored by Rich. Every frame is rebuilt from the same locked snapshot, so the total progress and all active file rows refresh together — never just the first row while lower rows stay stale. When the terminal height is insufficient only the rows that fit are shown, with an explicit "N more active threads hidden" line.

- First row: total progress bar, percentage, done/total size, smoothed total rate, and ETA.
- One row per active transfer thread: thread id, filename only, file progress bar, percentage, written/file size, file rate, and file ETA.
- File names show only the basename and are trimmed to a **fixed length** for the terminal width: the final extension is kept, and the remaining budget is split between head and tail with `…` in the middle; when the extension itself is too long it is ignored and the whole name is trimmed head/tail.
- **Fixed table columns**: every column width depends only on the terminal width, never on file name length, so changing file names cannot reflow the table or make the UI jump.
- Progress semantics: the denominator is the full size of all planned files; a valid resumed prefix counts as done at startup (and regresses if validation fails); rates count only newly written bytes this run; ETA uses a roughly 3-second smoothed rate and shows `--:--:--` when unknown.
- While paused, rate accounting and display stop (rate shows `--`, ETA shows `--:--:--`); on resume the smoothing state is cleared and re-warmed with fresh samples.
- Files being retried show `↻retried/total attempts` at the start of their row (for example `↻2/3`); the marker clears on success.
- Non-TTY output starts no live dashboard and reads no keys; it still prints colored phase messages and the final summary.

### Keys

Active only during the transfer phase, and only when both stdout and stdin are TTYs.

| Key | Function |
| --- | --- |
| Space | While running: first press warns that the current files will finish before pausing and stops dispatching new files; press again while waiting to pause immediately at the next chunk boundary. While paused: resume and restore the previous mode |
| `S` | Cycle speed modes: Auto → Full → Medium → Low → Auto |
| `↑` / `↓` | Manually raise or lower the worker count (1 to the cap, ±1 per press); manual mode disables automatic scheduling, and pressing `S` to switch speed modes restores automatic control |
| `H` or `?` | Open/close key and status help |
| `Q` | First press arms cancel confirmation; press `Q` again to cancel remaining work while keeping checkpoints and valid resume progress; any other key disarms |
| `Esc` | Close help, disarm cancel confirmation, or cancel a pending "wait for current files" pause request |
| `Ctrl-C` | Force interrupt; valid checkpoints are kept and the next run resumes from them |

## Speed modes and protection

The default is **Auto**, which starts with low concurrency and increases it by 1 every monitoring window until the maximum (determined by resource budgets and `--jobs`) or until no queued work remains; it no longer stops or backs off because a single step's throughput gain is small. Calibration records the highest smoothed throughput and its concurrency as `peak_rate` and `peak_workers`; Medium/Low rate limits are computed dynamically from that peak instead of fixed constants.

| Mode | Concurrency | Overall rate limit | System protection |
| --- | --- | --- | --- |
| Auto | Ramps up to the cap or until the queue empties during calibration; uses `peak_workers` afterwards, stepping down under pressure and back up on recovery (never above `peak_workers`) | None | Two consecutive windows with CPU ≥ 75%, available memory < 15%, or disk active time ≥ 85% reduce concurrency; two consecutive windows with CPU ≤ 55%, memory ≥ 15%, and disk activity ≤ 60% raise it again |
| Full | Ramps up to the cap or until the queue empties during calibration; uses `peak_workers` afterwards (no automatic increases/decreases) | None | **Completely ignores** CPU, memory, and disk activity protection |
| Medium | `max(1, peak_workers // 2)` | `peak_rate × 50%` | No automatic load protection; fixed concurrency and overall rate limit |
| Low | `1` | `peak_rate × 10%` | No automatic load protection; single thread |

- The rate limit is a token bucket shared by **all transfer threads** and limits only newly written bytes; reading resumed prefixes for validation is not rate-limited.
- Choosing Medium/Low before calibration finishes is remembered; calibration continues and applies the resulting concurrency and rate limit immediately afterwards. The UI marks this as "calibrating / pending calibration".
- Disk active time prefers system counters: Windows uses PDH `\PhysicalDisk(_Total)\% Idle Time`, Linux uses `io_ticks` from `/proc/diskstats`. If unavailable it degrades safely without affecting transfers; Full mode never uses these counters and is not subject to protection.
- Auto-mode CPU/memory/disk protection affects transfer concurrency only; `--jobs` remains an additional hard cap.

## Safety and consistency

- **Content decision**: 32-byte BLAKE3 digests. The cache reuses a digest only when `kind`, `size`, `mtime_ns`, and `ctime_ns` are unchanged and the recorded file identity matches (`file_id` falls back to the legacy fields when either side is unavailable); content changes that deliberately preserve all cached metadata require `--rehash`.
- **Source read-only**: except for the `SRC/.qfs` state directory (hash tables, table-build temp files, process lock), qfs never writes or modifies source files. The source directory must allow creating `.qfs`; read-only source volumes are rejected.
- **Hash tables**: one SQLite file per side; tables are built in a temporary database and atomically replaced. `meta` stores schema version, role, `rules_json`, `rules_sha256`, version, and timestamps; schema v2 also stores per-entry `ctime_ns` and `file_id` cache fingerprints. Legacy v1 tables are rebuilt automatically by `qfs hash` and default `sync` table refreshes; other readers report that a rehash is required.
- **Directories**: roots must be real directories; identical, nested, or overlapping roots are rejected. Concurrent runs are excluded with a non-blocking exclusive `.qfs/lock`.
- **Special items**: symlinks, directory junctions, other reparse points, and non-regular files are not followed, copied, or deleted; they only produce warnings and type-conflict obstacles.
- **Planning conflicts**: when the two sides disagree on the type at a path or the destination item is special, the whole sync stops before writing any destination file by default.
- **Delete confirmation**: `--delete` deletes only extra files explicitly listed from the destination table, then tries to remove empty directories bottom-up; directories containing excluded content, special items, or new content are kept with an explanation. Type obstacles are moved into `.qfs/quarantine/<run-id>` only with `--delete --force` and confirmation; the quarantine is purged only after every transfer succeeds, and any failure keeps it and reports the path. With `--no-quarantine`, conflicting items are permanently deleted before transfer with no quarantine copy; CLI confirmation warns that recovery is impossible, and the wizard shows "delete conflicting items directly (no quarantine)" with a no-copy warning.
- **Quarantine content limits**: if a conflicting directory contains excluded items, special items, unreadable entries, or content outside the deletion plan, it cannot be safely quarantined or deleted directly; sync reports an error and keeps everything. `--no-quarantine` also revalidates during deletion that each item still matches the snapshot plan and its type is unchanged; links, special items, or unplanned content stop the operation immediately.
- **Atomic transfer**: writes to `.qfs/partial/<job>.part` on the destination while hashing BLAKE3 on the fly; every 32 MiB or about 2 seconds it `fsync`s the partial file and atomically writes the progress JSON. The final digest must equal the planned source digest; then it sets the source `mtime` and atomically replaces the destination, so destination paths never expose half-written files.
- **Resume**: on restore, the job key, path, digest, size, and progress are validated; excess tail bytes are truncated back to the checkpoint, and missing or corrupted state restarts from zero. Resume re-reads the prefix into the hasher so the final digest covers both the old prefix and new data; if prefix validation causes a digest mismatch, it discards and retries once from zero. Source files that changed after planning (size/content) are skipped while keeping the existing destination file; they are never overwritten implicitly.
- **Failure policy**: per-file automatic retries (exponential backoff with jitter); when retries are exhausted the file is warned once and skipped while other files continue. Any file failure or cancellation skips mirror deletion and keeps valid resume progress and quarantine. The next run cleans orphaned resume files that no longer match pending jobs.
- **Interrupt/cancel**: exit code 130; completed atomic replacements are kept and the destination hash table is updated for completed items; source changes and read/write failures preserve the original destination files.

## Exit codes

| Exit code | Meaning |
| --- | --- |
| `0` | Success or nothing to do |
| `1` | File transfer/delete failures, skipped items, or hash-table update failure |
| `2` | Argument, root, hash-table, preflight, conflict, or delete-confirmation errors |
| `130` | User cancellation, interruption, or `Ctrl-C` |

## Tests and acceptance

Automated tests can be run on your behalf (currently authorized for this project) or run locally. The test directory must always be supplied explicitly (an in-memory `R:` drive is recommended to avoid SSD writes). If neither an environment variable nor `--basetemp` is given, pytest stops before running any test (exit code `4`).

Option 1: environment variable (`QFS_TEST_DIR`, alias `QFS_TEST_TMP`):

```powershell
$env:QFS_TEST_DIR = "R:\qfs-test-tmp"
uv run pytest -p no:cacheprovider
```

Option 2: explicit `--basetemp` (takes precedence over the environment variable):

```powershell
uv run pytest --basetemp=R:\qfs-test-tmp -p no:cacheprovider
```

- The test root and each test's `tmp_path` are created automatically; every test generates its files under that directory instead of the system temp directory.
- **Only when every test passes** (no failures/errors) does pytest clean the whole test directory before exiting and print the result; failures, errors, cancellations, or uncollected tests keep the directory and files and print the retained path for troubleshooting.
- Safety checks: the test directory must not be a drive root, the current directory or an ancestor, the home directory or an ancestor, a regular file, or a symbolic link, junction, or other reparse point; every existing ancestor of the absolute path is checked with `lstat` before `resolve()` follows a link, and cleanup repeats the parent-chain check before deleting. An existing non-empty directory is only accepted when it contains nothing but `test_*` entries (pytest's old temp directories), otherwise tests stop to avoid accidental deletion.

The repository's `tests/` cover excludes and planning, SQLite roles/cache, portable snapshot codecs and destination path profiles, terminal escape neutralization and safe rendering, unified relative path rules across profiles/URI/snapshots/tables/plans/agent execution, colors, mode control and calibration up to the cap, pause stages, fixed-length file names and fixed-width dashboard layout, manual concurrency adjustment, retry status, resume/overwrite safety, confirmed deletion, conflict quarantine and `--no-quarantine` deletion, skipping mirror deletion on failures, language detection/recursive translation coverage/localized help, plan pager wrapping/scroll state/resize anchors/help overlay/`--no-pager`, session storage/search/filter/sort/option modes/rename, wizard TUI language and home/session list/new/config smoke plus confirmation/conflict auto-enable/direct delete without quarantine, device identity, private-state permission/reparse enforcement and trust stores, file-identity TOCTOU checks (`safeio` including Windows handle validation, 8.3 short-name normalization, and injected symlink races), frame/message fragmentation and limits, URI parsing, TLS 1.3 + SPAKE2 one-time pairing (wrong code, replay, expiry, certificate mismatch, untrusted client, per-source failure budgets and malformed-request rate limits), capability negotiation/heartbeats/connection and reassembly limits/trust revocation, agent configuration/roots/audit and audit-chain verification/rotation/tamper/concurrency, remote hash/plan/`--dry-run`/`--use-existing-tables`/permission and rule errors/lock busy, remote push (multi-file concurrency/empty files/directories/overwrites/mirror deletion), conflict quarantine and `--no-quarantine`, unsafe obstacles rejected, failed/disconnected runs keeping execution records and quarantine, checkpoint resume offsets, stale baseline/plan mismatch/root lock busy, wizard remote targets and pairing/allowed roots and permissions/remote directory browsing/confirmed execution/permission denied/stale baseline/resume/temporary exit, offline signed snapshot export/verify-import/tamper rejection/unknown device and expiry hints/duplicate import/import-store management/offline planning with rule and role checks, build tool paths/commands/cleanup/safety/isolated-environment smoke and artifact layout, version and tag mapping, dynamic package metadata, `--version` build info, bilingual changelog/release-notes/README/SECURITY consistency guards, release tool `prepare` migration and skeleton generation/`verify`/signed-tag preconditions/built-metadata and checksums, unified tools entry, demo-tree scenarios and safe cleanup, `devtool` status/merged branches/text hygiene/signature headers/allowlist and web-flow policy/temporary-GPG integration/GPG health, certificate validity/warnings, strict snapshot trust/expiry flags, structured logging/redaction/robustness exception narrowing, fixed-seed protocol and path fuzz boundaries, build lock/checksum boundaries, GitHub workflow and community-file configuration assertions, four-language help, server directory pagination/table snapshot/rule limits, and test-directory selection, safety checks (including injected reparse attributes, directory symlinks, and Windows junctions in any existing ancestor), automatic cleanup (including Windows read-only Git objects), and `tmp_path` placement (currently 286 tests). AI can run the test suite and fix failures, but performance/disk-stress benchmarks, real large-file sync, real two-machine network transfers, and real TTY interaction acceptance remain manual. Before committing, do a `--help` startup check and verify Git signatures. It is recommended to also manually verify real hotkeys, terminal resizing, the full wizard flow, and resume with a few small files in a temporary directory, and to verify loopback/LAN pairing, remote hashing, and encrypted push sync between two devices.

Maintenance and acceptance tools live in `tools/` (see [tools/README.md](tools/README.md)): both direct script invocation (`python tools/<script>.py`) and a unified entry point (`python -m tools <build|release|demo|devtool> [args...]`) are supported, with a shared exit-code convention (0 success / 1 check failed / 2 argument or confirmation missing / 130 interrupted).

- **Demo tree**: `python tools/make_demo_tree.py --root R:/qfs-pager-demo [--scenario pager|wizard|resume] [--seed N]` creates `src`/`dst` plus a `.qfs-demo-root.json` marker (`pager` is the default long-path plan demo with 5 identical/10 new/10 overwritten/12 extra/18 conflicts; `wizard` is a small wizard demo; `resume` has a few deterministic binary files for resume demos, about 2 MiB in total). The tool only creates directories and never builds hash tables; `--clean` only removes a demo root carrying a valid marker with no links/reparse points, and refuses missing/mismatched markers and non-empty unmarked directories.
- **Repository maintenance**: `python tools/devtool.py status [--json]` shows branch/work tree/upstream/recent tags/merged and unmerged branches; `merged-branches [--base main] [--prune --yes]` is a dry-run by default and only deletes with both `--prune --yes` (plain `git branch -d`); `check-text [--path ...]` read-only reports UTF-8/BOM/lone CR/mixed line endings/trailing whitespace/missing final newline (binaries skipped); `check-signatures [--base REV] [--limit N] [--crypto] [--mode pr|main --allowed-signers-file PATH]` inspects `gpgsig` headers and, with `--crypto`, verifies signatures via `git verify-commit --raw`; strict mode checks `VALIDSIG` fingerprints against the trusted base allowlist and restricts web-flow keys to merge or Dependabot commits; `gpg-health` checks `gpg`/`gpgconf` and suggests `gpgconf --kill gpg-agent keyboxd` on failure.
- **Build and release extras**: `python tools/release.py verify --dist DIR` additionally checks `qfs` wheel/sdist file names and embedded metadata versions; `python tools/release.py checksums --dist DIR [--write | --check]` prints, atomically writes, or verifies `SHA256SUMS.txt`; only top-level regular files are accepted, and verification rejects extra files, subdirectories, symlinks/reparse points, duplicate or non-top-level manifest entries, and missing/mismatched digests.
- Tool tests are part of pytest (`test_build_tool.py`, `test_release_tool.py`, `test_demo_tree.py`, `test_devtool.py`, `test_tools_entry.py`), using `tmp_path`, temporary Git repositories, and `monkeypatch`, with no real private keys and no disk-stress benchmarks; test-directory cleanup handles the read-only attribute of Windows Git object files.

## Known boundaries

- Phases 1–4 of the cross-device plan are implemented: pairing, remote local hashing, snapshot exchange, read-only planning and `--dry-run` preview, streaming push writes/overwrites/deletes/conflict quarantine and checkpoint resume over one TLS 1.3 connection, wizard pairing/remote target/allowed root/subpath selection/permission display/remote preview/execution/pause/resume, and signed `.qfsnap` offline snapshot export, import, and `qfs plan` comparison. Local path sync keeps its existing behavior.
- ACLs, permission bits, hidden attributes, and sparse layout are not saved or synchronized; only file contents are synchronized, and source modification time is set on write.
- Links, junctions, and reparse points are never automatically synchronized or deleted; handle them manually.
- Single files are not split into parallel chunks; concurrency is per file, and BLAKE3 hashes a single large file sequentially from its validated descriptor (mmap is no longer used).
- The live dashboard and hotkeys require a TTY; redirected/piped output only prints colored text.
- The metadata cache has a known theoretical blind spot; use `--rehash` for changes that may keep size and time.
- Disk activity protection depends on system counters; when unavailable, Auto falls back to CPU/memory metrics and throughput adaptation only.

## License

Copyright 2026 ProgrammerMAX.

This project is licensed under the Apache License 2.0; you may use, modify, and distribute it under the terms of that license. The full text is in [LICENSE](LICENSE), and every source, test, and script file carries the license header.
