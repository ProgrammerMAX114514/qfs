# AGENTS.md

Guidance for AI coding agents working in the qfs repository. Follow it together
with [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md), and
[docs/review-workflow.md](docs/review-workflow.md).

## Project map

- `src/qfs/`: product package (CLI, local sync engine, wizard, cross-device
  agent/client, release documentation guards, version helpers).
- `tests/`: pytest suite; the test directory must be supplied explicitly.
- `tools/`: maintenance tools (`build.py`, `release.py`, `devtool.py`,
  `make_demo_tree.py`); usable directly or via `python -m tools <tool>`.
- `docs/`: release checklist and review workflow.
- `CHANGELOG.md` / `CHANGELOG.zh-CN.md`, `.github/release-notes/`,
  `README.md` (English) / `README.zh-CN.md` (Chinese), `SECURITY.md`,
  `CONTRIBUTING.md`, `NOTICE`.

## Environment and commands

- Python 3.15 with `uv` and the repository `.venv`. Never install packages into
  a global Python or another virtual environment.
- Tests require an explicit directory; otherwise pytest exits with code 4.
  Prefer an in-memory drive to avoid SSD wear:

  ```powershell
  .venv\Scripts\python.exe -m pytest --basetemp=R:\qfs-test-tmp -p no:cacheprovider
  # or: $env:QFS_TEST_DIR = "R:\qfs-test-tmp"; uv run pytest -p no:cacheprovider
  ```

  When `PYTHONPATH` is injected by an outer harness, run with it unset
  (`env -u PYTHONPATH ...`) so the test-directory cleanup hook can work.
- Common checks:

  ```powershell
  python -m compileall -q src tests tools
  python tools/release.py verify
  python tools/devtool.py check-text
  python tools/devtool.py check-signatures --base main
  ```

- Build standalone executables only when needed (creates an isolated env and
  is not part of default tests):

  ```powershell
  uv run python tools/build.py
  ```

## Hard rules

- Never commit directly to `main`. Create a branch from `main` using the
  prefixes in `CONTRIBUTING.md` (`feat/`, `fix/`, `docs/`, `ci/`, `test/`,
  `chore/`), then merge with `--no-ff` and keep the branch.
- Every commit, merge commit, and release tag must be GPG-signed. Do not use
  `--no-verify` or bypass signing. If GnuPG agent/keyboxd errors occur, run
  `gpgconf --kill gpg-agent keyboxd` and retry.
- Merge commits only: never squash or rebase on `main`.
- Do not move, delete, or rewrite existing release tags; create a new version
  and signed tag for a new release.
- Two-account review is enforced on `main`: the author account writes, signs,
  pushes branches, and merges; `@BuddyPRReviewer` reviews and approves but
  never pushes, merges, or runs `gh auth setup-git`. When acting as the
  reviewer, follow the AI reviewer discipline in `docs/review-workflow.md`:
  inject the token only into that session, submit a long `COMMENTED` (or
  `CHANGES_REQUESTED`) review with AI disclosure and findings, then a separate
  short `APPROVED` citing the commit; verify beyond the diff. Do not spoof
  approvals.
- Never publish to PyPI or push tags/commits unless the task explicitly
  authorizes remote operations.
- Do not run performance or disk-stress benchmarks, full-disk scans, or
  real-data destructive syncs without explicit user approval. Tests use small
  data and `tmp_path` only.
- Do not commit `dist/`, `.venv/`, `.workbuddy/`, private keys, certificates
  (other than the public signing key in `.github/gpg-public-key.asc`), pairing
  codes, tokens, or real user paths/secrets.

## Change conventions

- Keep product strings in `src/qfs/i18n.py`: any new user-visible message must
  be added in all four languages (`en_US`, `zh_CN`, `zh_TW`, `zh_HK`) with
  matching placeholders. Developer tools and docs are not in product i18n.
- Update bilingual `CHANGELOG.md` / `CHANGELOG.zh-CN.md` `[Unreleased]`
  sections together with identical categories and bullet counts. Release notes
  for every released tag live in `.github/release-notes/`.
- Version has a single source: `__version__` in `src/qfs/__init__.py`. `tag`
  mapping is `0.1.0bN` ↔ `0.1.0-beta.N`; run `tools/release.py verify` after
  touching version, README, SECURITY, or release docs.
- Text files are UTF-8 with LF line endings (see `.gitattributes`), must end
  with a newline, and must not contain trailing whitespace. Do not mass-format
  unrelated files; use `python tools/devtool.py check-text` for read-only
  reports.
- Local sync safety invariants: BLAKE3 digests decide content identity; the
  source tree is read-only except `<src>/.qfs`; links/junctions/reparse points
  are never followed, copied, or removed; deletions require `--delete` and
  confirmation; mirror deletion is skipped on any failure.
- Remote/agent safety invariants: TLS 1.3 mutual authentication, one-time
  pairing code + SPAKE2, root permissions (`ro`/`rw`/`full`), plan/baseline
  fingerprint checks, persistent execution records and quarantine. Preserve
  these behaviors when editing `src/qfs/net/` and `remote_sync.py`.

## Releases

Follow [docs/release-checklist.md](docs/release-checklist.md). Bump
`src/qfs/__init__.py`, run `uv lock`, update both changelogs (`tools/release.py
prepare <tag> --date YYYY-MM-DD`) and release notes, update README version
lines and the SECURITY table, run the full test suite and `release.py verify`,
merge to `main`, then create the signed tag on the merge commit and push
`main` and the tag separately.
