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

from qfs import cli as cli_module
from qfs import i18n
from qfs.cli import _resolve_initial_language, build_parser
from qfs.i18n import (
    Language,
    current_language,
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
    assert normalize_language("ZH-tW") is Language.ZH_TW
    assert normalize_language("en-GB") is None
    assert normalize_language("en_Uf") is None
    assert normalize_language("zh_XX") is None
    assert normalize_language("Fr-FR") is None
    assert parse_language_option("AUTO") is None
    assert parse_language_option("auto") is None
    assert parse_language_option("zh_tw") is Language.ZH_TW
    assert parse_language_option("EN_us") is Language.EN_US
    assert parse_language_option("ZH-HK") is Language.ZH_HK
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
        detect_language(
            {"QFS_LANG": "xx_YY", "LANG": "zh_CN"},
            system_locale_provider=lambda: "en-US",
        )
        is Language.ZH_CN
    )
    assert (
        detect_language(
            {"QFS_LANG": "not_a_language"},
            system_locale_provider=lambda: "zh-HK",
        )
        is Language.ZH_HK
    )
    assert i18n.first_invalid_language_override({"QFS_LANG": "EN_us"}) is None
    assert i18n.first_invalid_language_override({"QFS_LANG": "AUTO"}) is None
    assert (
        i18n.first_invalid_language_override({"QFS_LANG": "Bad_Lang"})
        == "Bad_Lang"
    )
    assert (
        detect_language({"LANG": "fr_FR"}, system_locale_provider=lambda: None)
        is Language.EN_US
    )
    assert (
        detect_language(
            {"LANG": "en_GB.UTF-8"}, system_locale_provider=lambda: "zh-CN"
        )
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


def test_unsupported_language_falls_back_to_auto(monkeypatch) -> None:
    try:
        monkeypatch.delenv("QFS_LANG", raising=False)
        monkeypatch.setattr(
            cli_module, "detect_language", lambda: Language.ZH_TW
        )
        invalid = _resolve_initial_language("fr-FR")
        assert invalid == "fr-FR"
        assert current_language() is Language.ZH_TW

        invalid = _resolve_initial_language("en_Uf")
        assert invalid == "en_Uf"
        assert current_language() is Language.ZH_TW

        assert _resolve_initial_language("EN_us") is None
        assert current_language() is Language.EN_US

        assert _resolve_initial_language("AUTO") is None
        assert current_language() is Language.ZH_TW

        monkeypatch.setenv("QFS_LANG", "xx_YY")
        invalid = _resolve_initial_language(None)
        assert invalid == "xx_YY"
        assert current_language() is Language.ZH_TW

        set_language(Language.EN_US)
        warning = tr(
            "警告：不支持的语言“{value}”，已回退到自动模式。"
        ).format(value="xx_YY")
        assert warning == (
            'Warning: unsupported language "xx_YY"; falling back to auto mode.'
        )
        set_language(Language.ZH_TW)
        assert "已回退至自動模式" in tr(
            "警告：不支持的语言“{value}”，已回退到自动模式。"
        ).format(value="xx_YY")
    finally:
        set_language(Language.ZH_CN)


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
