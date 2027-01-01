# Copyright 2026 ProgrammerMAX
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from qfs import __version__
from qfs.versioning import tag_from_version

REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_URL = "https://github.com/ProgrammerMAX114514/qfs"


def _read(relative: str) -> str:
    return (REPO_ROOT / relative).read_text(encoding="utf-8")


def test_github_community_files_and_owners() -> None:
    originals = {
        "CODEOWNERS": ["* @BuddyPRReviewer"],
        "PULL_REQUEST_TEMPLATE.md": [
            "GPG",
            "CHANGELOG",
            "merge commit",
            "tools/devtool.py check-text",
        ],
        "ISSUE_TEMPLATE/config.yml": [
            "blank_issues_enabled: false",
            f"{REPO_URL}/security/advisories/new",
            f"{REPO_URL}/discussions",
        ],
        "ISSUE_TEMPLATE/bug_report.yml": [
            "name: Bug report",
            "labels: [\"bug\"]",
            "required: true",
        ],
        "ISSUE_TEMPLATE/feature_request.yml": [
            "name: Feature request",
            "labels: [\"enhancement\"]",
        ],
        "ISSUE_TEMPLATE/documentation.yml": [
            "name: Documentation issue",
            "labels: [\"documentation\"]",
        ],
    }
    for relative, needles in originals.items():
        text = _read(f".github/{relative}")
        for needle in needles:
            assert needle in text, (relative, needle)

    key = _read(".github/gpg-public-key.asc")
    assert key.startswith("-----BEGIN PGP PUBLIC KEY BLOCK-----")
    assert "END PGP PUBLIC KEY BLOCK" in key
    assert "PRIVATE KEY" not in key


def test_ci_workflow_contract() -> None:
    text = _read(".github/workflows/ci.yml")
    for needle in (
        "push:",
        "branches: [main]",
        "pull_request:",
        "workflow_dispatch:",
        "contents: read",
        "name: Verify and test",
        "runs-on: windows-latest",
        "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
        "fetch-depth: 0",
        "astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951",
        "version: '0.13.6'",
        "uv python install 3.15",
        "uv sync --frozen --all-groups --python 3.15",
        "QFS_TEST_DIR",
        "tools/release.py verify",
        "ruff.exe check src tests tools",
        "pytest -p no:cacheprovider",
        "tools/devtool.py check-text",
        "tools/devtool.py check-signatures",
        "pull_request.head.sha",
        ".github/gpg-allowed-signers",
        ".github/gpg-web-flow.asc",
        "MSYS2_ENV_CONV_EXCL",
        '--crypto --mode "$mode" --base "$base_sha" --allowed-signers-file "$allowed_file"',
    ):
        assert needle in text, needle
    assert "contents: write" not in text


def test_signature_policy_files_and_release_keyring_separation() -> None:
    allowed = _read(".github/gpg-allowed-signers")
    assert "D6FAD759051DA321E8E723DA21A0EACC0DBA059C" in allowed
    assert "PRIVATE KEY" not in allowed
    web_flow = _read(".github/gpg-web-flow.asc")
    assert web_flow.startswith("-----BEGIN PGP PUBLIC KEY BLOCK-----")
    assert "-----END PGP PUBLIC KEY BLOCK-----" in web_flow
    assert "PRIVATE KEY" not in web_flow
    release = _read(".github/workflows/release.yml")
    assert "gnupg-release" in release
    assert "gpg-allowed-signers" not in release
    assert "gpg-web-flow" not in release


def test_build_backend_and_build_group_are_pinned() -> None:
    pyproject = tomllib.loads(_read("pyproject.toml"))
    requires = pyproject["build-system"]["requires"]
    assert requires == ["hatchling==1.33.0"]
    build_group = pyproject["dependency-groups"]["build"]
    assert "hatchling==1.33.0" in build_group
    assert "pyinstaller==6.22.3" in build_group
    lock = tomllib.loads(_read("uv.lock"))
    versions = {package["name"]: package.get("version") for package in lock["package"]}
    assert versions["hatchling"] == "1.33.0"
    assert versions["pyinstaller"] == "6.22.3"


