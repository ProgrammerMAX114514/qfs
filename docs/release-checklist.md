# qfs 发布清单

每次发布按本清单逐步执行。当前项目仅在本地发布（无远程、无 CI），未来建立 GitHub Public 仓库后再补充远程推送与 GitHub Release 步骤。

## 发布前

1. 确认 `main` 工作树干净，所有计划变更与测试已合并。
2. 从 `main` 新建发布分支 `chore/release-<tag>`。
3. 在 `src/qfs/__init__.py` 将 `__version__` 更新为目标规范版本（如 `0.1.0b0` 或 `0.1.1b0`）；运行 `uv lock` 并确认锁文件版本一致；必要时运行 `uv sync --all-groups` 刷新 editable 元数据。
4. 检查 `README.md` 当前版本行（`当前版本：**<tag>**（标准版本号 \`<canonical>\`...`）与 `SECURITY.md` 受支持版本表，将其更新为新 tag 与规范版本。
5. 确认 `CHANGELOG.md` / `CHANGELOG.zh-CN.md` 的 `[Unreleased]` 已经记录本次全部变更，分类与条目数量对应。
6. 运行发布准备工具，把 `[Unreleased]` 迁移为新版本节并生成双语发布说明骨架：
   ```bat
   python tools/release.py prepare <tag> --date YYYY-MM-DD
   ```
7. 人工完善两份发布说明（去掉全部 `TODO` 占位），并核对双语结构一致；必要时补齐 `[Unreleased]` 为空占位（英文 `Nothing yet.` / 中文 `暂无。`）。

## 校验与验证

8. 运行静态检查（工具说明见 `tools/README.md`，统一入口 `python -m tools <工具>` 与直接脚本等价）：
   ```bat
   .venv\Scripts\python.exe -m compileall -q src tests tools
   python tools/release.py verify
   python tools/devtool.py check-text
   ```
   `verify` 必须退出码 0（此时尚未打 tag，不要带 `--tag`）；`check-text` 只读报告文本卫生问题，需为 0。
9. 运行完整自动测试（显式测试目录，全通过后自动清理）：
   ```bat
   .venv\Scripts\python.exe -m pytest --basetemp=R:\qfs-test-tmp -p no:cacheprovider
   ```
   预期全部通过；如失败修复后重新运行，不提交带失败测试的发布。
10. 检查 `git diff --check`，提交发布准备变更（GPG 签名），并以 `--no-ff` 合并到 `main`。可用 `python tools/devtool.py check-signatures --base <基准>` 只读核对新提交均带签名头（需要实际密码学校验时加 `--crypto`，并可用 `gpg-health` 排查 GPG 环境）。

## 打标签与发布后

11. 确认已在 `main` 且工作树干净：
    ```bat
    git status --short --branch
    ```
12. 创建签名 annotated tag 并复核：
    ```bat
    python tools/release.py tag <tag>
    python tools/release.py verify --tag <tag>
    ```
13. 当前无远程，不执行 push；未来有远程时分别推送 `main` 与 tag（两者独立，切勿漏推 tag）：
    ```bat
    git push origin main
    git push origin <tag>
    ```
14. 若需要在当前环境验证独立产物，运行 `uv run python tools/build.py`，分别确认 `dist\single\qfs.exe` 与 `dist\normal\qfs\qfs.exe` 的 `--version` 输出与发布版本/构建信息一致；发布归类目录（如 `uv build --out-dir dist` 的 wheel/sdist）可用以下命令校验版本与生成校验和：
    ```bat
    python tools/release.py verify --dist dist
    python tools/release.py checksums --dist dist --write
    python tools/release.py checksums --dist dist --check
    ```

## 历史注意事项与踩坑记录

- **版本号双份漂移**：过去静态 `version` 与 `__init__.__version__` 可能不一致；现已统一为动态读取，`verify` 会拦截静态 `version` 残留。
- **Beta 标签与 PEP 440**：`0.1.0-beta` 在包元数据/锁文件中规范化为 `0.1.0b0`；不要直接把 `-beta` 写入 `__version__`，`tools/release.py` 会校验映射。
- **只更新一份日志**：中英两份 CHANGELOG 与发布说明必须同步；`verify` 与测试会校验标题/日期/分类/条目数量/占位标记。
- **脏树打 tag**：`tools/release.py tag` 与 `verify --tag` 要求工作树干净，避免把未提交改动遗漏在发布之外。
- **忘记推送 tag（未来远程）**：仅推送 `main` 不会带上 tag；发布后分别推送 `main` 与 tag。
- **GnuPG 偶发故障**：若出现 `keyboxd` `Input/output error` 或签名代理超时，先执行 `gpgconf --kill keyboxd gpg-agent` 再重试签名/打 tag；不得使用跳过签名的选项。
- **构建产物 `-dirty`**：构建或运行 `--version` 时若工作树有改动会显示 `-dirty`，属正常提示；发布构建应在干净工作树完成。
