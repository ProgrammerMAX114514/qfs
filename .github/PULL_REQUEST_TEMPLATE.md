## Summary

Describe the user-visible or maintenance change and why it is needed.

## Type of change

- [ ] Bug fix
- [ ] Feature / behavior change
- [ ] Documentation
- [ ] CI / tooling / maintenance

## Local verification

- [ ] `python tools/release.py verify` (and `verify --tag <tag>` / `--dist <dir>` when relevant)
- [ ] Full test suite passed with an explicit test directory (`--basetemp=R:\qfs-test-tmp` or `QFS_TEST_DIR`)
- [ ] `python tools/devtool.py check-text`
- [ ] `python tools/devtool.py check-signatures --base main`

## Checklist

- [ ] Commits are GPG-signed; the branch is up to date with `main`
- [ ] English and Chinese `[Unreleased]` entries added to `CHANGELOG.md` / `CHANGELOG.zh-CN.md` for behavior or tooling changes
- [ ] New user-visible strings added in all four languages (`en_US`, `zh_CN`, `zh_TW`, `zh_HK`) with matching placeholders
- [ ] Documentation updated for user-visible changes (`README.md` and `README.zh-CN.md` kept in sync)
- [ ] AI assistance disclosed where applicable
- [ ] CI check `Verify and test` is expected to pass

## Additional notes

Anything reviewers should know: design trade-offs, migration notes, security impact, follow-up work.
Merge with a merge commit only (squash and rebase are disabled); the author merges after
`@BuddyPRReviewer` approval. See `docs/review-workflow.md`.
