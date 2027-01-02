# qfs 发布清单

每次发布按本清单逐步执行。仓库已公开于 `https://github.com/ProgrammerMAX114514/qfs`，`main` 分支保护启用后通过 PR 与双账号审查合并；发布由签名 tag 触发 GitHub Actions。

## 发布前

1. 确认 `main` 工作树干净，所有计划变更与测试已合并（经 PR 与 `@BuddyPRReviewer` 批准）；如 `docs/security-posture.md` 的人工/平台核验清单有条件执行，先完成并记录结果。
2. 从 `main` 新建发布分支 `chore/release-<tag>`。
3. 在 `src/qfs/__init__.py` 将 `__version__` 更新为目标规范版本（如 `0.1.0b3` 或 `0.1.1b0`）；运行 `uv lock` 并确认锁文件一致（无本地版本字段时 `uv lock --check` 应通过）；必要时运行 `uv sync --all-groups` 刷新 editable 元数据。
4. 更新 `README.md` 英文版本行（`Current version: **<tag>** (canonical version \`<canonical>\`...)`）、`README.zh-CN.md` 中文版本行（`当前版本：**<tag>**（标准版本号 \`<canonical>\`...）`）与 `SECURITY.md` 受支持版本表（新增当前行，旧行标为已被取代/历史参考）。
5. 确认 `CHANGELOG.md` / `CHANGELOG.zh-CN.md` 的 `[Unreleased]` 已记录全部变更，分类与条目数量对应；文末 compare 链接定义齐全（`[Unreleased]`、各版本 compare/tag 链接）。
6. 运行发布准备工具，把 `[Unreleased]` 迁移为新版本节、更新 compare 链接并生成双语发布说明骨架：
   ```bat
   python tools/release.py prepare <tag> --date YYYY-MM-DD
   ```
7. 人工完善两份发布说明（去掉全部 `TODO` 占位），并核对双语结构、日期与要点数量一致；确认 `[Unreleased]` 复位为空占位（英文 `Nothing yet.` / 中文 `暂无。`）。
8. 如有用户可见或维护流程变化，同步更新 `README.md`/`README.zh-CN.md`、`CONTRIBUTING.md`、`docs/review-workflow.md` 与 `AGENTS.md`，并更新两份 README 中的测试计数。

## 校验与验证

9. 运行静态检查：
   ```bat
   .venv\Scripts\python.exe -m compileall -q src tests tools
   python tools/release.py verify
   python tools/devtool.py check-text
   ```
   `verify` 必须退出码 0（打 tag 前不要带 `--tag`；`--tag` 仅用于已存在的 tag），`check-text` 必须通过。
10. 运行完整自动测试（显式测试目录，全通过后自动清理）：
    ```bat
    .venv\Scripts\python.exe -m pytest --basetemp=R:\qfs-test-tmp -p no:cacheprovider
    ```
    预期全部通过；失败修复后重新运行，不提交带失败测试的发布。
11. 检查 `git diff --check`，提交发布准备变更（GPG 签名）。若 `main` 已启用分支保护，则推送发布分支并通过 PR 获批后合并（merge commit）：
    ```bat
    python tools/devtool.py check-signatures --crypto --mode pr --base main --allowed-signers-file .github/gpg-allowed-signers
    ```
    提交到 `main` 必须经 `@BuddyPRReviewer` 批准（见 `docs/review-workflow.md`）；新推送会使旧批准失效。

## 打标签与发布

12. 确认已在 `main`、工作树干净且 CI 对合并提交全绿：
    ```bat
    git status --short --branch
    ```
13. 在合并提交上创建签名 annotated tag 并在本地复核：
    ```bat
    python tools/release.py tag <tag>
    python tools/release.py verify --tag <tag>
    ```
    创建后不移动、不删除、不重建已推送的 tag。
14. 分开推送 `main` 与 tag（两者独立，切勿漏推 tag）：
    ```bat
    git push origin main
    git push origin <tag>
    ```
    推送 tag 会触发 `.github/workflows/release.yml`（构建/发布拆分为两个 job）：只读 `build` job 用独立 keyring 导入 `.github/gpg-public-key.asc` 校验签名 tag 与版本文档，运行完整测试，构建 wheel/sdist（`uv build --no-build-isolation`）与两套 PyInstaller 产物，生成并校验仅含顶层普通文件的 `SHA256SUMS.txt`，读取 `.github/release-notes/<tag>.md` 注入 `**Full Changelog**` compare 链接并上传资产/正文工件；最小权限 `publish` job 下载工件、用 `sha256sum -c SHA256SUMS.txt` 复核后执行 `gh release create --verify-tag`（tag 含 `-` 时追加 `--prerelease`）。不发布到 PyPI。
