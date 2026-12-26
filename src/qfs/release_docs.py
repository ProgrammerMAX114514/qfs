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

"""Consistency checks for bilingual release documentation."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date as _date
from pathlib import Path

CATEGORIES = (
    "Added",
    "Changed",
    "Deprecated",
    "Removed",
    "Fixed",
    "Security",
)
_HEADING_RE = re.compile(
    r"^## \[(?P<tag>[^\]]+)\](?: - (?P<date>\d{4}-\d{2}-\d{2}))?\s*$"
)
_CATEGORY_RE = re.compile(r"^### ([A-Za-z]+)\s*$")
_README_EN_RE = re.compile(
    r"Current version:\s*\*\*([^*\n]+)\*\*\s*\(canonical version\s+`([^`\n]+)`"
)
_README_ZH_RE = re.compile(
    r"当前版本：\*\*([^*\n]+)\*\*（标准版本号 `([^`\n]+)`"
)
_LINK_DEF_RE = re.compile(r"^\[[^\]]+\]:\s+\S+")
_SECURITY_ROW_RE = re.compile(
    r"^\|\s*`([^`]+)`\s*\|\s*`([^`]+)`\s*\|"
)
_PLACEHOLDER_RE = re.compile(r"\bTODO\b|\bTBD\b|待填|占位")

EMPTY_MARKERS = {"en": "Nothing yet.", "zh-CN": "暂无。"}
RELEASE_NOTES_HEADINGS = {
    "en": ("Highlights", "Changes", "Verification", "Notes"),
    "zh-CN": ("要点", "变更", "验证", "备注"),
}
RELEASE_NOTES_TITLES = {
    "en": "# Release Notes - qfs ",
    "zh-CN": "# 发布说明 - qfs ",
}


@dataclass(frozen=True, slots=True)
class ChangelogSection:
    tag: str
    date: str | None
    categories: tuple[str, ...]
    bullet_counts: tuple[tuple[str, int], ...]
    empty: bool

    def category_counts(self) -> dict[str, int]:
        return dict(self.bullet_counts)


@dataclass(frozen=True, slots=True)
class ChangelogDocument:
    unreleased: ChangelogSection
    releases: tuple[ChangelogSection, ...]


@dataclass(frozen=True, slots=True)
class ReleaseNotesDocument:
    tag: str
    release_date: str
    canonical_version: str
    sections: tuple[tuple[str, int], ...]


def _split_footer_links(lines: list[str]) -> list[str]:
    """Drop trailing Markdown reference definitions after all sections."""
    index = len(lines) - 1
    while index >= 0 and not lines[index].strip():
        index -= 1
    footer_start = len(lines)
    while index >= 0 and _LINK_DEF_RE.match(lines[index].strip()):
        footer_start = index
        index -= 1
        while index >= 0 and not lines[index].strip():
            index -= 1
    if footer_start == len(lines):
        return lines
    return lines[:footer_start]


def parse_changelog(text: str, *, language: str) -> ChangelogDocument:
    if language not in EMPTY_MARKERS:
        raise ValueError(f"不支持的更新日志语言：{language}")
    marker = EMPTY_MARKERS[language]
    lines = _split_footer_links(text.splitlines())
    sections: list[tuple[str, str | None, list[str]]] = []
    current_tag: str | None = None
    current_date: str | None = None
    current_lines: list[str] = []
    for line in lines:
        heading = _HEADING_RE.match(line)
        if heading:
            if current_tag is not None:
                sections.append((current_tag, current_date, current_lines))
            current_tag = heading.group("tag")
            current_date = heading.group("date")
            current_lines = []
            continue
        if current_tag is None:
            if line.strip() and not line.lstrip().startswith(
                ("# ", "```", "-", "[", "    ")
            ):
                # Preamble prose is allowed before the first section.
                continue
            continue
        if line.startswith("### "):
            current_lines.append(line)
        elif line.startswith("## "):
            raise ValueError(f"无效的更新日志标题：{line!r}")
        else:
            current_lines.append(line)
    if current_tag is not None:
        sections.append((current_tag, current_date, current_lines))
    if not sections:
        raise ValueError("更新日志缺少 [Unreleased] 或版本节")
    if sections[0][0] != "Unreleased":
        raise ValueError("更新日志必须以 [Unreleased] 开头")
    if any(tag == "Unreleased" for tag, _date_value, _lines in sections[1:]):
        raise ValueError("存在重复的 [Unreleased] 节")

    parsed: list[ChangelogSection] = []
    seen_tags: set[str] = set()
    for tag, date_text, body_lines in sections:
        if tag in seen_tags:
            raise ValueError(f"重复的更新日志版本节：{tag}")
        seen_tags.add(tag)
        if tag != "Unreleased":
            if date_text is None:
                raise ValueError(f"版本节缺少日期：{tag}")
            try:
                _date.fromisoformat(date_text)
            except ValueError as exc:
                raise ValueError(
                    f"版本节日期无效：{tag}：{date_text}"
                ) from exc
        elif date_text is not None:
            raise ValueError(" [Unreleased] 不应带日期")
        categories: list[str] = []
        counts: list[tuple[str, int]] = []
        nonempty_lines = [
            line.strip() for line in body_lines if line.strip()
        ]
        if not nonempty_lines:
            raise ValueError(f"更新日志节为空：{tag}")
        if nonempty_lines == [marker]:
            parsed.append(
                ChangelogSection(
                    tag=tag,
                    date=date_text,
                    categories=(),
                    bullet_counts=(),
                    empty=True,
                )
            )
            continue
        if marker in nonempty_lines:
            raise ValueError(
                f"空占位标记与内容混用：{tag}"
            )
        current_category: str | None = None
        current_count = 0
        for raw in body_lines:
            if not raw.strip():
                continue
            if raw.startswith("### "):
                cat_match = _CATEGORY_RE.match(raw)
                if cat_match is None:
                    raise ValueError(
                        f"分类标题无效：{tag}：{raw!r}"
                    )
                category = cat_match.group(1)
                if category not in CATEGORIES:
                    raise ValueError(
                        f"未知更新日志分类：{category!r}（{tag}）"
                    )
                if category in categories:
                    raise ValueError(
                        f"分类重复：{category!r}（{tag}）"
                    )
                if current_category is not None:
                    counts.append((current_category, current_count))
                categories.append(category)
                current_category = category
                current_count = 0
                continue
            if raw.startswith("## "):
                raise ValueError(f"意外标题：{tag}：{raw!r}")
            if current_category is None:
                raise ValueError(
                    f"分类外存在内容：{tag}：{raw!r}"
                )
            if not raw.startswith("- "):
                raise ValueError(
                    f"分类条目必须以 '- ' 开头：{tag}：{raw!r}"
                )
            current_count += 1
        if current_category is not None:
            counts.append((current_category, current_count))
        if not categories:
            raise ValueError(f"已发布版本节没有分类：{tag}")
        order = [CATEGORIES.index(item) for item in categories]
        if order != sorted(order):
            raise ValueError(
                f"分类顺序不符合规范：{tag}：{categories}"
            )
        if any(count <= 0 for _, count in counts):
            raise ValueError(f"更新日志分类为空：{tag}")
        parsed.append(
            ChangelogSection(
                tag=tag,
                date=date_text,
                categories=tuple(categories),
                bullet_counts=tuple(counts),
                empty=False,
            )
        )
    unreleased = parsed[0]
    releases = tuple(parsed[1:])
    if not releases:
        raise ValueError("更新日志没有已发布版本节")
    previous_date: _date | None = None
    for section in releases:
        if section.date is None:
            raise ValueError("已发布版本节缺少日期")
        parsed_date = _date.fromisoformat(section.date)
        if previous_date is not None and parsed_date > previous_date:
            raise ValueError(
                "已发布版本节应按日期倒序排列"
            )
        previous_date = parsed_date
    return ChangelogDocument(unreleased=unreleased, releases=releases)


def parse_readme_version(
    text: str, *, language: str = "en"
) -> tuple[str, str]:
    if language == "en":
        pattern = _README_EN_RE
        filename = "README.md"
        label = "Current version"
    elif language == "zh-CN":
        pattern = _README_ZH_RE
        filename = "README.zh-CN.md"
        label = "当前版本"
    else:
        raise ValueError(f"不支持的 README 语言：{language}")
    matches = pattern.findall(text)
    if len(matches) != 1:
        raise ValueError(
            f"{filename} 必须包含且仅包含一条“{label}”行"
        )
    return matches[0][0].strip(), matches[0][1].strip()


def parse_security_versions(text: str) -> set[tuple[str, str]]:
    versions: set[tuple[str, str]] = set()
    for line in text.splitlines():
        match = _SECURITY_ROW_RE.match(line.strip())
        if match:
            versions.add((match.group(1).strip(), match.group(2).strip()))
    return versions


def parse_release_notes(text: str, *, language: str) -> ReleaseNotesDocument:
    if language not in RELEASE_NOTES_HEADINGS:
        raise ValueError(f"不支持的发布说明语言：{language}")
    lines = text.splitlines()
    title_prefix = RELEASE_NOTES_TITLES[language]
    title_line = next((line for line in lines if line.strip()), "")
    if not title_line.startswith(title_prefix):
        raise ValueError(
            f"发布说明标题无效（{language}）：{title_line!r}"
        )
    tag = title_line[len(title_prefix) :].strip()
    if not tag:
        raise ValueError("发布说明标题缺少标签")
    date_match = re.search(r"^Release date: (\d{4}-\d{2}-\d{2})\s*$", text, re.M)
    if date_match is None:
        raise ValueError("发布说明缺少 Release date 行")
    package_match = re.search(
        r"^Package: qfs (\S+) \(sdist / wheel\)\s*$", text, re.M
    )
    if package_match is None:
        raise ValueError(
            "发布说明缺少 Package 行"
        )
    _date.fromisoformat(date_match.group(1))
    canonical = package_match.group(1)
    expected_headings = RELEASE_NOTES_HEADINGS[language]
    seen: list[str] = []
    counts: list[tuple[str, int]] = []
    current: str | None = None
    current_count = 0
    current_has_text = False
    for raw in lines:
        if raw.startswith("## "):
            heading = raw[3:].strip()
            if heading not in expected_headings:
                raise ValueError(
                    f"发布说明小节标题无效：{heading!r}"
                )
            if current is not None:
                if not current_has_text:
                    raise ValueError(
                        f"发布说明小节为空：{current}"
                    )
                counts.append((current, current_count))
            current = heading
            current_count = 0
            current_has_text = False
            seen.append(heading)
            continue
        if current is None:
            continue
        if not raw.strip():
            continue
        current_has_text = True
        if raw.startswith("- "):
            current_count += 1
    if current is not None:
        if not current_has_text:
            raise ValueError(
                f"发布说明小节为空：{current}"
            )
        counts.append((current, current_count))
    if tuple(seen) != expected_headings:
        raise ValueError(
            f"发布说明小节结构不符合要求：期望 {expected_headings}，实际 {tuple(seen)}"
        )
    if _PLACEHOLDER_RE.search(text):
        raise ValueError("发布说明含未填占位标记")
    return ReleaseNotesDocument(
        tag=tag,
        release_date=date_match.group(1),
        canonical_version=canonical,
        sections=tuple(counts),
    )


def _read(path: Path, errors: list[str], label: str) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        errors.append(f"无法读取 {label}：{path}：{exc}")
        return None


def collect_docs_errors(repo_root: Path, version: str) -> list[str]:
    """Return all bilingual documentation consistency errors for version."""
    from qfs.versioning import (
        canonical_from_tag,
        parse_version,
        tag_from_version,
    )

    root = Path(repo_root)
    errors: list[str] = []
    try:
        parse_version(version)
        expected_tag = tag_from_version(version)
    except ValueError as exc:
        return [f"版本号无效：{version!r}：{exc}"]

    changelogs: dict[str, ChangelogDocument] = {}
    for language, filename in (
        ("en", "CHANGELOG.md"),
        ("zh-CN", "CHANGELOG.zh-CN.md"),
    ):
        text = _read(root / filename, errors, filename)
        if text is None:
            continue
        if _PLACEHOLDER_RE.search(text):
            errors.append(f"{filename} 含未填占位标记")
        try:
            doc = parse_changelog(text, language=language)
        except ValueError as exc:
            errors.append(f"{filename} 结构错误：{exc}")
            continue
        for section in (doc.unreleased, *doc.releases):
            if section.tag == "Unreleased":
                continue
            try:
                canonical_from_tag(section.tag)
            except ValueError as exc:
                errors.append(
                    f"{filename} 版本标签无效（{section.tag}）：{exc}"
                )
        changelogs[language] = doc

    if "en" in changelogs and "zh-CN" in changelogs:
        en_doc = changelogs["en"]
        zh_doc = changelogs["zh-CN"]
        if en_doc.unreleased.empty != zh_doc.unreleased.empty:
            errors.append(
                "[Unreleased] 状态不一致：中英文一份为空占位，另一份有内容"
            )
        elif not en_doc.unreleased.empty and (
            en_doc.unreleased.categories != zh_doc.unreleased.categories
            or en_doc.unreleased.bullet_counts
            != zh_doc.unreleased.bullet_counts
        ):
            errors.append(
                "[Unreleased] 分类或条目数量不一致：CHANGELOG.md 与 CHANGELOG.zh-CN.md"
            )
        en_releases = en_doc.releases
        zh_releases = zh_doc.releases
        if len(en_releases) != len(zh_releases):
            errors.append(
                "双语 CHANGELOG 版本节数量不一致："
                f"英文 {len(en_releases)}，中文 {len(zh_releases)}"
            )
        else:
            for en_sec, zh_sec in zip(en_releases, zh_releases):
                if en_sec.tag != zh_sec.tag:
                    errors.append(
                        "双语 CHANGELOG 版本标题不一致："
                        f"{en_sec.tag} 与 {zh_sec.tag}"
                    )
                    continue
                if en_sec.date != zh_sec.date:
                    errors.append(
                        f"双语 CHANGELOG 日期不一致：{en_sec.tag}"
                    )
                if en_sec.categories != zh_sec.categories:
                    errors.append(
                        f"双语 CHANGELOG 分类结构不一致：{en_sec.tag}"
                    )
                if en_sec.bullet_counts != zh_sec.bullet_counts:
                    errors.append(
                        f"双语 CHANGELOG 分类条目数量不一致：{en_sec.tag}"
                    )
        if en_releases:
            latest = en_releases[0].tag
            if latest != expected_tag:
                errors.append(
                    "CHANGELOG 最新已发布版本与当前版本不一致："
                    f"最新 {latest}，期望 {expected_tag}"
                )
            released_tags = [section.tag for section in en_releases]
            for tag in released_tags:
                try:
                    canonical_from_tag(tag)
                except ValueError:
                    continue
                notes: dict[str, ReleaseNotesDocument] = {}
                for language, suffix in (("en", ".md"), ("zh-CN", ".zh-CN.md")):
                    name = f".github/release-notes/{tag}{suffix}"
                    text = _read(root / name, errors, name)
                    if text is None:
                        continue
                    try:
                        notes[language] = parse_release_notes(
                            text, language=language
                        )
                    except ValueError as exc:
                        errors.append(f"{name} 结构错误：{exc}")
                        continue
                    note = notes[language]
                    if note.tag != tag:
                        errors.append(
                            f"{name} 标题标签不一致：{note.tag}，期望 {tag}"
                        )
                    expected_canonical = canonical_from_tag(tag)
                    if note.canonical_version != expected_canonical:
                        errors.append(
                            f"{name} Package 版本不一致："
                            f"{note.canonical_version}，期望 {expected_canonical}"
                        )
                    section = next(
                        (item for item in en_releases if item.tag == tag),
                        None,
                    )
                    if section is not None and note.release_date != section.date:
                        errors.append(
                            f"{name} Release date 与 CHANGELOG 日期不一致：{tag}"
                        )
                if "en" in notes and "zh-CN" in notes:
                    en_note = notes["en"]
                    zh_note = notes["zh-CN"]
                    if en_note.tag != zh_note.tag:
                        errors.append(f"双语发布说明标题不一致：{tag}")
                    if en_note.release_date != zh_note.release_date:
                        errors.append(f"双语发布说明日期不一致：{tag}")
                    if (
                        len(en_note.sections) != len(zh_note.sections)
                        or [count for _, count in en_note.sections]
                        != [count for _, count in zh_note.sections]
                    ):
                        errors.append(
                            f"双语发布说明小节要点数量不一致：{tag}"
                        )

    for readme_name, language in (
        ("README.md", "en"),
        ("README.zh-CN.md", "zh-CN"),
    ):
        readme_text = _read(root / readme_name, errors, readme_name)
        if readme_text is None:
            continue
        try:
            readme_tag, readme_version = parse_readme_version(
                readme_text, language=language
            )
        except ValueError as exc:
            errors.append(f"{readme_name} 当前版本行错误：{exc}")
        else:
            if readme_tag != expected_tag:
                errors.append(
                    f"{readme_name} 当前版本标签不一致：{readme_tag}，"
                    f"期望 {expected_tag}"
                )
            if readme_version != version:
                errors.append(
                    f"{readme_name} 当前标准版本不一致：{readme_version}，"
                    f"期望 {version}"
                )

    security_text = _read(root / "SECURITY.md", errors, "SECURITY.md")
    if security_text is not None:
        supported = parse_security_versions(security_text)
        if (expected_tag, version) not in supported:
            errors.append(
                "SECURITY.md 受支持版本表缺少当前版本："
                f"{expected_tag} / {version}"
            )
    return errors