def test_release_workflow_contract() -> None:
    text = _read(".github/workflows/release.yml")
    for needle in (
        "tags:",
        "'[0-9]*'",
        "workflow_dispatch:",
        "inputs:",
        "permissions:",
        "name: Build release assets",
        "name: Publish GitHub Release",
        "needs: build",
        "runs-on: windows-latest",
        "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
        "ref: refs/tags/${{ steps.meta.outputs.tag }}",
        "fetch-tags: true",
        "astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951",
        "uv python install 3.15",
        "uv sync --frozen --all-groups --python 3.15",
        ".github/gpg-public-key.asc",
        "cygpath -u",
        "MSYS2_ENV_CONV_EXCL",
        "tools/release.py verify --tag",
        "pytest -p no:cacheprovider",
        "uv build --no-build-isolation --out-dir dist/python",
        "tools/release.py verify --dist dist/python",
        "tools/build.py --dist-dir dist/app",
        "dist/app/single/qfs.exe",
        "dist/app/normal/qfs/qfs.exe",
        'Copy-Item "dist/python/qfs-*.whl" $release -Force',
        'Copy-Item "dist/python/qfs-*.tar.gz" $release -Force',
        "tools/release.py checksums --dist dist/release --write",
        "tools/release.py checksums --dist dist/release --check",
        "actions/upload-artifact@b7c566a772e6b6bfb58ed0dc250532a479d7789f",
        "actions/download-artifact@018cc2cf5baa6db3ef3c5f8a56943fffe632ef53",
        "if-no-files-found: error",
        "sha256sum -c SHA256SUMS.txt",
        "gh release create",
        "--verify-tag",
        "--prerelease",
        ".github/release-notes",
        "**Full Changelog**",
        "https://github.com/${{ github.repository }}/compare/",
        "release-body/release-body.md",
    ):
        assert needle in text, needle
    assert text.startswith("name: Release\n")
    top_level = text.split("\njobs:", 1)[0]
    assert "permissions:\n  contents: read" in top_level
    assert "contents: write" not in top_level
    assert text.count("contents: write") == 1
    assert text.count("contents: read") >= 2
    assert "softprops/action-gh-release" not in text
    assert "cygpath -w" not in text
    assert 'Copy-Item "dist/python/*"' not in text
    assert "pypi" not in text.lower()
    assert "twine" not in text.lower()


def test_workflows_pin_full_action_shas_and_dependabot_configured() -> None:
    for workflow in ("ci.yml", "release.yml"):
        text = _read(f".github/workflows/{workflow}")
        refs = re.findall(r"uses:\s*([^\s#]+)", text)
        assert refs
        for ref in refs:
            assert re.fullmatch(
                r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}", ref
            ), (workflow, ref)
    dependabot = _read(".github/dependabot.yml")
    assert "version: 2" in dependabot
    assert 'package-ecosystem: "github-actions"' in dependabot
    assert 'package-ecosystem: "uv"' in dependabot
    assert dependabot.count('directory: "/"') == 2
    assert dependabot.count('interval: "weekly"') == 2
    assert dependabot.count("open-pull-requests-limit: 5") == 2
    assert dependabot.count("groups:") == 2


def test_public_documents_and_metadata() -> None:
    readme_en = _read("README.md")
    readme_zh = _read("README.zh-CN.md")
    for text in (readme_en, readme_zh):
        assert f"{REPO_URL}/actions/workflows/ci.yml/badge.svg" in text
        assert "img.shields.io/github/v/release/ProgrammerMAX114514/qfs" in text
        assert "Apache License 2.0" in text
    assert "(README.zh-CN.md)" in readme_en
    assert "(README.md)" in readme_zh
    assert "NOTICE" in readme_en and "NOTICE" in readme_zh
    assert "AGENTS.md" in readme_en

    agents = _read("AGENTS.md")
    for needle in (
        "--basetemp",
        "never squash or rebase",
        "BuddyPRReviewer",
        "GPG-signed",
        "check-text",
        "release.py",
    ):
        assert needle in agents, needle

    notice = _read("NOTICE")
    assert "Apache License, Version 2.0" in notice
    assert "AI-assisted" in notice
    assert "--no-quarantine" in notice

    review = _read("docs/review-workflow.md")
    for needle in (
        "BuddyPRReviewer",
        "require_code_owner_reviews",
        "dismiss_stale_reviews",
        "require_last_push_approval",
        "enforce_admins",
        "GH_TOKEN",
        "Merge commits are allowed and required",
        "## AI reviewer discipline",
        "CHANGES_REQUESTED",
        "blocking",
        "non-blocking",
        "nit",
        "## Review comment template",
        "This review was generated by an AI assistant.",
        "Verify and test",
    ):
        assert needle in review, needle

    contributing = _read("CONTRIBUTING.md")
    assert "## Pull requests and review" in contributing
    assert "# 贡献指南" in contributing
    security = _read("SECURITY.md")
    assert f"{REPO_URL}/security/advisories/new" in security
    assert "# 安全策略" in security
    current_tag = tag_from_version(__version__)
    assert f"`{current_tag}`" in security and f"`{__version__}`" in security

    for tag in (current_tag, "0.1.0-beta.1", "0.1.0-beta"):
        for suffix in (".md", ".zh-CN.md"):
            notes = _read(f".github/release-notes/{tag}{suffix}")
            assert "TODO" not in notes
            assert tag in notes

    attrs = _read(".gitattributes")
    assert "* text=auto eol=lf" in attrs
    assert "*.md text eol=lf" in attrs

    project = tomllib.loads(_read("pyproject.toml"))["project"]
    assert project["authors"] == [{"name": "ProgrammerMAX"}]
    assert project["license-files"] == ["LICENSE", "NOTICE"]
    assert project["requires-python"] == ">=3.15"
    urls = project["urls"]
    assert urls["Homepage"] == REPO_URL
    assert urls["Repository"] == REPO_URL
    assert urls["Issues"] == f"{REPO_URL}/issues"
    assert urls["Changelog"].startswith(f"{REPO_URL}/blob/main/")
    assert project["keywords"]
    assert "Development Status :: 4 - Beta" in project["classifiers"]
    assert not any("3.15" in item for item in project["classifiers"])