15. 观察 Release 工作流全绿，核对 GitHub Release：
    - 标题 `qfs <tag>`、prerelease 标记正确、正文含 `Full Changelog` 链接；
    - 资产包含 wheel/sdist、单文件 exe、普通目录 zip（含 `qfs.exe`、`_internal`、LICENSE、NOTICE、两份 README）与 `SHA256SUMS.txt`；
    - 对下载的 `SHA256SUMS.txt` 可本地复核校验和；
    - 工作流失败时不要移动/重建已推送 tag：修复 `main` 上的 workflow 后通过 `workflow_dispatch`（输入同一 `tag`）重跑。
16. 若需要在当前环境验证独立产物，运行 `uv run python tools/build.py`，分别确认 `dist\single\qfs.exe` 与 `dist\normal\qfs\qfs.exe` 的 `--version` 输出与发布版本一致；归类目录可用以下命令校验版本与生成校验和：
    ```bat
    python tools/release.py verify --dist dist\python
    python tools/release.py checksums --dist dist\release --write
    python tools/release.py checksums --dist dist\release --check
    ```
17. 更新 `.workbuddy/plans/` 计划归档与项目记忆（若存在），记录版本、tag、CI/Release 结果与测试数。

## 远程仓库设置备忘（首次公开或重建时）

- 仓库设置：仅允许 merge commit（关闭 squash/rebase）、开启自动删除合并分支、关闭 auto-merge、开启 Discussions；启用 Private vulnerability reporting、secret scanning、push protection 与 Dependabot security updates。
- 分支保护（`main`，CI 通过且协作者就绪后启用）：
  - `required_status_checks`: `strict=true`，`contexts=["Verify and test"]`
  - `required_pull_request_reviews`: `required_approving_review_count=1`、`require_code_owner_reviews=true`、`dismiss_stale_reviews=true`、`require_last_push_approval=true`
  - `enforce_admins=true`、`restrictions=null`、`required_linear_history=false`、`allow_force_pushes=false`、`allow_deletions=false`、`block_creations=false`、`required_conversation_resolution=false`
- `@BuddyPRReviewer` 必须以 write 权限接受协作者邀请，CODEOWNERS 审查才生效。
- CI 的 `Verify and test` 现包含 `ruff check src tests tools` 与严格提交签名校验（base allowlist + web-flow 规则）；所有工作流 action 固定完整 SHA，顶层权限为 `contents: read`。升级 action 时同步更新 workflow 注释、`.github/dependabot.yml` 与 `tests/test_github_public_config.py` 中的固定 SHA 断言。
- 旧 tag（`0.1.0-beta`、`0.1.0-beta.1`）仅推送 ref，不回填 Release；从其后的新 tag 起由 `release.yml` 自动发布。`0.1.0-beta.2` 为首个由工作流自动发布的版本，`0.1.0-beta.3` 已按同一流程发布。

## 历史注意事项与踩坑记录

- **版本号双份漂移**：过去静态 `version` 与 `__init__.__version__` 可能不一致；现已统一为动态读取，`verify` 会拦截静态 `version` 残留。
- **Beta 标签与 PEP 440**：`0.1.0-beta` 在包元数据/锁文件中规范化为 `0.1.0b0`；不要直接把 `-beta` 写入 `__version__`，`tools/release.py` 会校验映射。
- **只更新一份日志或 README**：英文 `README.md` 与中文 `README.zh-CN.md`、双语 CHANGELOG/发布说明必须同步；`verify` 与测试会校验版本行、标题/日期/分类/条目数/占位标记。
- **CHANGELOG 末尾链接**：Keep a Changelog 引用定义会被解析器识别为尾部块；分类正文内部的链接定义会被拒绝；`prepare` 会同步更新 `[Unreleased]` 基线并新增新 tag 的 compare 行。
- **脏树打 tag**：`tools/release.py tag` 与 `verify --tag` 要求工作树干净，避免把未提交改动遗漏在发布之外。
- **忘记推送 tag**：仅推送 `main` 不会触发发布；`main` 与 tag 必须分别推送。
- **GnuPG 偶发故障**：若出现 `keyboxd` `Input/output error` 或签名代理超时，先执行 `gpgconf --kill keyboxd gpg-agent` 再重试签名/打 tag；不得使用跳过签名的选项。CI/Release 使用 `.github/gpg-public-key.asc` 校验 tag 签名（只含公钥，不依赖 repository secrets）。
- **构建产物 `-dirty`**：构建或运行 `--version` 时若工作树有改动会显示 `-dirty`，属正常提示；发布构建应在干净工作树完成。
- **首次 Release 工作流风险**：Python 3.15 + PyInstaller 在托管 runner 的首次运行需重点观察；涉及发布相关脚本/命令的改动，先在本地用相同命令演练 `uv build`、`tools/build.py`、`verify --dist`、`checksums`。
