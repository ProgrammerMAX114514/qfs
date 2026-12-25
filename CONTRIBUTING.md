# 贡献指南

本文件说明 qfs 的分支、提交、版本与发布约定。产品运行时依赖与工具保持解耦，代码与测试统一使用项目 `.venv`（Python 3.15）。

## 分支与提交

- 从 `main` 新建工作分支，不直接改 `main`；合并统一使用 `--no-ff` 并保留分支。
- 建议分支命名：`feat/...`、`fix/...`、`docs/...`、`test/...`、`tools/...`、`chore/...`；发布准备使用 `chore/release-<tag>`。
- 提交信息采用英文祈使句，常用前缀：`feat:`、`fix:`、`docs:`、`test:`、`tools:`、`chore:`、`merge:`。
- 所有提交与合并提交必须 GPG 签名。发布工具创建 annotated tag 时也必须使用签名（不提供跳过签名选项）。
- 修改行为或功能时在合并前补齐中英双语 `CHANGELOG.md` / `CHANGELOG.zh-CN.md` 的 `[Unreleased]` 对应分类条目，保持分类顺序与条目数量一致。

## 测试

自动测试必须显式指定测试目录（建议内存盘，避免 SSD 写入消耗），全部通过后自动清理：

```bat
cd /d E:\Programs\Python\qfs
.venv\Scripts\python.exe -m pytest --basetemp=R:\qfs-test-tmp -p no:cacheprovider
```

或使用环境变量 `QFS_TEST_DIR`（别名 `QFS_TEST_TMP`）。在 WorkBuddy 环境中由 AI 代跑时使用干净环境：

```bash
env -u PYTHONPATH "E:/Programs/Python/qfs/.venv/Scripts/python.exe" -m pytest --basetemp=R:\qfs-test-tmp -p no:cacheprovider
```

- 不把性能/磁盘压力基准、真实大文件同步或真实 TTY 交互作为自动测试默认项。
- 产品可见新文案必须补齐 `en_US`、`zh_CN`、`zh_TW`、`zh_HK` 并通过占位符一致性检查；开发工具/维护文档不纳入产品 i18n。

## 版本政策

- **唯一来源**：`src/qfs/__init__.py` 的 `__version__` 是产品版本的唯一事实源；`pyproject.toml` 通过 hatchling 动态读取（`[tool.hatch.version] path`），不再保留静态 `version`。
- **规范形式**：源码/包元数据/锁文件/`--version` 使用规范 PEP 440 形式，如 `0.1.0b0`、`0.1.0b1`、`0.2.0rc1`、`0.2.0`。
- **Tag 形式**：Git tag 不带 `v` 前缀，采用 `0.1.0-beta`（映射 `0.1.0b0`）、`0.1.0-beta.1`（映射 `0.1.0b1`）、`0.1.0-rc.1`（映射 `0.1.0rc1`）、`0.2.0`（稳定）。映射由 `src/qfs/versioning.py` 提供。
- **提升时机**：日常功能合并不改版本号；发布准备时在 `chore/release-<tag>` 分支统一修改 `__version__`、更新 `uv.lock` 并按发布清单更新文档。
- **展示**：`qfs --version` 在 Git 仓库内输出 `qfs 0.1.0b0 (git <短哈希>[-dirty])`；无 `.git` 或 git 不可用时只输出 `qfs 0.1.0b0`，且不受 `--lang` 影响。
- **Beta 期**：允许 `0.x.y-beta`，新功能/不兼容调整升 minor，纯修复升 patch；稳定时去掉后缀发布 `0.x.y` 或 `1.0.0`。自 `1.0.0` 起采用严格 SemVer 兼容承诺。
- **非产品版本**：SQLite `schema_version`、续传 `RESUME_VERSION`、网络协议/快照格式版本各自独立，不随产品版本变化。

## 日志与发布说明

- `CHANGELOG.md`（英文）与 `CHANGELOG.zh-CN.md`（中文）遵循 Keep a Changelog：保留 `[Unreleased]`，已发布版本按日期倒序；分类标题固定为 `### Added`、`### Changed`、`### Deprecated`、`### Removed`、`### Fixed`、`### Security`（实际使用到的分类保持一致）。
- 每个已发布版本在 `.github/release-notes/<tag>.md` 与 `<tag>.zh-CN.md` 各有一份手写发布说明，包含标题、`Release date:`、`Package:` 与要点/变更/验证/备注结构；不得残留 `TODO` 等占位标记。
- README 顶部“当前版本”行与 `SECURITY.md` 的受支持版本表随发布更新，与 `__version__` 和 tag 映射一致。

## 发布工具

`tools/release.py` 仅依赖标准库，复用 `qfs.versioning`：

```bat
python tools/release.py verify
python tools/release.py verify --tag 0.1.0-beta
python tools/release.py prepare 0.1.0-beta --date 2026-12-25
python tools/release.py tag 0.1.0-beta
```

- `verify`：校验版本源/动态元数据、双语日志、双语发布说明、README/SECURITY 一致性；带 `--tag` 时额外校验签名 annotated tag 与干净工作树。
- `prepare`：将 `[Unreleased]` 内容迁移为新版本节并生成双语发布说明骨架，不自动提交、不修改版本号。
- `tag`：验证前置条件后创建签名 annotated tag（消息 `qfs <tag>`），不自动 push。
- 完整发布步骤见 `docs/release-checklist.md`。

## 未来 GitHub Public 协作（预留）

当前无远程仓库，仅本地流程；未来公开到 GitHub 时再启用远程推送、Actions CI/release、PR 模板、CODEOWNERS、分支保护与英文文档。届时必须同时推送 `main` 与签名 tag，并确保发布说明中的安全报告渠道为真实可用渠道。
