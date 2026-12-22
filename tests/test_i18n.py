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

import ast
import string
from pathlib import Path

import pytest

from qfs import i18n
from qfs.cli import build_parser
from qfs.i18n import (
    Language,
    detect_language,
    has_translation,
    normalize_language,
    parse_language_option,
    set_language,
    tr,
)
from qfs.output import Palette, colorize_message

_SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "qfs"
_TRANSLATED = (Language.EN_US, Language.ZH_TW, Language.ZH_HK)


def _literal_tr_keys() -> set[str]:
    keys: set[str] = set()
    for path in sorted(_SRC_ROOT.glob("*.py")):
        if path.name == "i18n.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "tr"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                keys.add(node.args[0].value)
    return keys


def _fields(template: str) -> set[str]:
    return {
        field
        for _text, field, _spec, _conv in string.Formatter().parse(template)
        if field is not None
    }


def test_normalize_and_detect_language() -> None:
    assert normalize_language("zh-CN.UTF-8") is Language.ZH_CN
    assert normalize_language("zh-Hans") is Language.ZH_CN
    assert normalize_language("zh_TW.UTF-8") is Language.ZH_TW
    assert normalize_language("zh-Hant") is Language.ZH_TW
    assert normalize_language("zh-HK") is Language.ZH_HK
    assert normalize_language("zh-MO") is Language.ZH_HK
    assert normalize_language("en-GB") is Language.EN_US
    assert normalize_language("fr-FR") is None
    assert parse_language_option("auto") is None
    assert parse_language_option("zh_tw") is Language.ZH_TW
    with pytest.raises(ValueError):
        parse_language_option("fr_FR")

    assert (
        detect_language({}, system_locale_provider=lambda: "zh-CN")
        is Language.ZH_CN
    )
    assert (
        detect_language(
            {"LANG": "zh_TW.UTF-8"}, system_locale_provider=lambda: "en-US"
        )
        is Language.ZH_TW
    )
    assert (
        detect_language(
            {"LC_ALL": "C.UTF-8", "LANG": "zh_TW.UTF-8"},
            system_locale_provider=lambda: "zh-CN",
        )
        is Language.EN_US
    )
    assert (
        detect_language(
            {"QFS_LANG": "zh_HK", "LC_ALL": "zh_CN"},
            system_locale_provider=lambda: "zh-CN",
        )
        is Language.ZH_HK
    )
    assert (
        detect_language(
            {"QFS_LANG": "auto", "LANG": "zh_CN"},
            system_locale_provider=lambda: "en-US",
        )
        is Language.ZH_CN
    )
    assert (
        detect_language({"LANG": "fr_FR"}, system_locale_provider=lambda: None)
        is Language.EN_US
    )
    assert (
        detect_language({}, system_locale_provider=lambda: None)
        is Language.EN_US
    )


def test_catalog_covers_literal_keys_and_placeholders() -> None:
    keys = _literal_tr_keys()
    assert keys
    for language in _TRANSLATED:
        set_language(language)
        for key in keys:
            assert has_translation(key, language), (language, key)

    for key in i18n.translated_keys():
        expected = _fields(key)
        for language in _TRANSLATED:
            set_language(language)
            rendered = tr(key)
            assert rendered
            assert _fields(rendered) == expected, (language, key)


def test_language_switch_and_color_prefixes() -> None:
    try:
        set_language(Language.EN_US)
        assert tr("错误：") == "Error: "
        assert tr("模式：") == "Mode: "
        colored = colorize_message(
            Palette(24), "Warning: disk busy\nError: failed"
        )
        assert colored.count("\x1b[") >= 4

        set_language(Language.ZH_TW)
        assert tr("同步计划：") == "同步計畫："
        assert tr("模式：") == "模式："

        set_language(Language.ZH_HK)
        assert tr("同步计划：") == "同步計劃："
        assert tr("帮助") == "說明"
    finally:
        set_language(Language.ZH_CN)


def test_parser_help_is_localized() -> None:
    try:
        set_language(Language.EN_US)
        english = build_parser(color=False).format_help()
        assert "Usage:" in english
        assert "Update both hash tables, compare, and sync" in english
        assert "--lang {auto,en_US,zh_CN,zh_TW,zh_HK}" in english
        assert "Commands:" in english

        set_language(Language.ZH_CN)
        chinese = build_parser(color=False).format_help()
        assert "用法：" in chinese
        assert "更新两端哈希表、对比并同步" in chinese
        assert "选项:" in chinese

        set_language(Language.ZH_TW)
        traditional = build_parser(color=False).format_help()
        assert "更新兩端雜湊表、比對並同步" in traditional
    finally:
        set_language(Language.ZH_CN)
