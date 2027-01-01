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

"""Interface language detection and message catalog."""

from __future__ import annotations

import ctypes
import locale
import os
import threading
from collections.abc import Callable, Mapping
from enum import StrEnum


class Language(StrEnum):
    EN_US = "en_US"
    ZH_CN = "zh_CN"
    ZH_TW = "zh_TW"
    ZH_HK = "zh_HK"


SUPPORTED_LANGUAGES = (
    Language.EN_US,
    Language.ZH_CN,
    Language.ZH_TW,
    Language.ZH_HK,
)

_LOCK = threading.Lock()
_current = Language.EN_US


def _split_locale(raw: str) -> tuple[str, str]:
    text = raw.strip()
    if not text:
        return "", ""
    text = text.split(":", 1)[0]
    for separator in (".", "@"):
        if separator in text:
            text = text.split(separator, 1)[0]
    text = text.replace("-", "_").strip("_")
    parts = [part for part in text.split("_") if part]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0].lower(), ""
    return parts[0].lower(), parts[1].lower()


def normalize_language(tag: str | None) -> Language | None:
    """Map a supported locale tag or alias to a language, else None."""
    if tag is None:
        return None
    language, region = _split_locale(tag)
    if language == "zh":
        if region in ("tw", "hant"):
            return Language.ZH_TW
        if region in ("hk", "mo"):
            return Language.ZH_HK
        if region in ("", "cn", "sg", "hans"):
            return Language.ZH_CN
        return None
    if language == "en":
        if region in ("", "us"):
            return Language.EN_US
        return None
    return None


def parse_language_option(value: str) -> Language | None:
    """Strict parser for --lang; returns None for auto."""
    text = value.strip()
    if text.lower() == "auto":
        return None
    language = normalize_language(text)
    if language is None:
        raise ValueError(value)
    return language


def set_language(language: Language | str) -> Language:
    global _current
    resolved = (
        language
        if isinstance(language, Language)
        else normalize_language(str(language))
    )
    if resolved is None:
        raise ValueError(f"unsupported language: {language!r}")
    with _LOCK:
        _current = resolved
    return resolved


def current_language() -> Language:
    with _LOCK:
        return _current


def _windows_system_locale() -> str | None:
    try:
        kernel32 = ctypes.windll.kernel32
        buffer = ctypes.create_unicode_buffer(85)
        if kernel32.GetUserDefaultLocaleName(buffer, len(buffer)):
            return buffer.value
    except Exception:
        pass
    try:
        lcid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
        if lcid:
            name = locale.windows_locale.get(int(lcid))
            if name:
                return name
    except Exception:
        pass
    return None


def _posix_system_locale() -> str | None:
    try:
        primary, _encoding = locale.getlocale(locale.LC_CTYPE)
    except (ValueError, locale.Error):
        primary = None
    if primary:
        return primary
    try:
        code = locale.getlocale()[0]
    except (ValueError, locale.Error):
        code = None
    return code


def system_locale() -> str | None:
    """Return the operating system user-interface locale when available."""
    if os.name == "nt":
        value = _windows_system_locale()
        if value:
            return value
    return _posix_system_locale()


def _language_from_env_value(value: str) -> Language | None:
    stripped = value.strip()
    if not stripped or stripped.lower() == "auto":
        return None
    language = normalize_language(stripped)
    if language is not None:
        return language
    # The interface has no translation for other languages; use English.
    return Language.EN_US


def first_invalid_language_override(
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Return an invalid explicit QFS_LANG value, if one is configured."""
    values = os.environ if env is None else env
    raw = values.get("QFS_LANG")
    if not raw or not raw.strip() or raw.strip().lower() == "auto":
        return None
    try:
        parse_language_option(raw)
    except ValueError:
        return raw.strip()
    return None


def detect_language(
    env: Mapping[str, str] | None = None,
    *,
    system_locale_provider: Callable[[], str | None] | None = None,
) -> Language:
    """Detect the interface language from environment and OS locale."""
    values = os.environ if env is None else env
    qfs_raw = values.get("QFS_LANG")
    if qfs_raw and qfs_raw.strip() and qfs_raw.strip().lower() != "auto":
        explicit = normalize_language(qfs_raw)
        if explicit is not None:
            return explicit
        # Unsupported QFS_LANG is skipped; auto detection continues below.
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        raw = values.get(name)
        if raw:
            language = _language_from_env_value(raw)
            if language is not None:
                return language
    language_list = values.get("LANGUAGE")
    if language_list:
        for item in language_list.split(":"):
            language = _language_from_env_value(item)
            if language is not None:
                return language
    provider = system_locale_provider or system_locale
    try:
        detected = provider()
    except Exception:
        detected = None
    if detected:
        language = normalize_language(detected)
        if language is not None:
            return language
    return Language.EN_US


_CATALOG: dict[Language, dict[str, str]] = {
    Language.EN_US: {},
    Language.ZH_TW: {},
    Language.ZH_HK: {},
}

_EN = _CATALOG[Language.EN_US]
_ZH_TW = _CATALOG[Language.ZH_TW]
_ZH_HK = _CATALOG[Language.ZH_HK]

# Each entry is keyed by the zh_CN source text. The zh_CN output is the key
# itself, so every Chinese message stays byte-for-byte identical to the
# original dictionary/format pairs.
_TRANSLATIONS: dict[str, dict[str, str]] = {}


def _register(
    key: str,
    *,
    en: str,
    tw: str | None = None,
    hk: str | None = None,
) -> None:
    _TRANSLATIONS[key] = {
        "en_US": en,
        "zh_TW": tw if tw is not None else en,
        "zh_HK": hk if hk is not None else (tw if tw is not None else en),
    }


def _load_catalog() -> None:
    # ---- prefixes used by the colorizer --------------------------------
    _register("错误：", en="Error: ", tw="錯誤：", hk="錯誤：")
    _register("警告：", en="Warning: ", tw="警告：", hk="警告：")
    _register("同步完成：", en="Sync complete: ", tw="同步完成：", hk="同步完成：")
    _register("完成：", en="Done: ", tw="完成：", hk="完成：")
    _register("同步计划：", en="Sync plan:", tw="同步計畫：", hk="同步計劃：")
    _register("同步结束：", en="Sync finished: ", tw="同步結束：", hk="同步結束：")
    _register(
        "同步未完全成功",
        en="Sync did not complete successfully",
        tw="同步未完全成功",
        hk="同步未完全成功",
    )
    _register("干跑结束", en="Dry run complete", tw="預演結束", hk="預演結束")
    _register("输入 y 确认", en="Type y to confirm", tw="輸入 y 確認", hk="輸入 y 確認")
    _register("提示：", en="Hint: ", tw="提示：", hk="提示：")
    _register("隔离区保留在", en="Quarantine area kept at", tw="隔離區保留在", hk="隔離區保留在")
    _register(
        "因存在失败",
        en="Because of failures",
        tw="因有失敗",
        hk="因有失敗",
    )
    _register("说明：", en="Note: ", tw="說明：", hk="說明：")
    _register("- 删除", en="- Delete", tw="- 刪除", hk="- 刪除")
    _register("- 隔离", en="- Quarantine", tw="- 隔離", hk="- 隔離")
    _register("正在建立", en="Building ", tw="正在建立", hk="正在建立")
    _register("正在", en="Building ", tw="正在", hk="正在")
    _register("问题", en="problem", tw="問題", hk="問題")

    # ---- planner ------------------------------------------------------
    _register(
        "规划时第一张表必须是 src 角色。",
        en="When planning, the first table must have the src role.",
        tw="規劃時第一張表必須是 src 角色。",
        hk="規劃時第一張表必須是 src 角色。",
    )
    _register(
        "规划时第二张表必须是 dst 角色。",
        en="When planning, the second table must have the dst role.",
        tw="規劃時第二張表必須是 dst 角色。",
        hk="規劃時第二張表必須是 dst 角色。",
    )
    _register(
        "两端哈希表的排除规则不一致；请用相同的 --exclude 参数重新执行 qfs hash。",
        en="The exclusion rules differ between the two hash tables; rerun qfs hash with the same --exclude options.",
        tw="兩端雜湊表的排除規則不一致；請使用相同的 --exclude 參數重新執行 qfs hash。",
        hk="兩端雜湊表的排除規則不一致；請以相同的 --exclude 參數重新執行 qfs hash。",
    )
    _register(
        "{path}（src={src}，dst={dst}）",
        en="{path} (src={src}, dst={dst})",
        tw="{path}（src={src}，dst={dst}）",
        hk="{path}（src={src}，dst={dst}）",
    )

    # ---- filesystem safety --------------------------------------------
    _register(
        "无效的相对路径：路径为空。",
        en="Invalid relative path: the path is empty.",
        tw="無效的相對路徑：路徑為空。",
        hk="無效的相對路徑：路徑為空。",
    )
    _register(
        "无效的相对路径：{path}",
        en="Invalid relative path: {path}",
        tw="無效的相對路徑：{path}",
        hk="無效的相對路徑：{path}",
    )
    _register(
        "Windows 不支持的相对路径：{path}",
        en="Relative path not supported on Windows: {path}",
        tw="Windows 不支援的相對路徑：{path}",
        hk="Windows 不支援的相對路徑：{path}",
    )
    _register(
        "根目录不存在：{path}",
        en="Root directory does not exist: {path}",
        tw="根目錄不存在：{path}",
        hk="根目錄不存在：{path}",
    )
    _register(
        "根目录不能是符号链接、联接或重解析点：{path}",
        en="Root directory cannot be a symbolic link, junction, or reparse point: {path}",
        tw="根目錄不能是符號連結、目錄聯結或重新解析點：{path}",
        hk="根目錄不能是符號連結、目錄聯結或重新解析點：{path}",
    )
    _register(
        "根目录不是目录：{path}",
        en="Root path is not a directory: {path}",
        tw="根目錄不是目錄：{path}",
        hk="根目錄不是目錄：{path}",
    )
    _register(
        "源目录和目标目录不能相同、互为父子目录或重叠挂载。",
        en="Source and destination must not be the same directory, nested inside each other, or overlapping mounts.",
        tw="來源目錄和目標目錄不能相同、互為父子目錄或重疊掛載。",
        hk="來源目錄和目標目錄不能相同、互為父子目錄或重疊掛載。",
    )
    _register(
        "保留路径不是真实目录：{path}",
        en="Reserved path is not a real directory: {path}",
        tw="保留路徑不是真實目錄：{path}",
        hk="保留路徑不是真實目錄：{path}",
    )
    _register(
        "缺少状态目录：{path}",
        en="Missing state directory: {path}",
        tw="缺少狀態目錄：{path}",
        hk="缺少狀態目錄：{path}",
    )
    _register(
        "状态子路径不是真实目录：{path}",
        en="State subpath is not a real directory: {path}",
        tw="狀態子路徑不是真實目錄：{path}",
        hk="狀態子路徑不是真實目錄：{path}",
    )
    _register(
        "目录正被其他 qfs 进程使用：{root}",
        en="Directory is in use by another qfs process: {root}",
        tw="目錄正被其他 qfs 處理程序使用：{root}",
        hk="目錄正被其他 qfs 處理程序使用：{root}",
    )
    _register(
        "路径键冲突：{first} 与 {second} 在当前文件系统上指向同一路径。",
        en="Path key collision: {first} and {second} refer to the same path on this filesystem.",
        tw="路徑鍵衝突：{first} 與 {second} 在目前檔案系統上指向同一路徑。",
        hk="路徑鍵衝突：{first} 與 {second} 在目前檔案系統上指向同一路徑。",
    )
    _register(
        "包含项需要目录但已记录为非目录：{path}",
        en="A contained item requires a directory, but the path is recorded as non-directory: {path}",
        tw="包含項目需要目錄但已記錄為非目錄：{path}",
        hk="包含項目需要目錄但已記錄為非目錄：{path}",
    )
    _register(
        "{path}: 无法读取父目录：{exc}",
        en="{path}: cannot read parent directory: {exc}",
        tw="{path}: 無法讀取父目錄：{exc}",
        hk="{path}: 無法讀取父目錄：{exc}",
    )
    _register(
        "{path}: 父路径不是真实目录",
        en="{path}: parent path is not a real directory",
        tw="{path}: 父路徑不是真實目錄",
        hk="{path}: 父路徑不是真實目錄",
    )
    _register(
        "{path}: 无法读取元数据：{exc}",
        en="{path}: cannot read metadata: {exc}",
        tw="{path}: 無法讀取中繼資料：{exc}",
        hk="{path}: 無法讀取中繼資料：{exc}",
    )
    _register(
        "跳过符号链接/联接/特殊项（不跟随）：{path}",
        en="Skipping symbolic link, junction, or special item (not followed): {path}",
        tw="略過符號連結/目錄聯結/特殊項目（不跟隨）：{path}",
        hk="略過符號連結/目錄聯結/特殊項目（不跟隨）：{path}",
    )
    _register(
        "跳过保留名称路径（不进入/不复制）：{path}",
        en="Skipping reserved-name path (not entering or copying): {path}",
        tw="略過保留名稱路徑（不進入/不複製）：{path}",
        hk="略過保留名稱路徑（不進入/不複製）：{path}",
    )
    _register(
        "{label}: 无法枚举目录：{exc}",
        en="{label}: cannot enumerate directory: {exc}",
        tw="{label}: 無法列舉目錄：{exc}",
        hk="{label}: 無法列舉目錄：{exc}",
    )
    _register(
        "目标父路径不是真实目录：{path}",
        en="Destination parent path is not a real directory: {path}",
        tw="目標父路徑不是真實目錄：{path}",
        hk="目標父路徑不是真實目錄：{path}",
    )
    _register(
        "目标父目录已变化：{path}",
        en="Destination parent directory has changed: {path}",
        tw="目標父目錄已變更：{path}",
        hk="目標父目錄已變更：{path}",
    )

    # ---- hash tables ---------------------------------------------------
    _register(
        "保留路径不得写入哈希表：{path}",
        en="Reserved paths cannot be written to the hash table: {path}",
        tw="保留路徑不得寫入雜湊表：{path}",
        hk="保留路徑不得寫入雜湊表：{path}",
    )
    _register(
        "路径键与相对路径不一致：{path}",
        en="Path key does not match relative path: {path}",
        tw="路徑鍵與相對路徑不一致：{path}",
        hk="路徑鍵與相對路徑不一致：{path}",
    )
    _register(
        "文件条目不完整：{path}",
        en="Incomplete file entry: {path}",
        tw="檔案項目不完整：{path}",
        hk="檔案項目不完整：{path}",
    )
    _register(
        "文件摘要无效：{path}",
        en="Invalid file digest: {path}",
        tw="檔案摘要無效：{path}",
        hk="檔案摘要無效：{path}",
    )
    _register(
        "非普通文件不应带有摘要：{path}",
        en="Non-file entries must not carry a digest: {path}",
        tw="非檔案項目不應帶有摘要：{path}",
        hk="非檔案項目不應帶有摘要：{path}",
    )
    _register(
        "未知条目类型：{kind}",
        en="Unknown entry type: {kind}",
        tw="未知項目類型：{kind}",
        hk="未知項目類型：{kind}",
    )
    _register(
        "写入哈希表失败：{exc}",
        en="Failed to write hash table: {exc}",
        tw="寫入雜湊表失敗：{exc}",
        hk="寫入雜湊表失敗：{exc}",
    )
    _register(
        "缺少 {role} 角色哈希表：{path}",
        en="Missing hash table with {role} role: {path}",
        tw="缺少 {role} 角色雜湊表：{path}",
        hk="缺少 {role} 角色雜湊表：{path}",
    )
    _register(
        "；{hint}",
        en="; {hint}",
        tw="；{hint}",
        hk="；{hint}",
    )
    _register(
        "哈希表不能是符号链接：{path}",
        en="Hash table cannot be a symbolic link: {path}",
        tw="雜湊表不能是符號連結：{path}",
        hk="雜湊表不能是符號連結：{path}",
    )
    _register(
        "rules_json 格式无效。",
        en="Invalid rules_json format.",
        tw="rules_json 格式無效。",
        hk="rules_json 格式無效。",
    )
    _register(
        "rules_json 不是规范格式。",
        en="rules_json is not in canonical form.",
        tw="rules_json 不是標準格式。",
        hk="rules_json 不是標準格式。",
    )
    _register(
        "排除规则校验和不匹配。",
        en="Exclusion rule checksums do not match.",
        tw="排除規則驗證和不相符。",
        hk="排除規則驗證和不相符。",
    )
    _register(
        "路径键不匹配：{path}",
        en="Path key mismatch: {path}",
        tw="路徑鍵不相符：{path}",
        hk="路徑鍵不相符：{path}",
    )
    _register(
        "未知条目类型：{kind}",
        en="Unknown entry type: {kind}",
        tw="未知項目類型：{kind}",
        hk="未知項目類型：{kind}",
    )
    _register(
        "文件条目损坏：{path}",
        en="Corrupt file entry: {path}",
        tw="檔案項目損壞：{path}",
        hk="檔案項目損壞：{path}",
    )
    _register(
        "非文件条目带有摘要：{path}",
        en="Non-file entry carries a digest: {path}",
        tw="非檔案項目帶有摘要：{path}",
        hk="非檔案項目帶有摘要：{path}",
    )
    _register(
        "读取哈希表失败：{path}：{exc}",
        en="Failed to read hash table: {path}: {exc}",
        tw="讀取雜湊表失敗：{path}：{exc}",
        hk="讀取雜湊表失敗：{path}：{exc}",
    )
    _register(
        "条目相对路径不是字符串。",
        en="Entry relative path is not a string.",
        tw="項目相對路徑不是字串。",
        hk="項目相對路徑不是字串。",
    )
    _register(
        "哈希表包含保留路径：{path}",
        en="Hash table contains a reserved path: {path}",
        tw="雜湊表包含保留路徑：{path}",
        hk="雜湊表包含保留路徑：{path}",
    )
    _register(
        "哈希表缺少元数据：{missing}",
        en="Hash table is missing metadata: {missing}",
        tw="雜湊表缺少中繼資料：{missing}",
        hk="雜湊表缺少中繼資料：{missing}",
    )
    _register(
        "不支持的哈希表版本：{version}（当前为 {current}），请重新建表。",
        en="Unsupported hash table version: {version} (current is {current}); please rebuild the table.",
        tw="不支援的雜湊表版本：{version}（目前為 {current}），請重新建立雜湊表。",
        hk="不支援的雜湊表版本：{version}（目前為 {current}），請重新建立雜湊表。",
    )
    _register(
        "哈希表版本过旧：{version}（当前为 {current}）；请先运行 qfs hash 重新建表。",
        en="Hash table version is too old: {version} (current is {current}); run qfs hash to rebuild it first.",
        tw="雜湊表版本過舊：{version}（目前為 {current}）；請先執行 qfs hash 重新建立雜湊表。",
        hk="雜湊表版本過舊：{version}（目前為 {current}）；請先執行 qfs hash 重新建立雜湊表。",
    )
    _register(
        "检测到旧版哈希表（版本 {version}），正在重建为版本 {current}。",
        en="Detected an older hash table (version {version}); rebuilding as version {current}.",
        tw="偵測到舊版雜湊表（版本 {version}），正在重建為版本 {current}。",
        hk="偵測到舊版雜湊表（版本 {version}），正在重建為版本 {current}。",
    )
    _register(
        "条目指纹无效：{path}",
        en="Invalid entry fingerprint: {path}",
        tw="項目指紋無效：{path}",
        hk="項目指紋無效：{path}",
    )
    _register(
        "远端哈希表版本过旧，请先运行 qfs hash 重新建表。",
        en="Remote hash table version is too old; run qfs hash to rebuild it first.",
        tw="遠端雜湊表版本過舊，請先執行 qfs hash 重新建立雜湊表。",
        hk="遠端雜湊表版本過舊，請先執行 qfs hash 重新建立雜湊表。",
    )
    _register(
        "哈希表角色不符：文件记录为 {recorded}，本次需要 {required}。",
        en="Hash table role mismatch: file records {recorded}, but {required} is required.",
        tw="雜湊表角色不符：檔案記錄為 {recorded}，本次需要 {required}。",
        hk="雜湊表角色不符：檔案記錄為 {recorded}，本次需要 {required}。",
    )
    _register(
        "created_ns 无效。",
        en="Invalid created_ns.",
        tw="created_ns 無效。",
        hk="created_ns 無效。",
    )
    _register(
        "更新哈希表失败：{exc}",
        en="Failed to update hash table: {exc}",
        tw="更新雜湊表失敗：{exc}",
        hk="更新雜湊表失敗：{exc}",
    )

    # ---- hashing -------------------------------------------------------
    _register(
        "文件在读取期间持续变化",
        en="File kept changing while being read",
        tw="檔案在讀取期間持續變動",
        hk="檔案在讀取期間持續變動",
    )
    _register(
        "无法读取文件元数据：{exc}",
        en="Cannot read file metadata: {exc}",
        tw="無法讀取檔案中繼資料：{exc}",
        hk="無法讀取檔案中繼資料：{exc}",
    )
    _register(
        "路径不再是普通文件",
        en="Path is no longer a regular file",
        tw="路徑不再是一般檔案",
        hk="路徑不再是一般檔案",
    )
    _register(
        "读取失败：{exc}",
        en="Read failed: {exc}",
        tw="讀取失敗：{exc}",
        hk="讀取失敗：{exc}",
    )
    _register(
        "哈希计算失败：{exc}",
        en="Hashing failed: {exc}",
        tw="雜湊計算失敗：{exc}",
        hk="雜湊計算失敗：{exc}",
    )
    _register(
        "文件在计算期间发生变化",
        en="File changed while hashing",
        tw="檔案在計算期間發生變化",
        hk="檔案在計算期間發生變化",
    )
    _register(
        "扫描未能生成完整哈希表。",
        en="The scan did not produce a complete hash table.",
        tw="掃描未能產生完整雜湊表。",
        hk="掃描未能產生完整雜湊表。",
    )
    _register(
        "{path}: 哈希结果类型异常",
        en="{path}: unexpected hash result type",
        tw="{path}: 雜湊結果類型異常",
        hk="{path}: 雜湊結果類型異常",
    )
    _register(
        "哈希计算未能生成完整哈希表。",
        en="Hashing did not produce a complete hash table.",
        tw="雜湊計算未能產生完整雜湊表。",
        hk="雜湊計算未能產生完整雜湊表。",
    )

    # ---- transfer ------------------------------------------------------
    _register("已取消。", en="Cancelled.", tw="已取消。", hk="已取消。")
    _register(
        "传输已取消。",
        en="Transfer cancelled.",
        tw="傳輸已取消。",
        hk="傳輸已取消。",
    )
    _register(
        "传输条目缺少摘要或大小：{path}",
        en="Transfer entry is missing a digest or size: {path}",
        tw="傳輸項目缺少摘要或大小：{path}",
        hk="傳輸項目缺少摘要或大小：{path}",
    )
    _register(
        "写入未取得进展",
        en="Write made no progress",
        tw="寫入未取得進展",
        hk="寫入未取得進展",
    )
    _register(
        "续传状态路径不是普通文件：{path}",
        en="Resume state path is not a regular file: {path}",
        tw="續傳狀態路徑不是一般檔案：{path}",
        hk="續傳狀態路徑不是一般檔案：{path}",
    )
    _register(
        "无效的传输条目：{path}",
        en="Invalid transfer entry: {path}",
        tw="無效的傳輸項目：{path}",
        hk="無效的傳輸項目：{path}",
    )
    _register(
        "目标父目录不存在：{path}",
        en="Destination parent directory does not exist: {path}",
        tw="目標父目錄不存在：{path}",
        hk="目標父目錄不存在：{path}",
    )
    _register(
        "目标父路径不是真实目录：{path}",
        en="Destination parent path is not a real directory: {path}",
        tw="目標父路徑不是真實目錄：{path}",
        hk="目標父路徑不是真實目錄：{path}",
    )
    _register(
        "源文件已不存在：{path}",
        en="Source file no longer exists: {path}",
        tw="來源檔案已不存在：{path}",
        hk="來源檔案已不存在：{path}",
    )
    _register(
        "源路径不再是普通文件：{path}",
        en="Source path is no longer a regular file: {path}",
        tw="來源路徑不再是一般檔案：{path}",
        hk="來源路徑不再是一般檔案：{path}",
    )
    _register(
        "源文件大小已变化：{path}",
        en="Source file size changed: {path}",
        tw="來源檔案大小已變更：{path}",
        hk="來源檔案大小已變更：{path}",
    )
    _register(
        "续传前缀校验失败：{path}",
        en="Resume prefix verification failed: {path}",
        tw="續傳前段驗證失敗：{path}",
        hk="續傳前段驗證失敗：{path}",
    )
    _register(
        "无法打开源文件：{exc}",
        en="Cannot open source file: {exc}",
        tw="無法開啟來源檔案：{exc}",
        hk="無法開啟來源檔案：{exc}",
    )
    _register(
        "源文件在读取时缩短：{path}",
        en="Source file shrank while being read: {path}",
        tw="來源檔案在讀取時縮短：{path}",
        hk="來源檔案在讀取時縮短：{path}",
    )
    _register(
        "复制后的 BLAKE3 与计划不一致（源内容变化或读写异常）：{path}",
        en="Comparisons after copying do not match the plan: BLAKE3 differs (source changed or an I/O error occurred): {path}",
        tw="複製後的 BLAKE3 與計畫不一致（來源內容變動或讀寫異常）：{path}",
        hk="複製後的 BLAKE3 與計劃不一致（來源內容變動或讀寫異常）：{path}",
    )
    _register(
        "无法替换目标文件：{exc}",
        en="Cannot replace destination file: {exc}",
        tw="無法取代目標檔案：{exc}",
        hk="無法取代目標檔案：{exc}",
    )
    _register(
        "{path}: 重试 {retries} 次后仍失败：{error}",
        en="{path}: still failed after {retries} retries: {error}",
        tw="{path}: 重試 {retries} 次後仍失敗：{error}",
        hk="{path}: 重試 {retries} 次後仍失敗：{error}",
    )

    # ---- sync orchestration -------------------------------------------
    _register(
        "……另有 {count} 项",
        en="... and {count} more",
        tw="……另有 {count} 項",
        hk="……另有 {count} 項",
    )
    _register(
        "同步计划：",
        en="Sync plan:",
        tw="同步計畫：",
        hk="同步計劃：",
    )
    _register(
        "  传输文件：{count} 个（新增 {new}，覆盖 {replace}），共 {size}",
        en="  Transfer files: {count} ({new} new, {replace} overwrite), {size} total",
        tw="  傳輸檔案：{count} 個（新增 {new}，覆寫 {replace}），共 {size}",
        hk="  傳輸檔案：{count} 個（新增 {new}，覆寫 {replace}），共 {size}",
    )
    _register(
        "  创建目录：{count} 个",
        en="  Create directories: {count}",
        tw="  建立目錄：{count} 個",
        hk="  建立目錄：{count} 個",
    )
    _register(
        "  内容相同：{count} 个文件",
        en="  Identical content: {count} files",
        tw="  內容相同：{count} 個檔案",
        hk="  內容相同：{count} 個檔案",
    )
    _register(
        "  跳过特殊项：{count} 个",
        en="  Skipped special items: {count}",
        tw="  略過特殊項目：{count} 個",
        hk="  略過特殊項目：{count} 個",
    )
    _register(
        "  隔离障碍：{count} 个（已由 --delete --force 授权）",
        en="  Quarantine obstacles: {count} (authorized by --delete --force)",
        tw="  隔離障礙：{count} 個（已由 --delete --force 授權）",
        hk="  隔離障礙：{count} 個（已由 --delete --force 授權）",
    )
    _register(
        "  类型冲突：{count} 个",
        en="  Type conflicts: {count}",
        tw="  類型衝突：{count} 個",
        hk="  類型衝突：{count} 個",
    )
    _register(
        "  删除多余项：{files} 个文件、{dirs} 个目录",
        en="  Delete extras: {files} files, {dirs} directories",
        tw="  刪除多餘項目：{files} 個檔案、{dirs} 個目錄",
        hk="  刪除多餘項目：{files} 個檔案、{dirs} 個目錄",
    )
    _register(
        "删除 {path}",
        en="Delete {path}",
        tw="刪除 {path}",
        hk="刪除 {path}",
    )
    _register(
        "  目标端多余项：保留（未启用 --delete）",
        en="  Destination extras: keep (--delete not enabled)",
        tw="  目標端多餘項目：保留（未啟用 --delete）",
        hk="  目標端多餘項目：保留（未啟用 --delete）",
    )
    _register(
        "传输 {path}",
        en="Transfer {path}",
        tw="傳輸 {path}",
        hk="傳輸 {path}",
    )
    _register(
        "即将执行删除或清除障碍，操作不可撤销：",
        en="About to delete items or remove obstacles. This cannot be undone:",
        tw="即將執行刪除或清除障礙，操作無法復原：",
        hk="即將執行刪除或清除障礙，操作無法復原：",
    )
    _register(
        "  - 隔离 {count} 个路径类型障碍",
        en="  - Quarantine {count} path type obstacles",
        tw="  - 隔離 {count} 個路徑類型障礙",
        hk="  - 隔離 {count} 個路徑類型障礙",
    )
    _register(
        "  - 直接删除 {count} 个路径类型冲突项（不隔离，无法恢复）",
        en="  - Directly delete {count} path type conflicts (no quarantine, unrecoverable)",
        tw="  - 直接刪除 {count} 個路徑類型衝突項目（不隔離，無法復原）",
        hk="  - 直接刪除 {count} 個路徑類型衝突項目（不隔離，無法復原）",
    )
    _register(
        "警告：直接删除的冲突项不会保留隔离副本，删除后永远无法恢复。",
        en="Warning: directly deleted conflicts do not keep a quarantine copy and cannot be recovered after deletion.",
        tw="警告：直接刪除的衝突項目不會保留隔離副本，刪除後永遠無法復原。",
        hk="警告：直接刪除的衝突項目不會保留隔離副本，刪除後永遠無法復原。",
    )
    _register(
        "  - 删除 {count} 个多余文件，{size}",
        en="  - Delete {count} extra files, {size}",
        tw="  - 刪除 {count} 個多餘檔案，{size}",
        hk="  - 刪除 {count} 個多餘檔案，{size}",
    )
    _register(
        "  - 尝试移除 {count} 个空目录",
        en="  - Attempt to remove {count} empty directories",
        tw="  - 嘗試移除 {count} 個空目錄",
        hk="  - 嘗試移除 {count} 個空目錄",
    )
    _register(
        "输入 y 确认，其他输入取消：",
        en="Type y to confirm; any other input cancels:",
        tw="輸入 y 確認，其他輸入取消：",
        hk="輸入 y 確認，其他輸入取消：",
    )
    _register(
        "发现 {count} 个路径类型冲突；未写入任何目标文件。",
        en="Found {count} path type conflicts; no destination files were written.",
        tw="發現 {count} 個路徑類型衝突；未寫入任何目標檔案。",
        hk="發現 {count} 個路徑類型衝突；未寫入任何目標檔案。",
    )
    _register(
        "加 --delete --force 并确认后可隔离可移除的障碍。",
        en="Add --delete --force and confirm to quarantine removable obstacles.",
        tw="加上 --delete --force 並確認後，即可隔離可移除的障礙。",
        hk="加上 --delete --force 並確認後，即可隔離可移除的障礙。",
    )
    _register(
        "冲突障碍是特殊项，不能自动移除：{path}",
        en="Conflict obstacle is a special item and cannot be removed automatically: {path}",
        tw="衝突障礙是特殊項目，無法自動移除：{path}",
        hk="衝突障礙是特殊項目，無法自動移除：{path}",
    )
    _register(
        "冲突目标已不存在，请重新规划：{path}",
        en="Conflict target no longer exists; please plan again: {path}",
        tw="衝突目標已不存在，請重新規劃：{path}",
        hk="衝突目標已不存在，請重新規劃：{path}",
    )
    _register(
        "无法读取冲突障碍：{path}：{exc}",
        en="Cannot read conflict obstacle: {path}: {exc}",
        tw="無法讀取衝突障礙：{path}：{exc}",
        hk="無法讀取衝突障礙：{path}：{exc}",
    )
    _register(
        "冲突障碍是链接或重解析点，不能移除：{path}",
        en="Conflict obstacle is a link or reparse point and cannot be removed: {path}",
        tw="衝突障礙是連結或重新解析點，無法移除：{path}",
        hk="衝突障礙是連結或重新解析點，無法移除：{path}",
    )
    _register(
        "冲突障碍已变化，请重新运行：{path}",
        en="Conflict obstacle has changed; please rerun: {path}",
        tw="衝突障礙已變更，請重新執行：{path}",
        hk="衝突障礙已變更，請重新執行：{path}",
    )
    _register(
        "冲突目录包含被排除、特殊、不可读或未列入删除计划的内容，不能安全隔离：{path}",
        en="The conflicting directory contains excluded, special, unreadable, or undeleted content and cannot be quarantined safely: {path}",
        tw="衝突目錄包含被排除、特殊、無法讀取或未列入刪除計畫的內容，無法安全隔離：{path}",
        hk="衝突目錄包含被排除、特殊、無法讀取或未列入刪除計劃的內容，無法安全隔離：{path}",
    )
    _register(
        "未知冲突类型：{kind}",
        en="Unknown conflict type: {kind}",
        tw="未知衝突類型：{kind}",
        hk="未知衝突類型：{kind}",
    )
    _register(
        "冲突目标已不存在：{path}",
        en="Conflict target no longer exists: {path}",
        tw="衝突目標已不存在：{path}",
        hk="衝突目標已不存在：{path}",
    )
    _register(
        "障碍是链接或重解析点：{path}",
        en="Obstacle is a link or reparse point: {path}",
        tw="障礙是連結或重新解析點：{path}",
        hk="障礙是連結或重新解析點：{path}",
    )
    _register(
        "障碍类型已变化：{path}",
        en="Obstacle type has changed: {path}",
        tw="障礙類型已變更：{path}",
        hk="障礙類型已變更：{path}",
    )
    _register(
        "隔离冲突障碍失败：{exc}",
        en="Failed to quarantine conflict obstacles: {exc}",
        tw="隔離衝突障礙失敗：{exc}",
        hk="隔離衝突障礙失敗：{exc}",
    )
    _register(
        "；以下路径未能恢复，保留在隔离区 {run_dir}：{paths}",
        en="; the following paths could not be restored and remain in the quarantine area {run_dir}: {paths}",
        tw="；以下路徑未能還原，保留在隔離區 {run_dir}：{paths}",
        hk="；以下路徑未能還原，保留在隔離區 {run_dir}：{paths}",
    )
    _register(
        "无法创建目标目录 {path}：{exc}",
        en="Cannot create destination directory {path}: {exc}",
        tw="無法建立目標目錄 {path}：{exc}",
        hk="無法建立目標目錄 {path}：{exc}",
    )
    _register(
        "无法读取目标目录 {path}：{exc}",
        en="Cannot read destination directory {path}: {exc}",
        tw="無法讀取目標目錄 {path}：{exc}",
        hk="無法讀取目標目錄 {path}：{exc}",
    )
    _register(
        "目标目录路径不是真实目录：{path}",
        en="Destination directory path is not a real directory: {path}",
        tw="目標目錄路徑不是真實目錄：{path}",
        hk="目標目錄路徑不是真實目錄：{path}",
    )
    _register(
        "{path}: 无法读取待删文件：{exc}",
        en="{path}: cannot read file to delete: {exc}",
        tw="{path}: 無法讀取待刪檔案：{exc}",
        hk="{path}: 無法讀取待刪檔案：{exc}",
    )
    _register(
        "{path}: 已变为其他类型，未删除",
        en="{path}: type changed; not deleted",
        tw="{path}: 已變為其他類型，未刪除",
        hk="{path}: 已變為其他類型，未刪除",
    )
    _register(
        "{path}: 规划后已变化，未删除",
        en="{path}: changed after planning; not deleted",
        tw="{path}: 規劃後已變更，未刪除",
        hk="{path}: 規劃後已變更，未刪除",
    )
    _register(
        "{path}: 删除失败：{exc}",
        en="{path}: delete failed: {exc}",
        tw="{path}: 刪除失敗：{exc}",
        hk="{path}: 刪除失敗：{exc}",
    )
    _register(
        "{path}: 无法读取待删目录：{exc}",
        en="{path}: cannot read directory to delete: {exc}",
        tw="{path}: 無法讀取待刪目錄：{exc}",
        hk="{path}: 無法讀取待刪目錄：{exc}",
    )
    _register(
        "保留目录（非空，可能含被排除项、特殊项或新内容）：{path}",
        en="Keeping directory (not empty; may contain excluded, special, or new items): {path}",
        tw="保留目錄（非空，可能含有被排除項目、特殊項目或新內容）：{path}",
        hk="保留目錄（非空，可能含有被排除項目、特殊項目或新內容）：{path}",
    )
    _register(
        "{path}: 删除目录失败：{exc}",
        en="{path}: delete directory failed: {exc}",
        tw="{path}: 刪除目錄失敗：{exc}",
        hk="{path}: 刪除目錄失敗：{exc}",
    )
    _register(
        "隔离区内出现链接或重解析点，停止清除：{path}",
        en="Link or reparse point found inside quarantine area; stopping cleanup: {path}",
        tw="隔離區內出現連結或重新解析點，停止清除：{path}",
        hk="隔離區內出現連結或重新解析點，停止清除：{path}",
    )
    _register(
        "--force 只能与 --delete 一起使用。",
        en="--force can only be used with --delete.",
        tw="--force 只能與 --delete 一起使用。",
        hk="--force 只能與 --delete 一起使用。",
    )
    _register(
        "--retries 不能为负数。",
        en="--retries cannot be negative.",
        tw="--retries 不能為負數。",
        hk="--retries 不能為負數。",
    )
    _register(
        "[1/4] 扫描并计算源端哈希表……",
        en="[1/4] Scanning source and building its hash table...",
        tw="[1/4] 掃描並計算來源端雜湊表……",
        hk="[1/4] 掃描並計算來源端雜湊表……",
    )
    _register(
        "哈希表·{role}",
        en="Hash table · {role}",
        tw="雜湊表·{role}",
        hk="雜湊表·{role}",
    )
    _register(
        "  源端：{entries} 个条目，复用 {hits}，重算 {hashed}，读取 {size}",
        en="  Source: {entries} entries, {hits} reused, {hashed} rehashed, {size} read",
        tw="  來源端：{entries} 個項目，重用 {hits}，重算 {hashed}，讀取 {size}",
        hk="  來源端：{entries} 個項目，重用 {hits}，重算 {hashed}，讀取 {size}",
    )
    _register(
        "  警告：{message}",
        en="  Warning: {message}",
        tw="  警告：{message}",
        hk="  警告：{message}",
    )
    _register(
        "  警告：另有 {count} 条特殊项跳过记录",
        en="  Warning: {count} additional skipped special items not shown",
        tw="  警告：另有 {count} 條特殊項目略過記錄",
        hk="  警告：另有 {count} 條特殊項目略過記錄",
    )
    _register(
        "[2/4] 扫描并计算目标端哈希表……",
        en="[2/4] Scanning destination and building its hash table...",
        tw="[2/4] 掃描並計算目標端雜湊表……",
        hk="[2/4] 掃描並計算目標端雜湊表……",
    )
    _register(
        "  目标端：{entries} 个条目，复用 {hits}，重算 {hashed}，读取 {size}",
        en="  Destination: {entries} entries, {hits} reused, {hashed} rehashed, {size} read",
        tw="  目標端：{entries} 個項目，重用 {hits}，重算 {hashed}，讀取 {size}",
        hk="  目標端：{entries} 個項目，重用 {hits}，重算 {hashed}，讀取 {size}",
    )
    _register(
        "[3/4] 对比哈希表……",
        en="[3/4] Comparing hash tables...",
        tw="[3/4] 比對雜湊表……",
        hk="[3/4] 比對雜湊表……",
    )
    _register(
        "冲突源条目已缺失：{path}",
        en="Conflict source entry is missing: {path}",
        tw="衝突來源項目已遺失：{path}",
        hk="衝突來源項目已遺失：{path}",
    )
    _register(
        "干跑结束：未写入目标文件，未执行删除或隔离。",
        en="Dry run complete: no destination files were written, and no deletions or quarantines were performed.",
        tw="預演結束：未寫入目標檔案，未執行刪除或隔離。",
        hk="預演結束：未寫入目標檔案，未執行刪除或隔離。",
    )
    _register(
        "此操作需要删除确认；非交互环境请显式加 --yes。",
        en="This operation requires delete confirmation; add --yes explicitly in non-interactive environments.",
        tw="此操作需要刪除確認；非互動環境請明確加上 --yes。",
        hk="此操作需要刪除確認；非互動環境請明確加上 --yes。",
    )
    _register(
        "已取消删除；未修改目标。",
        en="Deletion cancelled; destination was not modified.",
        tw="已取消刪除；未修改目標。",
        hk="已取消刪除；未修改目標。",
    )
    _register(
        "目标可用空间不足：至少还需 {size}。",
        en="Not enough free space on the destination: at least {size} more is required.",
        tw="目標可用空間不足：至少還需 {size}。",
        hk="目標可用空間不足：至少還需 {size}。",
    )
    _register(
        "  已隔离 {count} 个障碍到：{run_dir}",
        en="  Quarantined {count} obstacles to: {run_dir}",
        tw="  已隔離 {count} 個障礙到：{run_dir}",
        hk="  已隔離 {count} 個障礙到：{run_dir}",
    )
    _register(
        "  直接删除冲突项：{count} 个（--no-quarantine，不保留隔离副本）",
        en="  Directly delete conflicts: {count} (--no-quarantine, no quarantine copy kept)",
        tw="  直接刪除衝突項目：{count} 個（--no-quarantine，不保留隔離副本）",
        hk="  直接刪除衝突項目：{count} 個（--no-quarantine，不保留隔離副本）",
    )
    _register(
        "  已直接删除 {count} 个冲突项（未隔离）",
        en="  Directly deleted {count} conflict items (no quarantine)",
        tw="  已直接刪除 {count} 個衝突項目（未隔離）",
        hk="  已直接刪除 {count} 個衝突項目（未隔離）",
    )
    _register(
        "冲突项包含链接、特殊项、计划外内容或类型已变化，不能直接删除：{path}",
        en="Conflict item contains links, special items, unplanned content, or has changed type; cannot delete directly: {path}",
        tw="衝突項目包含連結、特殊項目、計畫外內容或類型已變更，不能直接刪除：{path}",
        hk="衝突項目包含連結、特殊項目、計劃外內容或類型已變更，不能直接刪除：{path}",
    )
    _register(
        "直接删除冲突项失败：{path}：{exc}",
        en="Failed to directly delete conflict item: {path}: {exc}",
        tw="直接刪除衝突項目失敗：{path}：{exc}",
        hk="直接刪除衝突項目失敗：{path}：{exc}",
    )
    _register(
        "{message}\n已隔离的障碍保留在：{run_dir}",
        en="{message}\nQuarantined obstacles remain at: {run_dir}",
        tw="{message}\n已隔離的障礙保留在：{run_dir}",
        hk="{message}\n已隔離的障礙保留在：{run_dir}",
    )
    _register(
        "[4/4] 并行传输文件……",
        en="[4/4] Transferring files in parallel...",
        tw="[4/4] 並行傳輸檔案……",
        hk="[4/4] 並行傳輸檔案……",
    )
    _register(
        "  传输 {count} 个文件，共 {size}",
        en="  Transferring {count} files, {size} total",
        tw="  傳輸 {count} 個檔案，共 {size}",
        hk="  傳輸 {count} 個檔案，共 {size}",
    )
    _register(
        "{path}: 传输结果异常",
        en="{path}: unexpected transfer result",
        tw="{path}: 傳輸結果異常",
        hk="{path}: 傳輸結果異常",
    )
    _register(
        "已取消；已完成文件保留，续传进度已保存，未执行镜像删除。",
        en="Cancelled; completed files were kept, resume progress was saved, and mirror deletion was not performed.",
        tw="已取消；已完成檔案保留，續傳進度已儲存，未執行鏡像刪除。",
        hk="已取消；已完成檔案保留，續傳進度已儲存，未執行鏡像刪除。",
    )
    _register(
        " 目标哈希表更新失败：{error}",
        en=" Failed to update destination hash table: {error}",
        tw=" 目標雜湊表更新失敗：{error}",
        hk=" 目標雜湊表更新失敗：{error}",
    )
    _register(
        " 隔离区保留在：{run_dir}",
        en=" Quarantine area kept at: {run_dir}",
        tw=" 隔離區保留在：{run_dir}",
        hk=" 隔離區保留在：{run_dir}",
    )
    _register(
        "警告：{message}",
        en="Warning: {message}",
        tw="警告：{message}",
        hk="警告：{message}",
    )
    _register(
        "  已完成传输 {done}/{total} 个文件",
        en="  Transferred {done}/{total} files",
        tw="  已完成傳輸 {done}/{total} 個檔案",
        hk="  已完成傳輸 {done}/{total} 個檔案",
    )
    _register(
        "  已完成传输 {done}/{total} 个文件，失败 {count} 个",
        en="  Transferred {done}/{total} files, {count} failed",
        tw="  已完成傳輸 {done}/{total} 個檔案，失敗 {count} 個",
        hk="  已完成傳輸 {done}/{total} 個檔案，失敗 {count} 個",
    )
    _register(
        "警告：更新目标哈希表失败：{error}",
        en="Warning: failed to update destination hash table: {error}",
        tw="警告：更新目標雜湊表失敗：{error}",
        hk="警告：更新目標雜湊表失敗：{error}",
    )
    _register(
        "因存在失败，本次跳过镜像删除。",
        en="Because of failures, mirror deletion was skipped for this run.",
        tw="因有失敗，本次略過鏡像刪除。",
        hk="因有失敗，本次略過鏡像刪除。",
    )
    _register(
        "隔离区保留在：{run_dir}",
        en="Quarantine area kept at: {run_dir}",
        tw="隔離區保留在：{run_dir}",
        hk="隔離區保留在：{run_dir}",
    )
    _register(
        "同步未完全成功；可修正问题后重新运行，续传进度已保留。",
        en="Sync did not complete successfully; fix the problem and rerun. Resume progress has been kept.",
        tw="同步未完全成功；修正問題後可重新執行，續傳進度已保留。",
        hk="同步未完全成功；修正問題後可重新執行，續傳進度已保留。",
    )
    _register(
        "说明：{message}",
        en="Note: {message}",
        tw="說明：{message}",
        hk="說明：{message}",
    )
    _register(
        "哈希表更新：{error}",
        en="Hash table update: {error}",
        tw="雜湊表更新：{error}",
        hk="雜湊表更新：{error}",
    )
    _register(
        "清除隔离区失败：{exc}",
        en="Failed to clean quarantine area: {exc}",
        tw="清除隔離區失敗：{exc}",
        hk="清除隔離區失敗：{exc}",
    )
    _register(
        "警告：清除隔离区失败：{exc}",
        en="Warning: failed to clean quarantine area: {exc}",
        tw="警告：清除隔離區失敗：{exc}",
        hk="警告：清除隔離區失敗：{exc}",
    )
    _register(
        "同步结束：传输 {transferred} 个，删除 {deleted} 个，存在 {count} 个问题。",
        en="Sync finished: {transferred} transferred, {deleted} deleted, {count} problem(s).",
        tw="同步結束：傳輸 {transferred} 個，刪除 {deleted} 個，存在 {count} 個問題。",
        hk="同步結束：傳輸 {transferred} 個，刪除 {deleted} 個，存在 {count} 個問題。",
    )
    _register(
        "同步完成：传输 {transferred} 个文件，删除 {deleted} 个项目，无变化 {noop} 个文件。",
        en="Sync complete: {transferred} files transferred, {deleted} items deleted, {noop} files unchanged.",
        tw="同步完成：傳輸 {transferred} 個檔案，刪除 {deleted} 個項目，無變化 {noop} 個檔案。",
        hk="同步完成：傳輸 {transferred} 個檔案，刪除 {deleted} 個項目，無變化 {noop} 個檔案。",
    )

    # ---- control / UI --------------------------------------------------
    _register("自动", en="Auto", tw="自動", hk="自動")
    _register("全速", en="Full", tw="全速", hk="全速")
    _register("中速", en="Medium", tw="中速", hk="中速")
    _register("低速", en="Low", tw="低速", hk="低速")
    _register("运行中", en="Running", tw="執行中", hk="執行中")
    _register(
        "等待当前文件完成",
        en="Waiting for current file to finish",
        tw="等待目前檔案完成",
        hk="等待目前檔案完成",
    )
    _register(
        "已暂停（块边界）",
        en="Paused (block boundary)",
        tw="已暫停（區塊邊界）",
        hk="已暫停（區塊邊界）",
    )
    _register(
        "{label}（待校准后生效）",
        en="{label} (applies after calibration)",
        tw="{label}（待校準後生效）",
        hk="{label}（待校準後生效）",
    )
    _register(
        "{label}（校准中）",
        en="{label} (calibrating)",
        tw="{label}（校準中）",
        hk="{label}（校準中）",
    )
    _register(
        "正在取消，等待当前块结束",
        en="Cancelling; waiting for the current block to finish",
        tw="正在取消，等待目前區塊結束",
        hk="正在取消，等待目前區塊結束",
    )
    _register("不限速", en="No rate limit", tw="不限速", hk="不限速")
    _register(
        "限速 {rate}",
        en="Limit {rate}",
        tw="限速 {rate}",
        hk="限速 {rate}",
    )
    _register("模式：", en="Mode: ", tw="模式：", hk="模式：")
    _register("  状态：", en="  State: ", tw="  狀態：", hk="  狀態：")
    _register(
        "  并发：{current}/{maximum}{manual}  {limit}",
        en="  Workers: {current}/{maximum}{manual}  {limit}",
        tw="  並行：{current}/{maximum}{manual}  {limit}",
        hk="  並行：{current}/{maximum}{manual}  {limit}",
    )
    _register("（手动）", en=" (manual)", tw="（手動）", hk="（手動）")
    _register("↑/↓", en="↑/↓", tw="↑/↓", hk="↑/↓")
    _register("并发", en="workers", tw="並行數", hk="並行數")
    _register(
        "手动增减并发（1 到 {maximum}）；按 S 切回自动调度",
        en="Adjust concurrency manually (1 to {maximum}); press S to return to automatic scheduling",
        tw="手動增減並行數（1 到 {maximum}）；按 S 切回自動調度",
        hk="手動增減並行數（1 到 {maximum}）；按 S 切回自動調度",
    )
    _register(
        "文件重试中：标签显示已重试次数与总尝试次数",
        en="File retry in progress: the label shows the current attempt and the total attempts",
        tw="檔案重試中：標籤顯示已重試次數與總嘗試次數",
        hk="檔案重試中：標籤顯示已重試次數與總嘗試次數",
    )
    _register(
        "标准输入不是终端，按键不可用",
        en="Keys unavailable: stdin is not a terminal",
        tw="標準輸入不是終端機，按鍵不可用",
        hk="標準輸入不是終端機，按鍵不可用",
    )
    _register(
        "再按 Q 确认取消，其他键撤销",
        en="Press Q again to confirm cancel; any other key cancels",
        tw="再按 Q 確認取消，其他鍵撤銷",
        hk="再按 Q 確認取消，其他鍵撤銷",
    )
    _register("空格", en="Space", tw="空格", hk="空格")
    _register("暂停/继续", en="Pause/resume", tw="暫停/繼續", hk="暫停/繼續")
    _register("速度", en="Speed", tw="速度", hk="速度")
    _register("帮助", en="Help", tw="說明", hk="說明")
    _register("取消", en="Cancel", tw="取消", hk="取消")
    _register("撤销/关闭", en="Undo/close", tw="撤銷/關閉", hk="撤銷/關閉")
    _register("按键与运行说明", en="Keys and operation help", tw="按鍵與操作說明", hk="按鍵與操作說明")
    _register("  空格   ", en="  Space  ", tw="  空格   ", hk="  空格   ")
    _register("  自动   ", en="  Auto   ", tw="  自動   ", hk="  自動   ")
    _register("  全速   ", en="  Full   ", tw="  全速   ", hk="  全速   ")
    _register("  中/低速", en="  Med/Low", tw="  中/低速", hk="  中/低速")
    _register(
        "暂停/继续：第一次按等待当前文件完成，再按一次块边界暂停；已暂停时按空格继续",
        en="Pause/resume: first press waits for the current file to finish; press again to pause at a block boundary; press Space while paused to resume",
        tw="暫停/繼續：第一次按等待目前檔案完成，再按一次在區塊邊界暫停；已暫停時按空格繼續",
        hk="暫停/繼續：第一次按等待目前檔案完成，再按一次在區塊邊界暫停；已暫停時按空格繼續",
    )
    _register(
        "速度档位：自动 → 全速 → 中速 → 低速 → 自动",
        en="Speed mode: Auto → Full → Medium → Low → Auto",
        tw="速度檔位：自動 → 全速 → 中速 → 低速 → 自動",
        hk="速度檔位：自動 → 全速 → 中速 → 低速 → 自動",
    )
    _register(
        "打开或关闭本帮助",
        en="Open or close this help",
        tw="開啟或關閉本說明",
        hk="開啟或關閉本說明",
    )
    _register(
        "连按两次确认取消；其他键撤销，已写数据与检查点保留",
        en="Press twice to confirm cancellation; any other key cancels it; written data and checkpoints are kept",
        tw="連按兩次確認取消；其他鍵撤銷，已寫入資料與檢查點保留",
        hk="連按兩次確認取消；其他鍵撤銷，已寫入資料與檢查點保留",
    )
    _register(
        "关闭帮助、撤销取消确认，或取消尚未生效的暂停请求",
        en="Close help, cancel a pending cancellation, or cancel a pause request that has not taken effect",
        tw="關閉說明、撤銷取消確認，或取消尚未生效的暫停請求",
        hk="關閉說明、撤銷取消確認，或取消尚未生效的暫停請求",
    )
    _register(
        "依据吞吐、系统 CPU/内存和磁盘活动时间调整并发",
        en="Adjusts concurrency based on throughput, system CPU/memory, and disk active time",
        tw="依據輸送量、系統 CPU/記憶體和磁碟活動時間調整並行數",
        hk="依據輸送量、系統 CPU/記憶體和磁碟活動時間調整並行數",
    )
    _register(
        "不启用 CPU、内存与磁盘活动保护，逐级增加并发直至上限或队列清空",
        en="Disables CPU, memory, and disk activity protection; ramps concurrency step by step up to the limit or until the queue is empty",
        tw="不啟用 CPU、記憶體與磁碟活動保護，逐級增加並行數直至上限或佇列清空",
        hk="不啟用 CPU、記憶體與磁碟活動保護，逐級增加並行數直至上限或佇列清空",
    )
    _register(
        "按实测峰值速率的比例整体限速，并按档位减少并发",
        en="Applies an overall rate limit as a fraction of the measured peak rate and reduces concurrency by mode",
        tw="按實測峰值速率的比例整體限速，並依檔位減少並行數",
        hk="按實測峰值速率的比例整體限速，並依檔位減少並行數",
    )
    _register(
        "峰值校准中",
        en="Calibrating peak",
        tw="峰值校準中",
        hk="峰值校準中",
    )
    _register(
        "实测峰值 {rate}，最优并发 {workers}",
        en="Measured peak {rate}, optimal concurrency {workers}",
        tw="實測峰值 {rate}，最佳並行數 {workers}",
        hk="實測峰值 {rate}，最佳並行數 {workers}",
    )
    _register(
        "  {peak}；当前并发 {current}/{maximum}；{limit}",
        en="  {peak}; current concurrency {current}/{maximum}; {limit}",
        tw="  {peak}；目前並行數 {current}/{maximum}；{limit}",
        hk="  {peak}；目前並行數 {current}/{maximum}；{limit}",
    )
    _register(
        "  最近系统磁盘活动时间：{percent}%（仅自动档参与保护）",
        en="  Recent system disk active time: {percent}% (used for protection in Auto mode only)",
        tw="  最近系統磁碟活動時間：{percent}%（僅自動檔參與保護）",
        hk="  最近系統磁碟活動時間：{percent}%（僅自動檔參與保護）",
    )
    _register("总进度", en="Overall", tw="總進度", hk="總進度")
    _register("全部文件", en="All files", tw="全部檔案", hk="全部檔案")
    _register("剩 {time}", en="ETA {time}", tw="剩 {time}", hk="剩 {time}")
    _register(
        "……帮助内容因终端高度不足已截断",
        en="... help content truncated because the terminal is too short",
        tw="……說明內容因終端機高度不足已截斷",
        hk="……說明內容因終端機高度不足已截斷",
    )
    _register(
        "另 {count} 个活动线程未显示（增大终端高度可查看）",
        en="{count} more active workers not shown (increase terminal height to view)",
        tw="另 {count} 個執行緒未顯示（加大終端機高度可查看）",
        hk="另 {count} 個活動執行緒未顯示（增大終端機高度可查看）",
    )
    _register(
        "{done}/{total} 文件",
        en="{done}/{total} files",
        tw="{done}/{total} 檔案",
        hk="{done}/{total} 檔案",
    )

    # ---- plan pager ---------------------------------------------------
    _register(
        "不启用翻页器，直接输出计划",
        en="Disable the pager and print the plan directly",
        tw="不啟用翻頁器，直接輸出計畫",
        hk="不啟用翻頁器，直接輸出計劃",
    )
    _register(
        "第 {start}-{end}/{total} 行（{percent}%）",
        en="Lines {start}-{end} of {total} ({percent}%)",
        tw="第 {start}-{end}/{total} 行（{percent}%）",
        hk="第 {start}-{end}/{total} 行（{percent}%）",
    )
    _register(
        "空格/PageDown 下一页  B 上一页  J/K/↑↓ 滚动  D/U 半页  G 末尾  H 帮助  Q 退出",
        en="Space/PageDown next  B previous  J/K/↑↓ scroll  D/U half-page  G end  H help  Q quit",
        tw="空格/PageDown 下一頁  B 上一頁  J/K/↑↓ 捲動  D/U 半頁  G 結尾  H 說明  Q 離開",
        hk="空格/PageDown 下一頁  B 上一頁  J/K/↑↓ 捲動  D/U 半頁  G 結尾  H 說明  Q 離開",
    )
    _register("H 帮助  Q 退出", en="H help  Q quit", tw="H 說明  Q 離開", hk="H 說明  Q 離開")
    _register(
        "按任意键返回计划",
        en="Press any key to return to the plan",
        tw="按任意鍵返回計畫",
        hk="按任意鍵返回計劃",
    )
    _register(
        "翻页按键说明",
        en="Pager key reference",
        tw="翻頁按鍵說明",
        hk="翻頁按鍵說明",
    )
    _register(
        "空格 / PageDown / F：下一页",
        en="Space / PageDown / F: next page",
        tw="空格 / PageDown / F：下一頁",
        hk="空格 / PageDown / F：下一頁",
    )
    _register(
        "B / PageUp：上一页",
        en="B / PageUp: previous page",
        tw="B / PageUp：上一頁",
        hk="B / PageUp：上一頁",
    )
    _register(
        "J / ↓ / Enter 与 K / ↑：逐行滚动",
        en="J / ↓ / Enter and K / ↑: scroll one line",
        tw="J / ↓ / Enter 與 K / ↑：逐行捲動",
        hk="J / ↓ / Enter 與 K / ↑：逐行捲動",
    )
    _register(
        "D / U：向下 / 向上半页",
        en="D / U: half page down / up",
        tw="D / U：向下 / 向上半頁",
        hk="D / U：向下 / 向上半頁",
    )
    _register(
        "G / End 与 g / Home：跳到末尾 / 开头",
        en="G / End and g / Home: jump to end / start",
        tw="G / End 與 g / Home：跳到結尾 / 開頭",
        hk="G / End 與 g / Home：跳到結尾 / 開頭",
    )
    _register(
        "H / ?：打开或关闭本说明",
        en="H / ?: open or close this help",
        tw="H / ?：開啟或關閉本說明",
        hk="H / ?：開啟或關閉本說明",
    )
    _register(
        "Q / Esc / Ctrl-C：退出翻页器",
        en="Q / Esc / Ctrl-C: exit the pager",
        tw="Q / Esc / Ctrl-C：離開翻頁器",
        hk="Q / Esc / Ctrl-C：離開翻頁器",
    )
    _register(
        "终端缩放时会自动重新换行并保持当前位置",
        en="The terminal width is re-wrapped automatically on resize while keeping your position",
        tw="終端機寬度變更時會自動重新換行並保持目前位置",
        hk="終端機寬度變更時會自動重新換行並保持目前位置",
    )

    # ---- CLI -----------------------------------------------------------
    _register(
        "着色策略：auto 自动、always 总是、never 关闭",
        en="Colorize output: auto, always, or never",
        tw="著色策略：auto 自動、always 總是、never 關閉",
        hk="著色策略：auto 自動、always 總是、never 關閉",
    )
    _register(
        "界面语言：auto 自动，或 en_US、zh_CN、zh_TW、zh_HK",
        en="Interface language: auto, en_US, zh_CN, zh_TW, or zh_HK",
        tw="介面語言：auto 自動，或 en_US、zh_CN、zh_TW、zh_HK",
        hk="介面語言：auto 自動，或 en_US、zh_CN、zh_TW、zh_HK",
    )
    _register(
        "不支持的语言：{value}（可选 auto、en_US、zh_CN、zh_TW、zh_HK）",
        en="Unsupported language: {value} (choose auto, en_US, zh_CN, zh_TW, or zh_HK)",
        tw="不支援的語言：{value}（可選 auto、en_US、zh_CN、zh_TW、zh_HK）",
        hk="不支援的語言：{value}（可選 auto、en_US、zh_CN、zh_TW、zh_HK）",
    )
    _register("必须是正整数", en="must be a positive integer", tw="必須是正整數", hk="必須是正整數")
    _register(
        "必须是非负整数",
        en="must be a non-negative integer",
        tw="必須是非負整數",
        hk="必須是非負整數",
    )
    _register(
        "QuickFileSync：基于 BLAKE3 内容哈希的本地增量文件同步工具。默认以 src 为准新增和覆盖，不删除目标多余文件。",
        en="QuickFileSync: a local incremental file sync tool based on BLAKE3 content hashing. By default src is authoritative for additions and overwrites; extra destination files are kept.",
        tw="QuickFileSync：以 BLAKE3 內容雜湊為基礎的本機增量檔案同步工具。預設以 src 為準新增和覆寫，不刪除目標多餘檔案。",
        hk="QuickFileSync：以 BLAKE3 內容雜湊為基礎的本機增量檔案同步工具。預設以 src 為準新增和覆寫，不刪除目標多餘檔案。",
    )
    _register(
        "完整同步：两端分别建表（独立进度）→ 对比 → 实时进度仪表盘传输 → 可选镜像删除。",
        en="Full sync: build both hash tables (independent progress) → compare → transfer with a live progress dashboard → optional mirror deletion.",
        tw="完整同步：兩端分別建表（獨立進度）→ 比對 → 即時進度儀表板傳輸 → 可選鏡像刪除。",
        hk="完整同步：兩端分別建表（獨立進度）→ 比對 → 即時進度儀表板傳輸 → 可選鏡像刪除。",
    )
    _register("命令", en="Commands", tw="命令", hk="命令")
    _register("子命令", en="subcommand", tw="子命令", hk="子命令")
    _register("显示版本号并退出", en="show program's version number and exit", tw="顯示版本號碼並結束", hk="顯示版本號碼並結束")
    _register("位置参数", en="Positional arguments", tw="位置參數", hk="位置參數")
    _register("选项", en="Options", tw="選項", hk="選項")
    _register("用法：", en="Usage: ", tw="用法：", hk="用法：")
    _register("显示此帮助并退出", en="show this help message and exit", tw="顯示此說明並結束", hk="顯示此說明並結束")
    _register("更新两端哈希表、对比并同步", en="Update both hash tables, compare, and sync", tw="更新兩端雜湊表、比對並同步", hk="更新兩端雜湊表、比對並同步")
    _register("源目录（只读，.qfs 除外）", en="Source directory (read-only except .qfs)", tw="來源目錄（唯讀，.qfs 除外）", hk="來源目錄（唯讀，.qfs 除外）")
    _register("目标目录", en="Destination directory", tw="目標目錄", hk="目標目錄")
    _register("模式", en="PATTERN", tw="模式", hk="模式")
    _register(
        "Git 风格排除规则，可重复且按顺序生效",
        en="Git-style exclusion rule; may be repeated and applies in order",
        tw="Git 風格排除規則，可重複且依序生效",
        hk="Git 風格排除規則，可重複且依序生效",
    )
    _register(
        "忽略缓存，强制重算全部哈希",
        en="Ignore the cache and recompute all hashes",
        tw="忽略快取，強制重算全部雜湊",
        hk="忽略快取，強制重算全部雜湊",
    )
    _register(
        "更新哈希表并显示计划，但不写目标文件、不删除",
        en="Update hash tables and show the plan, without writing destination files or deleting anything",
        tw="更新雜湊表並顯示計畫，但不寫入目標檔案、不刪除",
        hk="更新雜湊表並顯示計劃，但不寫入目標檔案、不刪除",
    )
    _register(
        "启用镜像删除（需确认）",
        en="Enable mirror deletion (requires confirmation)",
        tw="啟用鏡像刪除（需確認）",
        hk="啟用鏡像刪除（需確認）",
    )
    _register(
        "与 --delete 连用，允许处理可完整移除的类型冲突障碍",
        en="Use with --delete to allow handling fully removable type-conflict obstacles",
        tw="與 --delete 連用，允許處理可完整移除的類型衝突障礙",
        hk="與 --delete 連用，允許處理可完整移除的類型衝突障礙",
    )
    _register(
        "与 --delete --force 连用，直接删除冲突项而不保留隔离副本",
        en="Use with --delete --force to delete conflict items directly without keeping a quarantine copy",
        tw="與 --delete --force 連用，直接刪除衝突項目而不保留隔離副本",
        hk="與 --delete --force 連用，直接刪除衝突項目而不保留隔離副本",
    )
    _register(
        "--no-quarantine 需要与 --delete --force 一起使用。",
        en="--no-quarantine requires --delete and --force.",
        tw="--no-quarantine 需要與 --delete --force 一起使用。",
        hk="--no-quarantine 需要與 --delete --force 一起使用。",
    )
    _register(
        "跳过删除交互确认",
        en="Skip interactive deletion confirmation",
        tw="略過刪除互動確認",
        hk="略過刪除互動確認",
    )
    _register(
        "丢弃旧传输进度从头开始",
        en="Discard old transfer progress and start over",
        tw="捨棄舊傳輸進度並從頭開始",
        hk="捨棄舊傳輸進度並從頭開始",
    )
    _register("并行上限", en="Maximum concurrency", tw="並行上限", hk="並行上限")
    _register(
        "单文件失败后的自动重试次数（默认 3）",
        en="Automatic retries after a per-file failure (default 3)",
        tw="單一檔案失敗後的自動重試次數（預設 3）",
        hk="單一檔案失敗後的自動重試次數（預設 3）",
    )
    _register(
        "只更新一端的指定角色哈希表",
        en="Update only one endpoint's hash table for the given role",
        tw="只更新一端的指定角色雜湊表",
        hk="只更新一端的指定角色雜湊表",
    )
    _register(
        "扫描一个根目录并原子写入 .qfs/hashes-src.sqlite3 或 hashes-dst.sqlite3。",
        en="Scan one root directory and atomically write .qfs/hashes-src.sqlite3 or hashes-dst.sqlite3.",
        tw="掃描一個根目錄並原子寫入 .qfs/hashes-src.sqlite3 或 hashes-dst.sqlite3。",
        hk="掃描一個根目錄並原子寫入 .qfs/hashes-src.sqlite3 或 hashes-dst.sqlite3。",
    )
    _register("目录根路径", en="Root directory path", tw="目錄根路徑", hk="目錄根路徑")
    _register(
        "哈希表角色：src 或 dst",
        en="Hash table role: src or dst",
        tw="雜湊表角色：src 或 dst",
        hk="雜湊表角色：src 或 dst",
    )
    _register(
        "忽略缓存，强制重算",
        en="Ignore the cache and recompute",
        tw="忽略快取，強制重算",
        hk="忽略快取，強制重算",
    )
    _register(
        "只读已有哈希表并显示计划",
        en="Read existing hash tables and show the plan only",
        tw="唯讀現有雜湊表並顯示計畫",
        hk="唯讀現有雜湊表並顯示計劃",
    )
    _register(
        "不扫描、不计算哈希、不写文件；要求两端表使用相同排除规则。",
        en="Does not scan, hash, or write files; both tables must use the same exclusion rules.",
        tw="不掃描、不計算雜湊、不寫入檔案；要求兩端表使用相同排除規則。",
        hk="不掃描、不計算雜湊、不寫入檔案；要求兩端表使用相同排除規則。",
    )
    _register("源目录", en="Source directory", tw="來源目錄", hk="來源目錄")
    _register(
        "在计划中包含多余项删除",
        en="Include deletion of extra items in the plan",
        tw="在計畫中包含多餘項目刪除",
        hk="在計劃中包含多餘項目刪除",
    )
    _register(
        "正在建立 {role} 哈希表：{root}",
        en="Building {role} hash table: {root}",
        tw="正在建立 {role} 雜湊表：{root}",
        hk="正在建立 {role} 雜湊表：{root}",
    )
    _register(
        "完成：{count} 个条目，复用 {hits}，重算 {hashed} 个文件。",
        en="Done: {count} entries, {hits} reused, {hashed} files rehashed.",
        tw="完成：{count} 個項目，重用 {hits}，重算 {hashed} 個檔案。",
        hk="完成：{count} 個項目，重用 {hits}，重算 {hashed} 個檔案。",
    )
    _register(
        "警告：另有 {count} 条记录未显示。",
        en="Warning: {count} more records not shown.",
        tw="警告：另有 {count} 條記錄未顯示。",
        hk="警告：另有 {count} 條記錄未顯示。",
    )
    _register(
        "请先运行：qfs hash {root} --role {role}",
        en="Run this first: qfs hash {root} --role {role}",
        tw="請先執行：qfs hash {root} --role {role}",
        hk="請先執行：qfs hash {root} --role {role}",
    )
    _register(
        "存在路径类型冲突；完整同步会在写入前中止。",
        en="Path type conflicts exist; a full sync will stop before writing.",
        tw="存在路徑類型衝突；完整同步會在寫入前中止。",
        hk="存在路徑類型衝突；完整同步會在寫入前中止。",
    )
    _register("未知命令：{command}", en="Unknown command: {command}", tw="未知命令：{command}", hk="未知命令：{command}")
    _register("错误：{message}", en="Error: {message}", tw="錯誤：{message}", hk="錯誤：{message}")
    _register("错误：已中断。", en="Error: interrupted.", tw="錯誤：已中斷。", hk="錯誤：已中斷。")
    _register(
        "警告：不支持的语言“{value}”，已回退到自动模式。",
        en='Warning: unsupported language "{value}"; falling back to auto mode.',
        tw="警告：不支援的語言「{value}」，已回退至自動模式。",
        hk="警告：不支援的語言「{value}」，已回退至自動模式。",
    )

    # ---- localised argparse built-ins ---------------------------------
    _register(
        "缺少必需的参数：{names}",
        en="the following arguments are required: {names}",
        tw="缺少必要的參數：{names}",
        hk="缺少必要的參數：{names}",
    )
    _register(
        "无法识别的参数：{names}",
        en="unrecognized arguments: {names}",
        tw="無法識別的參數：{names}",
        hk="無法識別的參數：{names}",
    )
    _register(
        "参数 {name} 需要一个值",
        en="argument {name}: expected one argument",
        tw="參數 {name} 需要一個值",
        hk="參數 {name} 需要一個值",
    )
    _register(
        "参数 {name} 的取值无效：{value}（可选：{choices}）",
        en="argument {name}: invalid choice: {value} (choose from {choices})",
        tw="參數 {name} 的值無效：{value}（可選：{choices}）",
        hk="參數 {name} 的值無效：{value}（可選：{choices}）",
    )
    _register(
        "参数 {name}：{message}",
        en="argument {name}: {message}",
        tw="參數 {name}：{message}",
        hk="參數 {name}：{message}",
    )

    # ---- wizard --------------------------------------------------------
    _register(
        "--resume 与 --new 不能同时使用。",
        en="--resume and --new cannot be used together.",
        tw="--resume 與 --new 不能同時使用。",
        hk="--resume 與 --new 不能同時使用。",
    )
    _register("qfs 同步向导", en="qfs Sync Wizard", tw="qfs 同步精靈", hk="qfs 同步精靈")
    _register("qfs 向导", en="qfs Wizard", tw="qfs 精靈", hk="qfs 精靈")
    _register(
        "交互式向导模式，逐步完成同步",
        en="Interactive wizard that guides you through sync step by step",
        tw="互動式精靈模式，逐步完成同步",
        hk="互動式精靈模式，逐步完成同步",
    )
    _register(
        "交互式同步向导",
        en="Interactive Sync Wizard",
        tw="互動式同步精靈",
        hk="互動式同步精靈",
    )
    _register(
        "通过 Textual 交互界面逐步完成路径设置、计划预览与同步；支持多会话保存、暂停退出与恢复。",
        en="Step through path setup, plan preview, and sync in a Textual interface; supports multiple saved sessions, pause/exit, and resume.",
        tw="透過 Textual 互動介面逐步完成路徑設定、計畫預覽與同步；支援多會話儲存、暫停退出與恢復。",
        hk="透過 Textual 互動介面逐步完成路徑設定、計劃預覽與同步；支援多會話儲存、暫停退出與恢復。",
    )
    _register(
        "恢复会话：省略名称时恢复最近未完成的会话",
        en="Resume a session; omit the name to resume the most recent unfinished session",
        tw="恢復會話：省略名稱時恢復最近未完成的會話",
        hk="恢復會話：省略名稱時恢復最近未完成的會話",
    )
    _register(
        "忽略未完成会话，直接新建向导会话",
        en="Ignore unfinished sessions and start a new wizard session",
        tw="忽略未完成的會話，直接新建精靈會話",
        hk="忽略未完成的會話，直接新建精靈會話",
    )
    _register(
        "是否进入向导模式？[y/N] ",
        en="Enter wizard mode? [y/N] ",
        tw="是否進入精靈模式？[y/N] ",
        hk="是否進入精靈模式？[y/N] ",
    )
    _register(
        "向导模式需要交互式终端（标准输入和输出均为 TTY）。",
        en="Wizard mode requires an interactive terminal (both stdin and stdout must be TTYs).",
        tw="精靈模式需要互動式終端機（標準輸入與輸出均為 TTY）。",
        hk="精靈模式需要互動式終端機（標準輸入與輸出均為 TTY）。",
    )
    _register(
        "终端尺寸过小：向导需要至少 {min_cols}×{min_rows}（宽×高），当前为 {cols}×{rows}。请放大终端后重试。",
        en="Terminal is too small: the wizard requires at least {min_cols}×{min_rows} (columns×rows); current size is {cols}×{rows}. Enlarge the terminal and try again.",
        tw="終端機尺寸過小：精靈需要至少 {min_cols}×{min_rows}（寬×高），目前為 {cols}×{rows}。請放大終端機後重試。",
        hk="終端機尺寸過小：精靈需要至少 {min_cols}×{min_rows}（寬×高），目前為 {cols}×{rows}。請放大終端機後重試。",
    )
    _register(
        "终端尺寸过小",
        en="Terminal is too small",
        tw="終端機尺寸過小",
        hk="終端機尺寸過小",
    )
    _register(
        "请在放大终端后继续；向导会自动恢复当前页面。会话已静默保存，也可按 Ctrl+E 暂停并退出。",
        en="Continue after enlarging the terminal; the wizard will restore the current page automatically. The session has been saved; Ctrl+E pauses and exits.",
        tw="請在放大終端機後繼續；精靈會自動恢復目前頁面。會話已靜默儲存，也可按 Ctrl+E 暫停並退出。",
        hk="請在放大終端機後繼續；精靈會自動恢復目前頁面。會話已靜默儲存，也可按 Ctrl+E 暫停並退出。",
    )
    _register(
        "选择界面语言",
        en="Choose interface language",
        tw="選擇介面語言",
        hk="選擇介面語言",
    )
    _register(
        "本次向导将使用所选语言；默认选中自动检测到的语言。",
        en="This wizard run uses the chosen language; the auto-detected language is selected by default.",
        tw="本次精靈將使用所選語言；預設選取自動偵測到的語言。",
        hk="本次精靈將使用所選語言；預設選取自動偵測到的語言。",
    )
    _register(
        "当前自动检测：{language}",
        en="Auto-detected: {language}",
        tw="目前自動偵測：{language}",
        hk="目前自動偵測：{language}",
    )
    _register(
        "提示：按 Enter 确认当前聚焦的语言，按 Esc 退出向导。",
        en="Tip: press Enter to confirm the focused language, Esc to exit the wizard.",
        tw="提示：按 Enter 確認目前聚焦的語言，按 Esc 退出精靈。",
        hk="提示：按 Enter 確認目前聚焦的語言，按 Esc 退出精靈。",
    )
    _register(
        "qfs 同步向导",
        en="qfs Sync Wizard",
        tw="qfs 同步精靈",
        hk="qfs 同步精靈",
    )
    _register(
        "通过交互界面完成路径设置、预览与同步。",
        en="Set up paths, preview, and sync through an interactive interface.",
        tw="透過互動介面完成路徑設定、預覽與同步。",
        hk="透過互動介面完成路徑設定、預覽與同步。",
    )
    _register("退出", en="Exit", tw="結束", hk="結束")
    _register("退出向导", en="Exit wizard", tw="結束精靈", hk="結束精靈")
    _register(
        "发现未完成的会话",
        en="Unfinished session found",
        tw="發現未完成的會話",
        hk="發現未完成的會話",
    )
    _register(
        "是否恢复上次会话？",
        en="Resume the last session?",
        tw="是否恢復上次會話？",
        hk="是否恢復上次會話？",
    )
    _register("恢复上次会话", en="Resume last session", tw="恢復上次會話", hk="恢復上次會話")
    _register("新建会话", en="New session", tw="新建會話", hk="新建會話")
    _register("管理会话", en="Manage sessions", tw="管理會話", hk="管理會話")
    _register("会话名称：", en="Session name: ", tw="會話名稱：", hk="會話名稱：")
    _register("重命名", en="Rename", tw="重新命名", hk="重新命名")
    _register("重命名会话", en="Rename session", tw="重新命名會話", hk="重新命名會話")
    _register(
        "输入新的会话名称",
        en="Enter a new session name",
        tw="輸入新的會話名稱",
        hk="輸入新的會話名稱",
    )
    _register("保存名称", en="Save name", tw="儲存名稱", hk="儲存名稱")
    _register(
        "会话已重命名为“{name}”。",
        en="Session renamed to “{name}”.",
        tw="會話已重新命名為「{name}」。",
        hk="會話已重新命名為「{name}」。",
    )
    _register("状态：", en="Status: ", tw="狀態：", hk="狀態：")
    _register("阶段：", en="Stage: ", tw="階段：", hk="階段：")
    _register("模式：", en="Mode: ", tw="模式：", hk="模式：")
    _register("最后修改：", en="Last modified: ", tw="最後修改：", hk="最後修改：")
    _register("源目录：", en="Source: ", tw="來源目錄：", hk="來源目錄：")
    _register("目标目录：", en="Destination: ", tw="目標目錄：", hk="目標目錄：")
    _register("（未设置）", en="(not set)", tw="（未設定）", hk="（未設定）")
    _register(
        "没有未完成的会话。",
        en="No unfinished sessions.",
        tw="沒有未完成的會話。",
        hk="沒有未完成的會話。",
    )
    _register(
        "新建向导会话",
        en="New wizard session",
        tw="新建精靈會話",
        hk="新建精靈會話",
    )
    _register(
        "请选择向导模式并输入会话名称。",
        en="Choose a wizard mode and enter a session name.",
        tw="請選擇精靈模式並輸入會話名稱。",
        hk="請選擇精靈模式並輸入會話名稱。",
    )
    _register("会话名称", en="Session name", tw="會話名稱", hk="會話名稱")
    _register("向导模式", en="Wizard mode", tw="精靈模式", hk="精靈模式")
    _register("简易模式", en="Simple mode", tw="簡易模式", hk="簡易模式")
    _register("高级模式", en="Advanced mode", tw="進階模式", hk="進階模式")
    _register(
        "简易模式（仅路径）",
        en="Simple mode (paths only)",
        tw="簡易模式（僅路徑）",
        hk="簡易模式（僅路徑）",
    )
    _register(
        "高级模式（全部选项）",
        en="Advanced mode (all options)",
        tw="進階模式（全部選項）",
        hk="進階模式（全部選項）",
    )
    _register(
        "简易模式只需填写源/目标路径；高级模式额外提供排除规则、镜像删除、重算、并行/重试、干跑等全部 sync 选项。",
        en="Simple mode only asks for source and destination paths; Advanced mode additionally provides excludes, mirror deletion, rehash, concurrency/retries, dry run, and all other sync options.",
        tw="簡易模式只需填寫來源／目標路徑；進階模式額外提供排除規則、鏡像刪除、重算、並行／重試、預演等全部 sync 選項。",
        hk="簡易模式只需填寫來源／目標路徑；進階模式額外提供排除規則、鏡像刪除、重算、並行／重試、預演等全部 sync 選項。",
    )
    _register(
        "会话名称不能为空。",
        en="Session name cannot be empty.",
        tw="會話名稱不能為空。",
        hk="會話名稱不能為空。",
    )
    _register(
        "会话名称不能超过 {max} 个字符。",
        en="Session name cannot exceed {max} characters.",
        tw="會話名稱不能超過 {max} 個字元。",
        hk="會話名稱不能超過 {max} 個字元。",
    )
    _register(
        '会话名称包含不允许的字符（不能含 \\ / : * ? " < > | 或控制字符）。',
        en='Session name contains disallowed characters (must not contain \\ / : * ? " < > | or control characters).',
        tw='會話名稱包含不允許的字元（不能含 \\ / : * ? " < > | 或控制字元）。',
        hk='會話名稱包含不允許的字元（不能含 \\ / : * ? " < > | 或控制字元）。',
    )
    _register(
        "已存在同名会话：{name}",
        en="A session with this name already exists: {name}",
        tw="已存在同名會話：{name}",
        hk="已存在同名會話：{name}",
    )
    _register("返回", en="Back", tw="返回", hk="返回")
    _register("创建并继续", en="Create and continue", tw="建立並繼續", hk="建立並繼續")
    _register(
        "向导配置 — {name}",
        en="Wizard configuration — {name}",
        tw="精靈設定 — {name}",
        hk="精靈設定 — {name}",
    )
    _register("模式：", en="Mode: ", tw="模式：", hk="模式：")
    _register("源目录", en="Source directory", tw="來源目錄", hk="來源目錄")
    _register("目标目录", en="Destination directory", tw="目標目錄", hk="目標目錄")
    _register("浏览…", en="Browse...", tw="瀏覽……", hk="瀏覽……")
    _register(
        "源目录路径（必填，必须已存在）",
        en="Source directory path (required; must exist)",
        tw="來源目錄路徑（必填，必須已存在）",
        hk="來源目錄路徑（必填，必須已存在）",
    )
    _register(
        "目标目录路径（必填，不存在时可创建）",
        en="Destination directory path (required; created if missing)",
        tw="目標目錄路徑（必填，不存在時可建立）",
        hk="目標目錄路徑（必填，不存在時可建立）",
    )
    _register(
        "排除规则（Git 风格，每行一条）",
        en="Exclude rules (Git style, one per line)",
        tw="排除規則（Git 風格，每行一條）",
        hk="排除規則（Git 風格，每行一條）",
    )
    _register(
        "例如：*.tmp、build/、!build/keep.txt",
        en="e.g. *.tmp, build/, !build/keep.txt",
        tw="例如：*.tmp、build/、!build/keep.txt",
        hk="例如：*.tmp、build/、!build/keep.txt",
    )
    _register("同步选项", en="Sync options", tw="同步選項", hk="同步選項")
    _register(
        "镜像删除目标端多余项（--delete）",
        en="Mirror-delete extra destination items (--delete)",
        tw="鏡像刪除目標端多餘項目（--delete）",
        hk="鏡像刪除目標端多餘項目（--delete）",
    )
    _register(
        "允许处理类型冲突障碍（--force，需先启用 --delete）",
        en="Allow handling type-conflict obstacles (--force; requires --delete)",
        tw="允許處理類型衝突障礙（--force，需先啟用 --delete）",
        hk="允許處理類型衝突障礙（--force，需先啟用 --delete）",
    )
    _register(
        "不隔离冲突项：直接删除且不可恢复（--no-quarantine，需 --delete 与 --force）",
        en="Do not quarantine conflicts: delete directly and unrecoverably (--no-quarantine; requires --delete and --force)",
        tw="不隔離衝突項目：直接刪除且無法復原（--no-quarantine，需 --delete 與 --force）",
        hk="不隔離衝突項目：直接刪除且無法復原（--no-quarantine，需 --delete 與 --force）",
    )
    _register(
        "忽略缓存，强制重算全部哈希（--rehash）",
        en="Ignore the cache and recompute all hashes (--rehash)",
        tw="忽略快取，強制重算全部雜湊（--rehash）",
        hk="忽略快取，強制重算全部雜湊（--rehash）",
    )
    _register(
        "丢弃旧传输进度，从头开始（--no-resume）",
        en="Discard old transfer progress and start over (--no-resume)",
        tw="捨棄舊傳輸進度，從頭開始（--no-resume）",
        hk="捨棄舊傳輸進度，從頭開始（--no-resume）",
    )
    _register(
        "干跑：只生成哈希与预览，不写入目标（--dry-run）",
        en="Dry run: build hashes and preview only, no destination writes (--dry-run)",
        tw="預演：只產生雜湊與預覽，不寫入目標（--dry-run）",
        hk="預演：只產生雜湊與預覽，不寫入目標（--dry-run）",
    )
    _register(
        "跳过删除确认（--yes；仅命令行生效，向导仍会确认）",
        en="Skip deletion confirmation (--yes; CLI only, the wizard still confirms)",
        tw="略過刪除確認（--yes；僅命令列生效，嚮導仍會確認）",
        hk="略過刪除確認（--yes；僅命令列生效，嚮導仍會確認）",
    )
    _register("并行上限：", en="Parallel limit: ", tw="並行上限：", hk="並行上限：")
    _register("留空=自动", en="Blank = auto", tw="留空＝自動", hk="留空＝自動")
    _register("重试次数：", en="Retries: ", tw="重試次數：", hk="重試次數：")
    _register(
        "提示：Enter/点击“生成计划”开始校验并重算哈希与计划；Ctrl+E 暂停并退出；Esc 返回会话列表。",
        en="Tip: press Enter or click “Generate plan” to validate and rebuild hashes/plan; Ctrl+E pauses and exits; Esc returns to the session list.",
        tw="提示：按 Enter 或點選「產生計畫」開始驗證並重新計算雜湊與計畫；Ctrl+E 暫停並退出；Esc 返回會話清單。",
        hk="提示：按 Enter 或點擊「產生計劃」開始驗證並重新計算雜湊與計劃；Ctrl+E 暫停並退出；Esc 返回會話列表。",
    )
    _register("会话列表", en="Sessions", tw="會話清單", hk="會話列表")
    _register("暂停并退出", en="Pause and exit", tw="暫停並退出", hk="暫停並退出")
    _register("生成计划", en="Generate plan", tw="產生計畫", hk="產生計劃")
    _register(
        "--force 只能与 --delete 一起使用。",
        en="--force can only be used with --delete.",
        tw="--force 只能與 --delete 一起使用。",
        hk="--force 只能與 --delete 一起使用。",
    )
    _register(
        "并行上限必须是正整数，或留空表示自动。",
        en="Parallel limit must be a positive integer, or blank for automatic.",
        tw="並行上限必須是正整數，或留空表示自動。",
        hk="並行上限必須是正整數，或留空表示自動。",
    )
    _register(
        "重试次数必须是非负整数。",
        en="Retries must be a non-negative integer.",
        tw="重試次數必須是非負整數。",
        hk="重試次數必須是非負整數。",
    )
    _register("请填写源目录路径。", en="Enter the source directory path.", tw="請填寫來源目錄路徑。", hk="請填寫來源目錄路徑。")
    _register("请填写目标目录路径。", en="Enter the destination directory path.", tw="請填寫目標目錄路徑。", hk="請填寫目標目錄路徑。")
    _register(
        "目标目录不存在：{path}\n是否自动创建该目录并继续？",
        en="Destination directory does not exist: {path}\nCreate it automatically and continue?",
        tw="目標目錄不存在：{path}\n是否自動建立該目錄並繼續？",
        hk="目標目錄不存在：{path}\n是否自動建立該目錄並繼續？",
    )
    _register(
        "创建目标目录",
        en="Create destination directory",
        tw="建立目標目錄",
        hk="建立目標目錄",
    )
    _register("取消", en="Cancel", tw="取消", hk="取消")
    _register(
        "选择源目录",
        en="Choose source directory",
        tw="選擇來源目錄",
        hk="選擇來源目錄",
    )
    _register(
        "选择目标目录",
        en="Choose destination directory",
        tw="選擇目標目錄",
        hk="選擇目標目錄",
    )
    _register(
        "输入目录路径后按 Enter 或点击“转到”",
        en="Enter a directory path and press Enter or click “Go”",
        tw="輸入目錄路徑後按 Enter 或點選「前往」",
        hk="輸入目錄路徑後按 Enter 或點擊「前往」",
    )
    _register("转到", en="Go", tw="前往", hk="前往")
    _register("上一级", en="Up one level", tw="上一層", hk="上一層")
    _register(
        "在目录树中单击目录可展开并选中；点击“选择当前目录”确认。可输入不存在的目标路径后直接确认，向导会询问是否创建。",
        en="Click a directory in the tree to expand and select it; click “Use this directory” to confirm. A non-existent destination path can also be confirmed directly; the wizard will ask whether to create it.",
        tw="在目錄樹中單擊目錄可展開並選取；點選「選擇目前目錄」確認。可輸入不存在的目標路徑後直接確認，精靈會詢問是否建立。",
        hk="在目錄樹中點擊目錄可展開並選取；點擊「選擇目前目錄」確認。可輸入不存在的目標路徑後直接確認，精靈會詢問是否建立。",
    )
    _register(
        "选择当前目录",
        en="Use this directory",
        tw="選擇目前目錄",
        hk="選擇目前目錄",
    )
    _register(
        "请输入目录路径。",
        en="Enter a directory path.",
        tw="請輸入目錄路徑。",
        hk="請輸入目錄路徑。",
    )
    _register(
        "目录不存在或不是目录：{path}",
        en="Directory does not exist or is not a directory: {path}",
        tw="目錄不存在或不是目錄：{path}",
        hk="目錄不存在或不是目錄：{path}",
    )
    _register(
        "路径已存在但不是目录：{path}",
        en="Path exists but is not a directory: {path}",
        tw="路徑已存在但不是目錄：{path}",
        hk="路徑已存在但不是目錄：{path}",
    )
    _register(
        "正在计算哈希与计划 — {name}",
        en="Computing hashes and plan — {name}",
        tw="正在計算雜湊與計畫 — {name}",
        hk="正在計算雜湊與計劃 — {name}",
    )
    _register("准备扫描目录…", en="Preparing to scan directories...", tw="準備掃描目錄……", hk="準備掃描目錄……")
    _register("等待开始…", en="Waiting to start...", tw="等待開始……", hk="等待開始……")
    _register("扫描目录…", en="Scanning directory...", tw="掃描目錄……", hk="掃描目錄……")
    _register(
        "哈希在任务边界停止；会话已保存，可稍后恢复。",
        en="Hashing stops at a task boundary; the session is saved and can be resumed later.",
        tw="雜湊會在任務邊界停止；會話已儲存，可稍後恢復。",
        hk="雜湊會在任務邊界停止；會話已儲存，可稍後恢復。",
    )
    _register(
        "临时退出（Ctrl+X）",
        en="Temporary exit (Ctrl+X)",
        tw="暫時退出（Ctrl+X）",
        hk="暫時退出（Ctrl+X）",
    )
    _register("哈希表", en="Hash table", tw="雜湊表", hk="雜湊表")
    _register(
        "正在扫描目录并建立哈希表…（{label}）",
        en="Scanning directories and building hash table... ({label})",
        tw="正在掃描目錄並建立雜湊表……（{label}）",
        hk="正在掃描目錄並建立雜湊表……（{label}）",
    )
    _register(
        "正在暂停哈希计算，等待当前任务停止…",
        en="Pausing hashing; waiting for the current task to stop...",
        tw="正在暫停雜湊計算，等待目前任務停止……",
        hk="正在暫停雜湊計算，等待目前任務停止……",
    )
    _register("已取消", en="Cancelled", tw="已取消", hk="已取消")
    _register("无法生成同步计划", en="Cannot build sync plan", tw="無法產生同步計畫", hk="無法產生同步計劃")
    _register(
        "同步计划预览 — {name}",
        en="Sync plan preview — {name}",
        tw="同步計畫預覽 — {name}",
        hk="同步計劃預覽 — {name}",
    )
    _register(
        "↑/↓ 或 PageUp/PageDown 滚动计划；确认无误后点击“开始执行”；返回修改可调整配置，Ctrl+E 暂停并退出。",
        en="Scroll the plan with ↑/↓ or PageUp/PageDown; click “Start sync” when it looks right. Choose Edit settings to change options; Ctrl+E pauses and exits.",
        tw="↑/↓ 或 PageUp/PageDown 捲動計畫；確認無誤後點選「開始執行」；返回修改可調整設定，Ctrl+E 暫停並退出。",
        hk="↑/↓ 或 PageUp/PageDown 滾動計劃；確認無誤後點擊「開始執行」；返回修改可調整設定，Ctrl+E 暫停並退出。",
    )
    _register("返回修改", en="Edit settings", tw="返回修改", hk="返回修改")
    _register("开始执行", en="Start sync", tw="開始執行", hk="開始執行")
    _register(
        "确认执行破坏性操作",
        en="Confirm destructive operation",
        tw="確認執行破壞性操作",
        hk="確認執行破壞性操作",
    )
    _register(
        "确认并执行",
        en="Confirm and run",
        tw="確認並執行",
        hk="確認並執行",
    )
    _register(
        "确认开始执行",
        en="Confirm start",
        tw="確認開始執行",
        hk="確認開始執行",
    )
    _register(
        "本次计划包含破坏性操作：",
        en="This plan includes destructive operations:",
        tw="本計畫包含破壞性操作：",
        hk="本計劃包含破壞性操作：",
    )
    _register(
        "覆盖目标端已有文件：{count} 个（{size}）",
        en="Overwrite existing destination files: {count} ({size})",
        tw="覆蓋目標端已有檔案：{count} 個（{size}）",
        hk="覆寫目標端已有檔案：{count} 個（{size}）",
    )
    _register(
        "删除目标端多余项：{files} 个文件、{dirs} 个目录",
        en="Delete extra destination items: {files} files, {dirs} directories",
        tw="刪除目標端多餘項目：{files} 個檔案、{dirs} 個目錄",
        hk="刪除目標端多餘項目：{files} 個檔案、{dirs} 個目錄",
    )
    _register(
        "隔离类型冲突障碍：{count} 个",
        en="Quarantine type-conflict obstacles: {count}",
        tw="隔離類型衝突障礙：{count} 個",
        hk="隔離類型衝突障礙：{count} 個",
    )
    _register(
        "直接删除类型冲突项：{count} 个（不隔离，无隔离副本）",
        en="Directly delete type-conflict items: {count} (no quarantine, no quarantine copy)",
        tw="直接刪除類型衝突項目：{count} 個（不隔離，無隔離副本）",
        hk="直接刪除類型衝突項目：{count} 個（不隔離，無隔離副本）",
    )
    _register(
        "直接删除的冲突项不会保留隔离副本，删除后永远无法恢复。",
        en="Directly deleted conflict items do not keep a quarantine copy and cannot be recovered after deletion.",
        tw="直接刪除的衝突項目不會保留隔離副本，刪除後永遠無法復原。",
        hk="直接刪除的衝突項目不會保留隔離副本，刪除後永遠無法復原。",
    )
    _register(
        "重新生成计划后会立即开始执行；目标端多余项将被删除、冲突项将被直接删除且不保留隔离副本，被替换或删除的文件将永远无法恢复。",
        en="The plan will be regenerated and execution will start immediately; extra destination items will be deleted, conflict items will be deleted directly without a quarantine copy, and replaced or deleted files cannot be recovered.",
        tw="重新產生計畫後會立即開始執行；目標端多餘項目將被刪除、衝突項目將被直接刪除且不保留隔離副本，被替換或刪除的檔案將永遠無法復原。",
        hk="重新產生計劃後會立即開始執行；目標端多餘項目將被刪除、衝突項目將被直接刪除且不保留隔離副本，被替換或刪除的檔案將永遠無法復原。",
    )
    _register(
        "启用删除并直接删除冲突项",
        en="Enable deletion and delete conflicts directly",
        tw="啟用刪除並直接刪除衝突項目",
        hk="啟用刪除並直接刪除衝突項目",
    )
    _register(
        "警告：被替换、删除或隔离的文件将永远无法恢复。",
        en="Warning: replaced, deleted, or quarantined files cannot be recovered.",
        tw="警告：被替換、刪除或隔離的檔案將永遠無法復原。",
        hk="警告：被替換、刪除或隔離的檔案將永遠無法復原。",
    )
    _register(
        "本次计划不包含覆盖、删除或隔离操作。\n确认开始执行吗？",
        en="This plan contains no overwrite, deletion, or quarantine operations.\nStart anyway?",
        tw="本計畫不包含覆蓋、刪除或隔離操作。\n確認開始執行嗎？",
        hk="本計劃不包含覆寫、刪除或隔離操作。\n確認開始執行嗎？",
    )
    _register(
        "检测到 {count} 个路径类型冲突，需要启用镜像删除（--delete）与强制隔离（--force）才能继续。",
        en="Detected {count} path type conflicts; mirror deletion (--delete) and forced quarantine (--force) are required to continue.",
        tw="偵測到 {count} 個路徑類型衝突，需要啟用鏡像刪除（--delete）與強制隔離（--force）才能繼續。",
        hk="偵測到 {count} 個路徑類型衝突，需要啟用鏡像刪除（--delete）與強制隔離（--force）才能繼續。",
    )
    _register(
        "确认后将自动启用这两个选项。",
        en="Confirming will enable both options automatically.",
        tw="確認後將自動啟用這兩個選項。",
        hk="確認後將自動啟用這兩個選項。",
    )
    _register(
        "确认后将切换到高级模式，并自动启用这两个选项。",
        en="Confirming will switch to advanced mode and enable both options automatically.",
        tw="確認後將切換到進階模式，並自動啟用這兩個選項。",
        hk="確認後將切換到進階模式，並自動啟用這兩個選項。",
    )
    _register(
        "重新生成计划后会立即开始执行；目标端多余项将被删除、冲突障碍将被隔离，被替换、删除或隔离的文件将永远无法恢复。",
        en="The plan will be regenerated and execution will start immediately; extra destination items will be deleted, conflict obstacles will be quarantined, and replaced, deleted, or quarantined files cannot be recovered.",
        tw="重新產生計畫後會立即開始執行；目標端多餘項目將被刪除、衝突障礙將被隔離，被替換、刪除或隔離的檔案將永遠無法復原。",
        hk="重新產生計劃後會立即開始執行；目標端多餘項目將被刪除、衝突障礙將被隔離，被替換、刪除或隔離的檔案將永遠無法復原。",
    )
    _register(
        "启用删除与强制隔离并执行",
        en="Enable deletion and forced quarantine, then run",
        tw="啟用刪除與強制隔離並執行",
        hk="啟用刪除與強制隔離並執行",
    )
    _register(
        "启用并执行",
        en="Enable and run",
        tw="啟用並執行",
        hk="啟用並執行",
    )
    _register(
        "已自动启用镜像删除与强制隔离，但仍无法执行；请返回修改配置处理冲突或障碍。",
        en="Mirror deletion and forced quarantine were enabled automatically, but execution is still blocked; go back and adjust the configuration.",
        tw="已自動啟用鏡像刪除與強制隔離，但仍無法執行；請返回修改設定處理衝突或障礙。",
        hk="已自動啟用鏡像刪除與強制隔離，但仍無法執行；請返回修改設定處理衝突或障礙。",
    )
    _register(
        "无法执行计划",
        en="Cannot run plan",
        tw="無法執行計畫",
        hk="無法執行計劃",
    )
    _register(
        "当前计划仍无法执行：{reason}\n请返回修改配置或先处理目标端障碍后再试。",
        en="The plan still cannot run: {reason}\nGo back and modify settings or resolve destination obstacles first.",
        tw="目前計畫仍無法執行：{reason}\n請返回修改設定或先處理目標端障礙後再試。",
        hk="目前計劃仍無法執行：{reason}\n請返回修改設定或先處理目標端障礙後再試。",
    )
    _register("关闭", en="Close", tw="關閉", hk="關閉")
    _register("确认删除", en="Confirm deletion", tw="確認刪除", hk="確認刪除")
    _register(
        "确认删除并执行",
        en="Delete and run",
        tw="確認刪除並執行",
        hk="確認刪除並執行",
    )
    _register(
        "干跑结束：未写入目标文件，未执行删除或隔离。",
        en="Dry run complete: no destination files were written, and no deletions or quarantines were performed.",
        tw="預演結束：未寫入目標檔案，未執行刪除或隔離。",
        hk="預演結束：未寫入目標檔案，未執行刪除或隔離。",
    )
    _register("正在准备传输…", en="Preparing transfer...", tw="正在準備傳輸……", hk="正在準備傳輸……")
    _register(
        "正在准备传输并创建目录…",
        en="Preparing transfer and creating directories...",
        tw="正在準備傳輸並建立目錄……",
        hk="正在準備傳輸並建立目錄……",
    )
    _register(
        "正在临时退出，等待当前块结束并保存检查点…",
        en="Temporarily exiting; waiting for the current block to finish and saving checkpoints...",
        tw="正在暫時退出，等待目前區塊結束並儲存檢查點……",
        hk="正在暫時退出，等待目前區塊結束並儲存檢查點……",
    )
    _register("同步完成", en="Sync complete", tw="同步完成", hk="同步完成")
    _register("同步未完全成功", en="Sync did not complete successfully", tw="同步未完全成功", hk="同步未完全成功")
    _register("干跑结束", en="Dry run complete", tw="預演結束", hk="預演結束")
    _register("同步执行失败", en="Sync execution failed", tw="同步執行失敗", hk="同步執行失敗")
    _register("会话：", en="Session: ", tw="會話：", hk="會話：")
    _register("会话：{name}", en="Session: {name}", tw="會話：{name}", hk="會話：{name}")
    _register("传输：", en="Transferred: ", tw="傳輸：", hk="傳輸：")
    _register("删除：", en="Deleted: ", tw="刪除：", hk="刪除：")
    _register("失败：", en="Failed: ", tw="失敗：", hk="失敗：")
    _register("失败：{message}", en="Failed: {message}", tw="失敗：{message}", hk="失敗：{message}")
    _register(
        "会话已保留，可在“会话列表”中再次打开复用或删除。",
        en="The session has been kept; you can reopen and reuse it or delete it from the sessions list.",
        tw="會話已保留，可在「會話清單」中再次開啟重複使用或刪除。",
        hk="會話已保留，可在「會話列表」中再次開啟重用或刪除。",
    )
    _register(
        "会话已保存；可返回修改配置、查看会话列表或暂停并退出。",
        en="The session has been saved; return to edit settings, view the sessions list, or pause and exit.",
        tw="會話已儲存；可返回修改設定、查看會話清單或暫停並退出。",
        hk="會話已儲存；可返回修改設定、查看會話列表或暫停並退出。",
    )
    _register("会话管理", en="Session management", tw="會話管理", hk="會話管理")
    _register("搜索名称或路径（Ctrl+F）", en="Search name or path (Ctrl+F)", tw="搜尋名稱或路徑（Ctrl+F）", hk="搜尋名稱或路徑（Ctrl+F）")
    _register("搜索", en="Search", tw="搜尋", hk="搜尋")
    _register("全部状态", en="All statuses", tw="全部狀態", hk="全部狀態")
    _register("未完成", en="Unfinished", tw="未完成", hk="未完成")
    _register("失败", en="Failed", tw="失敗", hk="失敗")
    _register("已完成", en="Completed", tw="已完成", hk="已完成")
    _register("修改时间", en="Modified", tw="修改時間", hk="修改時間")
    _register("创建时间", en="Created", tw="建立時間", hk="建立時間")
    _register("名称", en="Name", tw="名稱", hk="名稱")
    _register("状态", en="Status", tw="狀態", hk="狀態")
    _register("降序 ↓", en="Descending ↓", tw="遞減 ↓", hk="遞減 ↓")
    _register("升序 ↑", en="Ascending ↑", tw="遞增 ↑", hk="遞增 ↑")
    _register("打开/复用", en="Open / reuse", tw="開啟／重複使用", hk="開啟／重用")
    _register("删除", en="Delete", tw="刪除", hk="刪除")
    _register("删除会话", en="Delete session", tw="刪除會話", hk="刪除會話")
    _register("阶段", en="Stage", tw="階段", hk="階段")
    _register(
        "源 → 目标",
        en="Source → Destination",
        tw="來源 → 目標",
        hk="來源 → 目標",
    )
    _register("进行中", en="In progress", tw="進行中", hk="進行中")
    _register("配置", en="Configure", tw="設定", hk="設定")
    _register("预览", en="Preview", tw="預覽", hk="預覽")
    _register("传输", en="Transfer", tw="傳輸", hk="傳輸")
    _register("完成", en="Done", tw="完成", hk="完成")
    _register(
        "请先选择一个会话。",
        en="Select a session first.",
        tw="請先選擇一個會話。",
        hk="請先選擇一個會話。",
    )
    _register(
        "确定删除会话“{name}”吗？\n仅删除会话记录，不会修改源目录或目标目录中的文件。",
        en='Delete session "{name}"?\nOnly the session record is removed; files in the source and destination are untouched.',
        tw="確定刪除會話「{name}」嗎？\n僅刪除會話記錄，不會修改來源目錄或目標目錄中的檔案。",
        hk="確定刪除會話「{name}」嗎？\n僅刪除會話記錄，不會修改來源目錄或目標目錄中的檔案。",
    )
    _register(
        "已暂停并退出向导；会话“{name}”已保存，可稍后恢复。",
        en='Paused and exited the wizard; session "{name}" has been saved and can be resumed later.',
        tw="已暫停並退出精靈；會話「{name}」已儲存，可稍後恢復。",
        hk="已暫停並退出精靈；會話「{name}」已儲存，可稍後恢復。",
    )
    _register("保存会话失败：{error}", en="Failed to save session: {error}", tw="儲存會話失敗：{error}", hk="儲存會話失敗：{error}")
    _register("找不到会话：{name}", en="Session not found: {name}", tw="找不到會話：{name}", hk="找不到會話：{name}")

    # ---- portable snapshots and path profiles ----
    _register(
        "源端多个路径在目标端路径规则下映射到同一位置：{first} 与 {second}",
        en="Multiple source paths map to the same destination location under the destination path rules: {first} and {second}",
        tw="來源端多個路徑在目標端路徑規則下對應到同一位置：{first} 與 {second}",
        hk="來源端多個路徑在目標端路徑規則下對應到同一位置：{first} 與 {second}",
    )
    _register(
        "目标端哈希表在目标路径规则下存在重复路径：{first} 与 {second}",
        en="The destination hash table contains duplicate paths under the destination path rules: {first} and {second}",
        tw="目標端雜湊表在目標路徑規則下存在重複路徑：{first} 與 {second}",
        hk="目標端雜湊表在目標路徑規則下存在重複路徑：{first} 與 {second}",
    )
    _register(
        "目标端路径规则下存在重复路径：{first} 与 {second}",
        en="Duplicate paths under the destination path rules: {first} and {second}",
        tw="目標端路徑規則下存在重複路徑：{first} 與 {second}",
        hk="目標端路徑規則下存在重複路徑：{first} 與 {second}",
    )
    _register(
        "不支持的路径规则：{profile}",
        en="Unsupported path profile: {profile}",
        tw="不支援的路徑規則：{profile}",
        hk="不支援的路徑規則：{profile}",
    )
    _register("可移植快照字段过长。", en="Portable snapshot field is too long.", tw="可攜式快照欄位過長。", hk="可攜式快照欄位過長。")
    _register("可移植快照条目包含负数大小。", en="Portable snapshot entry has a negative size.", tw="可攜式快照項目包含負數大小。", hk="可攜式快照項目包含負數大小。")
    _register("可移植快照文件摘要长度无效。", en="Portable snapshot file digest length is invalid.", tw="可攜式快照檔案摘要長度無效。", hk="可攜式快照檔案摘要長度無效。")
    _register(
        "可移植快照不得包含保留路径：{path}",
        en="Portable snapshot must not contain reserved path: {path}",
        tw="可攜式快照不得包含保留路徑：{path}",
        hk="可攜式快照不得包含保留路徑：{path}",
    )
    _register(
        "可移植快照文件条目不完整：{path}",
        en="Portable snapshot file entry is incomplete: {path}",
        tw="可攜式快照檔案項目不完整：{path}",
        hk="可攜式快照檔案項目不完整：{path}",
    )
    _register(
        "可移植快照非文件条目不应带有摘要：{path}",
        en="Portable snapshot non-file entry must not carry a digest: {path}",
        tw="可攜式快照非檔案項目不應帶有摘要：{path}",
        hk="可攜式快照非檔案項目不應帶有摘要：{path}",
    )
    _register("可移植快照条目类型无效：{kind}", en="Invalid portable snapshot entry kind: {kind}", tw="可攜式快照項目類型無效：{kind}", hk="可攜式快照項目類型無效：{kind}")
    _register("可移植快照角色无效：{role}", en="Invalid portable snapshot role: {role}", tw="可攜式快照角色無效：{role}", hk="可攜式快照角色無效：{role}")
    _register("可移植快照创建时间无效。", en="Portable snapshot creation time is invalid.", tw="可攜式快照建立時間無效。", hk="可攜式快照建立時間無效。")
    _register("可移植快照条目未按规定顺序排列。", en="Portable snapshot entries are not in canonical order.", tw="可攜式快照項目未依規定順序排列。", hk="可攜式快照項目未依規定順序排列。")
    _register("可移植快照排除规则格式无效。", en="Portable snapshot exclude rules format is invalid.", tw="可攜式快照排除規則格式無效。", hk="可攜式快照排除規則格式無效。")
    _register("可移植快照排除规则不是规范格式。", en="Portable snapshot exclude rules are not canonical.", tw="可攜式快照排除規則不是規範格式。", hk="可攜式快照排除規則不是規範格式。")
    _register("可移植快照排除规则校验和不匹配。", en="Portable snapshot exclude rules checksum mismatch.", tw="可攜式快照排除規則校驗和不符。", hk="可攜式快照排除規則校驗和不符。")
    _register("快照排除规则与规范格式不一致。", en="Snapshot exclude rules do not match the canonical form.", tw="快照排除規則與規範格式不一致。", hk="快照排除規則與規範格式不一致。")
    _register("快照排除规则校验和不匹配。", en="Snapshot exclude rules checksum mismatch.", tw="快照排除規則校驗和不符。", hk="快照排除規則校驗和不符。")
    _register("可移植快照超出大小限制。", en="Portable snapshot exceeds the size limit.", tw="可攜式快照超出大小限制。", hk="可攜式快照超出大小限制。")
    _register("可移植快照内容摘要不一致。", en="Portable snapshot content digest mismatch.", tw="可攜式快照內容摘要不一致。", hk="可攜式快照內容摘要不一致。")
    _register("可移植快照数据被截断。", en="Portable snapshot data is truncated.", tw="可攜式快照資料被截斷。", hk="可攜式快照資料被截斷。")
    _register("可移植快照文本编码无效。", en="Portable snapshot text encoding is invalid.", tw="可攜式快照文字編碼無效。", hk="可攜式快照文字編碼無效。")
    _register("可移植快照字段标志无效。", en="Portable snapshot field flag is invalid.", tw="可攜式快照欄位旗標無效。", hk="可攜式快照欄位旗標無效。")
    _register("可移植快照数据不完整。", en="Portable snapshot data is incomplete.", tw="可攜式快照資料不完整。", hk="可攜式快照資料不完整。")
    _register("可移植快照标识或版本无效。", en="Portable snapshot magic or version is invalid.", tw="可攜式快照標識或版本無效。", hk="可攜式快照標識或版本無效。")
    _register("可移植快照选项无效。", en="Portable snapshot flags are invalid.", tw="可攜式快照選項無效。", hk="可攜式快照選項無效。")
    _register("可移植快照长度字段不一致。", en="Portable snapshot length fields do not match.", tw="可攜式快照長度欄位不一致。", hk="可攜式快照長度欄位不一致。")
    _register("可移植快照解压失败。", en="Failed to decompress portable snapshot.", tw="可攜式快照解壓縮失敗。", hk="可攜式快照解壓縮失敗。")
    _register("可移植快照内容摘要不匹配。", en="Portable snapshot content digest does not match.", tw="可攜式快照內容摘要不符。", hk="可攜式快照內容摘要不符。")
    _register("不支持的可移植快照版本：{version}", en="Unsupported portable snapshot version: {version}", tw="不支援的可攜式快照版本：{version}", hk="不支援的可攜式快照版本：{version}")
    _register("可移植快照条目数量超出限制。", en="Portable snapshot entry count exceeds the limit.", tw="可攜式快照項目數量超出限制。", hk="可攜式快照項目數量超出限制。")
    _register("可移植快照路径过长。", en="Portable snapshot path is too long.", tw="可攜式快照路徑過長。", hk="可攜式快照路徑過長。")
    _register("可移植快照包含多余的尾部数据。", en="Portable snapshot contains trailing data.", tw="可攜式快照包含多餘的尾部資料。", hk="可攜式快照包含多餘的尾部資料。")

    # ---- remote URI, protocol, identity, pairing ----
    _register("不支持的 ALPN 协商结果。", en="Unsupported ALPN negotiation result.", tw="不支援的 ALPN 協商結果。", hk="不支援的 ALPN 協商結果。")
    _register("不支持的协议版本：{version}", en="Unsupported protocol version: {version}", tw="不支援的協定版本：{version}", hk="不支援的協定版本：{version}")
    _register("与远端建立加密连接失败（可能未配对或证书不受信任）：{error}", en="Failed to establish an encrypted connection to the remote peer (it may not be paired or its certificate may be untrusted): {error}", tw="與遠端建立加密連線失敗（可能未配對或憑證不受信任）：{error}", hk="與遠端建立加密連線失敗（可能未配對或憑證不受信任）：{error}")
    _register("与远端建立加密连接失败：{error}", en="Failed to establish an encrypted connection to the remote peer: {error}", tw="與遠端建立加密連線失敗：{error}", hk="與遠端建立加密連線失敗：{error}")
    _register("从远端接收数据失败：{error}", en="Failed to receive data from the remote peer: {error}", tw="從遠端接收資料失敗：{error}", hk="從遠端接收資料失敗：{error}")
    _register("协议帧分片大小无效。", en="Invalid protocol frame chunk size.", tw="協定影格分片大小無效。", hk="協定影格分片大小無效。")
    _register("协议帧包含不支持的标志。", en="Protocol frame contains unsupported flags.", tw="協定影格包含不支援的旗標。", hk="協定影格包含不支援的旗標。")
    _register("协议帧标志无效。", en="Invalid protocol frame flags.", tw="協定影格旗標無效。", hk="協定影格旗標無效。")
    _register("协议帧类型无效。", en="Invalid protocol frame type.", tw="協定影格類型無效。", hk="協定影格類型無效。")
    _register("协议帧载荷超过长度限制。", en="Protocol frame payload exceeds the size limit.", tw="協定影格酬載超過長度限制。", hk="協定影格酬載超過長度限制。")
    _register("协议流标识无效。", en="Invalid protocol stream identifier.", tw="協定流識別碼無效。", hk="協定流識別碼無效。")
    _register("协议消息头无法编码。", en="Failed to encode the protocol message header.", tw="協定訊息標頭無法編碼。", hk="協定訊息標頭無法編碼。")
    _register("协议消息头格式无效。", en="Invalid protocol message header format.", tw="協定訊息標頭格式無效。", hk="協定訊息標頭格式無效。")
    _register("协议消息头被截断。", en="Protocol message header is truncated.", tw="協定訊息標頭被截斷。", hk="協定訊息標頭被截斷。")
    _register("协议消息头超过长度限制。", en="Protocol message header exceeds the size limit.", tw="協定訊息標頭超過長度限制。", hk="協定訊息標頭超過長度限制。")
    _register("协议消息超过长度限制。", en="Protocol message exceeds the size limit.", tw="協定訊息超過長度限制。", hk="協定訊息超過長度限制。")
    _register("协议未完成消息流数量超过限制。", en="Too many incomplete protocol message streams.", tw="協定未完成訊息串流數量超過限制。", hk="協定未完成訊息串流數量超過限制。")
    _register("协议未完成消息总缓冲超过限制。", en="Incomplete protocol message buffers exceed the total limit.", tw="協定未完成訊息總緩衝超過限制。", hk="協定未完成訊息總緩衝超過限制。")
    _register("同一协议流上的消息类型不一致。", en="Inconsistent message types on the same protocol stream.", tw="同一協定流上的訊息類型不一致。", hk="同一協定流上的訊息類型不一致。")
    _register("向远端发送数据失败：{error}", en="Failed to send data to the remote peer: {error}", tw="向遠端傳送資料失敗：{error}", hk="向遠端傳送資料失敗：{error}")
    _register("尚未与该远端设备配对。", en="This remote device has not been paired yet.", tw="尚未與該遠端裝置配對。", hk="尚未與該遠端裝置配對。")
    _register("已存在同名设备：{name}", en="A device with the same name already exists: {name}", tw="已存在同名裝置：{name}", hk="已存在同名裝置：{name}")
    _register("找不到受信任的设备：{selector}", en="Trusted device not found: {selector}", tw="找不到受信任的裝置：{selector}", hk="找不到受信任的裝置：{selector}")
    _register("找不到已配对设备：{selector}", en="Paired device not found: {selector}", tw="找不到已配對裝置：{selector}", hk="找不到已配對裝置：{selector}")
    _register("无效的根别名：{alias}（仅允许字母、数字、点、下划线和连字符，以字母或数字开头，最长 64 个字符）", en="Invalid root alias: {alias} (letters, digits, dot, underscore and hyphen only; must start with a letter or digit; up to 64 characters)", tw="無效的根別名：{alias}（僅允許字母、數字、點、底線和連字號，以字母或數字開頭，最長 64 個字元）", hk="無效的根別名：{alias}（僅允許字母、數字、點、底線和連字號，以字母或數字開頭，最長 64 個字元）")
    _register("无效的监听地址：{address}", en="Invalid listen address: {address}", tw="無效的監聽位址：{address}", hk="無效的監聽位址：{address}")
    _register("无效的端口：{port}", en="Invalid port: {port}", tw="無效的連接埠：{port}", hk="無效的連接埠：{port}")
    _register("无效的远端 URI：{uri}", en="Invalid remote URI: {uri}", tw="無效的遠端 URI：{uri}", hk="無效的遠端 URI：{uri}")
    _register("无效的远端子路径：{path}", en="Invalid remote subpath: {path}", tw="無效的遠端子路徑：{path}", hk="無效的遠端子路徑：{path}")
    _register("无效的远端路径：{uri}", en="Invalid remote path: {uri}", tw="無效的遠端路徑：{uri}", hk="無效的遠端路徑：{uri}")
    _register("无法创建状态目录：{error}", en="Failed to create state directory: {error}", tw="無法建立狀態目錄：{error}", hk="無法建立狀態目錄：{error}")
    _register("无法检查状态目录：{error}", en="Failed to inspect state directory: {error}", tw="無法檢查狀態目錄：{error}", hk="無法檢查狀態目錄：{error}")
    _register("卷不支持持久 ACL：{path}；请将状态目录（QFS_AGENT_STATE_DIR / QFS_CLIENT_STATE_DIR）指向 NTFS 等支持持久 ACL 的卷。", en="The volume does not support persistent ACLs: {path}; point the state directory (QFS_AGENT_STATE_DIR / QFS_CLIENT_STATE_DIR) to a volume that supports persistent ACLs, such as NTFS.", tw="磁碟區不支援持續 ACL：{path}；請將狀態目錄（QFS_AGENT_STATE_DIR / QFS_CLIENT_STATE_DIR）指向 NTFS 等支援持續 ACL 的磁碟區。", hk="磁碟區不支援持續 ACL：{path}；請將狀態目錄（QFS_AGENT_STATE_DIR / QFS_CLIENT_STATE_DIR）指向 NTFS 等支援持續 ACL 的磁碟區。")
    _register("无法设置状态目录私有权限：{error}", en="Failed to restrict state directory permissions: {error}", tw="無法設定狀態目錄私有權限：{error}", hk="無法設定狀態目錄私有權限：{error}")
    _register("无法设置状态文件私有权限：{error}", en="Failed to restrict state file permissions: {error}", tw="無法設定狀態檔案私有權限：{error}", hk="無法設定狀態檔案私有權限：{error}")
    _register("状态文件不是真实普通文件：{path}", en="State file is not a real regular file: {path}", tw="狀態檔案不是真實普通檔案：{path}", hk="狀態檔案不是真實普通檔案：{path}")
    _register("无法初始化 TLS 客户端配置：{error}", en="Failed to initialize TLS client configuration: {error}", tw="無法初始化 TLS 用戶端設定：{error}", hk="無法初始化 TLS 用戶端設定：{error}")
    _register("无法初始化 TLS 服务端配置：{error}", en="Failed to initialize TLS server configuration: {error}", tw="無法初始化 TLS 伺服端設定：{error}", hk="無法初始化 TLS 伺服端設定：{error}")
    _register("无法获取远端 TLS 证书。", en="Failed to obtain the remote TLS certificate.", tw="無法取得遠端 TLS 憑證。", hk="無法取得遠端 TLS 憑證。")
    _register("无法读取状态文件：{error}", en="Failed to read state file: {error}", tw="無法讀取狀態檔案：{error}", hk="無法讀取狀態檔案：{error}")
    _register("无法连接到远端 {address}：{error}", en="Failed to connect to remote {address}: {error}", tw="無法連線到遠端 {address}：{error}", hk="無法連線到遠端 {address}：{error}")
    _register("未知的协议帧类型：{ftype}", en="Unknown protocol frame type: {ftype}", tw="未知的協定影格類型：{ftype}", hk="未知的協定影格類型：{ftype}")
    _register("状态文件格式无效：{path}", en="Invalid state file format: {path}", tw="狀態檔案格式無效：{path}", hk="狀態檔案格式無效：{path}")
    _register("状态目录不是真实目录：{path}", en="State directory is not a real directory: {path}", tw="狀態目錄不是真實目錄：{path}", hk="狀態目錄不是真實目錄：{path}")
    _register("监听地址不能为空。", en="Listen address cannot be empty.", tw="監聽位址不能為空。", hk="監聽位址不能為空。")
    _register("监听地址缺少主机名：{address}", en="Listen address is missing a host: {address}", tw="監聽位址缺少主機名稱：{address}", hk="監聽位址缺少主機名稱：{address}")
    _register("监听地址缺少端口：{address}", en="Listen address is missing a port: {address}", tw="監聽位址缺少連接埠：{address}", hk="監聽位址缺少連接埠：{address}")
    _register("等待远端响应超时。", en="Timed out waiting for the remote response.", tw="等待遠端回應逾時。", hk="等待遠端回應逾時。")
    _register("向远端发送数据超时。", en="Timed out sending data to the remote peer.", tw="向遠端傳送資料逾時。", hk="向遠端傳送資料逾時。")
    _register("缺少设备身份，请先初始化或完成配对。", en="Device identity is missing; initialize it or complete pairing first.", tw="缺少裝置身分，請先初始化或完成配對。", hk="缺少裝置身分，請先初始化或完成配對。")
    _register("设备名称不能为空。", en="Device name cannot be empty.", tw="裝置名稱不能為空。", hk="裝置名稱不能為空。")
    _register("设备名称包含无效字符。", en="Device name contains invalid characters.", tw="裝置名稱包含無效字元。", hk="裝置名稱包含無效字元。")
    _register("设备标识不唯一：{selector}，请使用更长的标识", en="Device identifier is ambiguous: {selector}; use a longer prefix", tw="裝置識別碼不唯一：{selector}，請使用更長的識別碼", hk="裝置識別碼不唯一：{selector}，請使用更長的識別碼")
    _register("设备私钥必须使用 Ed25519。", en="Device private key must use Ed25519.", tw="裝置私鑰必須使用 Ed25519。", hk="裝置私鑰必須使用 Ed25519。")
    _register("设备证书不在有效期内。", en="Device certificate is outside its validity period.", tw="裝置憑證不在有效期間內。", hk="裝置憑證不在有效期間內。")
    _register("设备证书与私钥不匹配。", en="Device certificate does not match its private key.", tw="裝置憑證與私鑰不相符。", hk="裝置憑證與私鑰不相符。")
    _register("设备证书必须使用 Ed25519 公钥。", en="Device certificate must use an Ed25519 public key.", tw="裝置憑證必須使用 Ed25519 公鑰。", hk="裝置憑證必須使用 Ed25519 公鑰。")
    _register("设备证书有效期必须是 1 到 3650 之间的整数（QFS_IDENTITY_VALIDITY_DAYS）。", en="Device certificate validity must be an integer between 1 and 3650 (QFS_IDENTITY_VALIDITY_DAYS).", tw="裝置憑證有效期必須是 1 到 3650 之間的整數（QFS_IDENTITY_VALIDITY_DAYS）。", hk="裝置憑證有效期必須是 1 到 3650 之間的整數（QFS_IDENTITY_VALIDITY_DAYS）。")
    _register("警告：设备证书即将到期（设备 {device_id}，剩余 {days} 天，到期时间 {date}）；qfs 不会自动轮换，请重新配对或更换身份。", en="Warning: device certificate expires soon (device {device_id}, {days} day(s) remaining, expires {date}); qfs does not rotate identities automatically; pair again or replace the identity.", tw="警告：裝置憑證即將到期（裝置 {device_id}，剩餘 {days} 天，到期時間 {date}）；qfs 不會自動輪換，請重新配對或更換身分。", hk="警告：裝置憑證即將到期（裝置 {device_id}，剩餘 {days} 天，到期時間 {date}）；qfs 不會自動輪換，請重新配對或更換身分。")
    _register("警告：设备证书已过期（设备 {device_id}，到期时间 {date}）；请重新配对或更换身份。", en="Warning: device certificate has expired (device {device_id}, expired {date}); pair again or replace the identity.", tw="警告：裝置憑證已過期（裝置 {device_id}，到期時間 {date}）；請重新配對或更換身分。", hk="警告：裝置憑證已過期（裝置 {device_id}，到期時間 {date}）；請重新配對或更換身分。")
    _register("警告：qfs 结构化日志已禁用（{error}）。", en="Warning: qfs structured logging has been disabled ({error}).", tw="警告：qfs 結構化日誌已停用（{error}）。", hk="警告：qfs 結構化日誌已停用（{error}）。")
    _register("设备证书无效，配对被拒绝。", en="Invalid device certificate; pairing was rejected.", tw="裝置憑證無效，配對被拒絕。", hk="裝置憑證無效，配對被拒絕。")
    _register("设备证书格式无效。", en="Invalid device certificate format.", tw="裝置憑證格式無效。", hk="裝置憑證格式無效。")
    _register("设备证书自签名校验失败。", en="Device certificate self-signature verification failed.", tw="裝置憑證自簽章驗證失敗。", hk="裝置憑證自簽章驗證失敗。")
    _register("设备身份文件不完整：证书或私钥缺失。", en="Incomplete device identity files: certificate or private key is missing.", tw="裝置身分檔案不完整：憑證或私鑰缺失。", hk="裝置身分檔案不完整：憑證或私鑰缺失。")
    _register("设备身份文件格式无效。", en="Invalid device identity file format.", tw="裝置身分檔案格式無效。", hk="裝置身分檔案格式無效。")
    _register("该协议帧类型不支持消息分片。", en="This protocol frame type does not support message fragmentation.", tw="此協定影格類型不支援訊息分片。", hk="此協定影格類型不支援訊息分片。")
    _register("该配对码已被使用，可能为重放请求。", en="This pairing code has already been used; this may be a replay.", tw="此配對碼已被使用，可能為重放請求。", hk="此配對碼已被使用，可能為重放請求。")
    _register("请指定设备标识或名称。", en="Specify a device identifier or name.", tw="請指定裝置識別碼或名稱。", hk="請指定裝置識別碼或名稱。")
    _register("远端 TLS 证书与配对响应不一致，可能遭遇中间人攻击。", en="The remote TLS certificate does not match the pairing offer; a man-in-the-middle attack is possible.", tw="遠端 TLS 憑證與配對回應不一致，可能遭遇中間人攻擊。", hk="遠端 TLS 憑證與配對回應不一致，可能遭遇中間人攻擊。")
    _register("远端 URI 不允许使用百分号编码：{uri}", en="Percent-encoding is not allowed in remote URIs: {uri}", tw="遠端 URI 不允許使用百分比編碼：{uri}", hk="遠端 URI 不允許使用百分比編碼：{uri}")
    _register("远端 URI 不允许包含查询或片段：{uri}", en="Remote URIs must not contain a query or fragment: {uri}", tw="遠端 URI 不允許包含查詢或片段：{uri}", hk="遠端 URI 不允許包含查詢或片段：{uri}")
    _register("远端 URI 不允许包含用户信息：{uri}", en="Remote URIs must not contain user information: {uri}", tw="遠端 URI 不允許包含使用者資訊：{uri}", hk="遠端 URI 不允許包含使用者資訊：{uri}")
    _register("远端 URI 主机名无效：{uri}", en="Invalid host name in remote URI: {uri}", tw="遠端 URI 主機名稱無效：{uri}", hk="遠端 URI 主機名稱無效：{uri}")
    _register("远端 URI 缺少主机名：{uri}", en="Remote URI is missing a host name: {uri}", tw="遠端 URI 缺少主機名稱：{uri}", hk="遠端 URI 缺少主機名稱：{uri}")
    _register("远端 URI 缺少根别名：{uri}", en="Remote URI is missing a root alias: {uri}", tw="遠端 URI 缺少根別名：{uri}", hk="遠端 URI 缺少根別名：{uri}")
    _register("远端协议协商失败（期望 {expected}，实际 {actual}）。", en="Remote protocol negotiation failed (expected {expected}, got {actual}).", tw="遠端協定協商失敗（預期 {expected}，實際 {actual}）。", hk="遠端協定協商失敗（預期 {expected}，實際 {actual}）。")
    _register("远端子路径不得包含保留名称：{path}", en="Remote subpath must not contain a reserved name: {path}", tw="遠端子路徑不得包含保留名稱：{path}", hk="遠端子路徑不得包含保留名稱：{path}")
    _register("远端无法保存配对信任信息。", en="The remote peer could not save pairing trust information.", tw="遠端無法儲存配對信任資訊。", hk="遠端無法儲存配對信任資訊。")
    _register("远端未提供可用的配对码。", en="The remote peer has no active pairing code.", tw="遠端未提供可用的配對碼。", hk="遠端未提供可用的配對碼。")
    _register("信任状态不可读，已拒绝访问。", en="The trust state is unreadable; access was denied.", tw="信任狀態無法讀取，已拒絕存取。", hk="信任狀態無法讀取，已拒絕存取。")
    _register("远端端口无效：{port}", en="Invalid remote port: {port}", tw="遠端連接埠無效：{port}", hk="遠端連接埠無效：{port}")
    _register("远端连接已关闭。", en="The remote connection was closed.", tw="遠端連線已關閉。", hk="遠端連線已關閉。")
    _register("远端配对确认无效，可能遭遇中间人攻击。", en="Invalid pairing confirmation from the remote peer; a man-in-the-middle attack is possible.", tw="遠端配對確認無效，可能遭遇中間人攻擊。", hk="遠端配對確認無效，可能遭遇中間人攻擊。")
    _register("配对响应格式无效。", en="Invalid pairing response format.", tw="配對回應格式無效。", hk="配對回應格式無效。")
    _register("配对失败：{code}", en="Pairing failed: {code}", tw="配對失敗：{code}", hk="配對失敗：{code}")
    _register("配对握手校验失败。", en="Pairing handshake verification failed.", tw="配對握手驗證失敗。", hk="配對握手驗證失敗。")
    _register("配对时请只提供主机与端口：{uri}", en="Supply only the host and port when pairing: {uri}", tw="配對時請只提供主機與連接埠：{uri}", hk="配對時請只提供主機與連接埠：{uri}")
    _register("配对消息字段无效：{field}", en="Invalid pairing message field: {field}", tw="配對訊息欄位無效：{field}", hk="配對訊息欄位無效：{field}")
    _register("配对消息格式无效。", en="Invalid pairing message format.", tw="配對訊息格式無效。", hk="配對訊息格式無效。")
    _register("配对消息超过长度限制。", en="Pairing message exceeds the size limit.", tw="配對訊息超過長度限制。", hk="配對訊息超過長度限制。")
    _register("配对码已过期或尝试次数过多。", en="The pairing code has expired or too many attempts were made.", tw="配對碼已過期或嘗試次數過多。", hk="配對碼已過期或嘗試次數過多。")
    _register("配对码格式无效。", en="Invalid pairing code format.", tw="配對碼格式無效。", hk="配對碼格式無效。")
    _register("配对码错误或配对认证失败。", en="Incorrect pairing code or pairing authentication failed.", tw="配對碼錯誤或配對認證失敗。", hk="配對碼錯誤或配對認證失敗。")
    _register("配对请求不可用或已失效。", en="The pairing request is unavailable or no longer valid.", tw="配對請求不可用或已失效。", hk="配對請求不可用或已失效。")
    _register("配对请求格式无效。", en="Invalid pairing request format.", tw="配對請求格式無效。", hk="配對請求格式無效。")
    _register("配对请求过于频繁，请稍后重试。", en="Too many pairing requests; please try again later.", tw="配對請求過於頻繁，請稍後重試。", hk="配對請求過於頻繁，請稍後重試。")
    _register("配对阶段收到意外的协议消息。", en="Unexpected protocol message during pairing.", tw="配對階段收到意外的協定訊息。", hk="配對階段收到意外的協定訊息。")

    # ---- agent CLI, remote preview, and remote errors ----
    _register("--use-existing-tables 与 --rehash 不能同时使用。", en="--use-existing-tables and --rehash cannot be used together.", tw="--use-existing-tables 與 --rehash 不能同時使用。", hk="--use-existing-tables 與 --rehash 不能同時使用。")
    _register("--use-existing-tables 目前仅支持远端目标。", en="--use-existing-tables currently supports only remote destinations.", tw="--use-existing-tables 目前僅支援遠端目標。", hk="--use-existing-tables 目前僅支援遠端目標。")
    _register("[2/4] 在远端计算目标端哈希表……", en="[2/4] Computing the destination hash table on the remote peer...", tw="[2/4] 在遠端計算目標端雜湊表……", hk="[2/4] 在遠端計算目標端雜湊表……")
    _register("qfs agent 已停止。", en="qfs agent stopped.", tw="qfs agent 已停止。", hk="qfs agent 已停止。")
    _register("qfs agent 已启动，监听 {address}", en="qfs agent started, listening on {address}", tw="qfs agent 已啟動，監聽 {address}", hk="qfs agent 已啟動，監聽 {address}")
    _register("一次性配对码：{code}（5 分钟内有效，仅可使用一次）", en="One-time pairing code: {code} (valid for 5 minutes, single use)", tw="一次性配對碼：{code}（5 分鐘內有效，僅可使用一次）", hk="一次性配對碼：{code}（5 分鐘內有效，僅可使用一次）")
    _register("不扫描、不计算哈希、不写文件；要求两端表使用相同排除规则。目标端也可以是 qfs://HOST[:PORT]/ALIAS[/SUBPATH]。", en="Reads existing hash tables only; scans nothing, computes no hashes, and writes no files. Both tables must use identical exclude rules. The destination may also be qfs://HOST[:PORT]/ALIAS[/SUBPATH].", tw="不掃描、不計算雜湊、不寫檔案；要求兩端表使用相同排除規則。目標端也可以是 qfs://HOST[:PORT]/ALIAS[/SUBPATH]。", hk="不掃描、不計算雜湊、不寫檔案；要求兩端表使用相同排除規則。目標端也可以是 qfs://HOST[:PORT]/ALIAS[/SUBPATH]。")
    _register("与远端代理完成一次性配对", en="Pair with a remote agent using a one-time code", tw="與遠端代理完成一次性配對", hk="與遠端代理完成一次性配對")
    _register("临时覆盖允许根（可重复）：别名=路径:ro|rw|full", en="Temporarily override an allowed root (repeatable): ALIAS=PATH:ro|rw|full", tw="暫時覆寫允許根（可重複）：別名=路徑:ro|rw|full", hk="暫時覆寫允許根（可重複）：別名=路徑:ro|rw|full")
    _register("临时覆盖监听地址", en="Temporarily override the listen address", tw="暫時覆寫監聽位址", hk="暫時覆寫監聽位址")
    _register("从配置中移除某个根别名。", en="Remove a root alias from the configuration.", tw="從設定中移除某個根別名。", hk="從設定中移除某個根別名。")
    _register("使用一次性配对码与远端代理交换并固定 Ed25519 设备证书。", en="Exchange and pin Ed25519 device certificates with a remote agent using a one-time pairing code.", tw="使用一次性配對碼與遠端代理交換並固定 Ed25519 裝置憑證。", hk="使用一次性配對碼與遠端代理交換並固定 Ed25519 裝置憑證。")
    _register("使用已有哈希表（不重新扫描）；表可能已过期。", en="Using existing hash tables without rescanning; the tables may be stale.", tw="使用已有雜湊表（不重新掃描）；表可能已過期。", hk="使用已有雜湊表（不重新掃描）；表可能已過期。")
    _register("保存新的 HOST:PORT 监听地址。", en="Save a new HOST:PORT listen address.", tw="儲存新的 HOST:PORT 監聽位址。", hk="儲存新的 HOST:PORT 監聽位址。")
    _register("修改某个允许根的访问权限。", en="Change the access mode of an allowed root.", tw="修改某個允許根的存取權限。", hk="修改某個允許根的存取權限。")
    _register("允许根 {alias}（{mode}）：{path}", en="Allowed root {alias} ({mode}): {path}", tw="允許根 {alias}（{mode}）：{path}", hk="允許根 {alias}（{mode}）：{path}")
    _register("允许根目录不存在或无法访问。", en="The allowed root directory is missing or inaccessible.", tw="允許根目錄不存在或無法存取。", hk="允許根目錄不存在或無法存取。")
    _register("允许根目录不是真实目录。", en="The allowed root is not a real directory.", tw="允許根目錄不是真實目錄。", hk="允許根目錄不是真實目錄。")
    _register("允许根目录无效：{alias}", en="Invalid allowed root directory: {alias}", tw="允許根目錄無效：{alias}", hk="允許根目錄無效：{alias}")
    _register("允许的根目录：", en="Allowed roots:", tw="允許的根目錄：", hk="允許的根目錄：")
    _register("允许的根目录：无", en="Allowed roots: none", tw="允許的根目錄：無", hk="允許的根目錄：無")
    _register("写入审计日志失败：{error}", en="Failed to write audit log: {error}", tw="寫入稽核日誌失敗：{error}", hk="寫入稽核日誌失敗：{error}")
    _register("无法获取审计日志锁：{error}", en="Cannot acquire audit log lock: {error}", tw="無法取得稽核日誌鎖：{error}", hk="無法取得審計日誌鎖：{error}")
    _register("审计日志未初始化或缺少密钥。", en="Audit log is not initialized or its key is missing.", tw="稽核日誌未初始化或缺少金鑰。", hk="審計日誌未初始化或缺少密鑰。")
    _register("审计密钥无效：{path}", en="Invalid audit key: {path}", tw="稽核金鑰無效：{path}", hk="審計密鑰無效：{path}")
    _register("审计日志头缺失或损坏。", en="Audit log head is missing or corrupt.", tw="稽核日誌頭缺失或損壞。", hk="審計日誌頭缺失或損壞。")
    _register("审计日志链已损坏：{error}", en="Audit log chain is corrupt: {error}", tw="稽核日誌鏈已損壞：{error}", hk="審計日誌鏈已損壞：{error}")
    _register("审计日志校验通过：{current} 条当前记录，{rotated} 条上一段记录。", en="Audit log verification passed: {current} current records, {rotated} rotated records.", tw="稽核日誌校驗通過：{current} 條目前記錄，{rotated} 條上一段記錄。", hk="審計日誌校驗通過：{current} 筆目前記錄，{rotated} 筆上一段記錄。")
    _register("已恢复审计日志尾部：截断 {bytes} 字节。", en="Recovered audit log tail: truncated {bytes} bytes.", tw="已復原稽核日誌尾端：截斷 {bytes} 位元組。", hk="已復原審計日誌尾端：截斷 {bytes} 位元組。")
    _register("校验代理审计日志", en="Verify the agent audit log", tw="校驗代理稽核日誌", hk="校驗代理審計日誌")
    _register("校验审计日志的 HMAC 链与签名头。", en="Verify the audit log HMAC chain and signed head.", tw="校驗稽核日誌的 HMAC 鏈與簽章頭。", hk="校驗審計日誌的 HMAC 鏈與簽章頭。")
    _register("校验审计日志", en="Verify audit log", tw="校驗稽核日誌", hk="校驗審計日誌")
    _register("校验 audit.jsonl 与 audit.jsonl.1 的哈希链、签名头和轮转段。", en="Verify the hash chain, signed head, and rotated segment of audit.jsonl and audit.jsonl.1.", tw="校驗 audit.jsonl 與 audit.jsonl.1 的雜湊鏈、簽章頭與輪轉段。", hk="校驗 audit.jsonl 與 audit.jsonl.1 的雜湊鏈、簽章頭與輪轉段。")
    _register("列出允许根目录", en="List allowed roots", tw="列出允許根目錄", hk="列出允許根目錄")
    _register("列出受信任的客户端", en="List trusted clients", tw="列出受信任的用戶端", hk="列出受信任的用戶端")
    _register("列出已配对的客户端设备指纹与配对时间。", en="List paired client device fingerprints and pairing times.", tw="列出已配對的用戶端裝置指紋與配對時間。", hk="列出已配對的用戶端裝置指紋與配對時間。")
    _register("列出已配对设备", en="List paired devices", tw="列出已配對裝置", hk="列出已配對裝置")
    _register("列出或撤销已配对的客户端设备。", en="List or revoke paired client devices.", tw="列出或撤銷已配對的用戶端裝置。", hk="列出或撤銷已配對的用戶端裝置。")
    _register("列出或移除已保存的远端设备信任。", en="List or remove saved trust for remote devices.", tw="列出或移除已儲存的遠端裝置信任。", hk="列出或移除已儲存的遠端裝置信任。")
    _register("列出所有允许根目录、权限与路径。", en="List all allowed roots, their modes, and paths.", tw="列出所有允許根目錄、權限與路徑。", hk="列出所有允許根目錄、權限與路徑。")
    _register("列出本机已配对的远端设备。", en="List remote devices paired with this host.", tw="列出本機已配對的遠端裝置。", hk="列出本機已配對的遠端裝置。")
    _register("启动前台远端代理或管理其配置、根目录与信任", en="Start the foreground remote agent or manage its configuration, roots, and trust", tw="啟動前台遠端代理或管理其設定、根目錄與信任", hk="啟動前台遠端代理或管理其設定、根目錄與信任")
    _register("完整同步：两端分别建表（独立进度）→ 对比 → 实时进度仪表盘传输 → 可选镜像删除。目标端也可以使用 qfs://HOST[:PORT]/ALIAS[/SUBPATH]；远端目标同样支持推送写入、删除、冲突处理与断点续传。", en="Full sync: build both hash tables (separate progress) → compare → live dashboard transfer → optional mirror deletion. The destination may also be qfs://HOST[:PORT]/ALIAS[/SUBPATH]; remote destinations support push writes, deletion, conflict handling, and resumable transfer.", tw="完整同步：兩端分別建表（獨立進度）→ 對比 → 即時進度儀表板傳輸 → 可選鏡像刪除。目標端也可以是 qfs://HOST[:PORT]/ALIAS[/SUBPATH]；遠端目標同樣支援推送寫入、刪除、衝突處理與斷點續傳。", hk="完整同步：兩端分別建表（獨立進度）→ 對比 → 即時進度儀表板傳輸 → 可選鏡像刪除。目標端也可以是 qfs://HOST[:PORT]/ALIAS[/SUBPATH]；遠端目標同樣支援推送寫入、刪除、衝突處理與斷點續傳。")
    _register("客户端设备指纹或唯一前缀", en="Client device fingerprint or unique prefix", tw="用戶端裝置指紋或唯一前綴", hk="用戶端裝置指紋或唯一前綴")
    _register("尚未配对任何设备。", en="No devices have been paired yet.", tw="尚未配對任何裝置。", hk="尚未配對任何裝置。")
    _register("尚未配置允许的根目录，请先使用 qfs agent root add 添加。", en="No allowed roots are configured yet; add one with qfs agent root add first.", tw="尚未設定允許的根目錄，請先使用 qfs agent root add 新增。", hk="尚未設定允許的根目錄，請先使用 qfs agent root add 新增。")
    _register("已撤销客户端信任：{device}", en="Revoked trust for client: {device}", tw="已撤銷用戶端信任：{device}", hk="已撤銷用戶端信任：{device}")
    _register("已更新根权限：{alias} → {mode}", en="Updated root mode: {alias} → {mode}", tw="已更新根權限：{alias} → {mode}", hk="已更新根權限：{alias} → {mode}")
    _register("已更新监听地址：{address}", en="Updated listen address: {address}", tw="已更新監聽位址：{address}", hk="已更新監聽位址：{address}")
    _register("已添加根目录：{alias}（{mode}）→ {path}", en="Added root: {alias} ({mode}) → {path}", tw="已新增根目錄：{alias}（{mode}）→ {path}", hk="已新增根目錄：{alias}（{mode}）→ {path}")
    _register("已移除根目录：{alias}", en="Removed root: {alias}", tw="已移除根目錄：{alias}", hk="已移除根目錄：{alias}")
    _register("已移除设备：{name}（{id}）", en="Removed device: {name} ({id})", tw="已移除裝置：{name}（{id}）", hk="已移除裝置：{name}（{id}）")
    _register("已配对设备：{name}（{id}）@{address}", en="Paired device: {name} ({id})@{address}", tw="已配對裝置：{name}（{id}）@{address}", hk="已配對裝置：{name}（{id}）@{address}")
    _register("扫描一个根目录并原子写入 .qfs/hashes-src.sqlite3 或 hashes-dst.sqlite3。根路径也可以是 qfs://HOST[:PORT]/ALIAS[/SUBPATH]，由远端 agent 本地计算。", en="Scan one root directory and atomically write .qfs/hashes-src.sqlite3 or hashes-dst.sqlite3. The root may also be qfs://HOST[:PORT]/ALIAS[/SUBPATH], hashed locally by the remote agent.", tw="掃描一個根目錄並原子寫入 .qfs/hashes-src.sqlite3 或 hashes-dst.sqlite3。根路徑也可以是 qfs://HOST[:PORT]/ALIAS[/SUBPATH]，由遠端 agent 在本機計算。", hk="掃描一個根目錄並原子寫入 .qfs/hashes-src.sqlite3 或 hashes-dst.sqlite3。根路徑也可以是 qfs://HOST[:PORT]/ALIAS[/SUBPATH]，由遠端 agent 在本機計算。")
    _register("按 P 生成一次性配对码，按 Ctrl-C 退出。", en="Press P to generate a one-time pairing code; press Ctrl-C to exit.", tw="按 P 產生一次性配對碼，按 Ctrl-C 結束。", hk="按 P 產生一次性配對碼，按 Ctrl-C 結束。")
    _register("撤销客户端信任", en="Revoke client trust", tw="撤銷用戶端信任", hk="撤銷用戶端信任")
    _register("撤销某个客户端设备的长期信任。", en="Revoke long-term trust for a client device.", tw="撤銷某個用戶端裝置的長期信任。", hk="撤銷某個用戶端裝置的長期信任。")
    _register("新的根权限", en="New root mode", tw="新的根權限", hk="新的根權限")
    _register("新的监听地址", en="New listen address", tw="新的監聽位址", hk="新的監聽位址")
    _register("无子命令时前台启动远端代理；也支持 config/root/peer 子命令管理持久配置。", en="Runs the foreground remote agent when no subcommand is given; config/root/peer subcommands manage persistent configuration.", tw="無子命令時前台啟動遠端代理；也支援 config/root/peer 子命令管理持久設定。", hk="無子命令時前台啟動遠端代理；也支援 config/root/peer 子命令管理持久設定。")
    _register("无效的根别名：{alias}", en="Invalid root alias: {alias}", tw="無效的根別名：{alias}", hk="無效的根別名：{alias}")
    _register("无效的根权限：{mode}（可选 ro、rw、full）", en="Invalid root mode: {mode} (choose ro, rw, or full)", tw="無效的根權限：{mode}（可選 ro、rw、full）", hk="無效的根權限：{mode}（可選 ro、rw、full）")
    _register("无效的根覆盖参数：{value}（格式：别名=路径:权限）", en="Invalid root override: {value} (format: ALIAS=PATH:MODE)", tw="無效的根覆寫參數：{value}（格式：別名=路徑:權限）", hk="無效的根覆寫參數：{value}（格式：別名=路徑:權限）")
    _register("无法监听 {address}：{error}", en="Failed to listen on {address}: {error}", tw="無法監聽 {address}：{error}", hk="無法監聽 {address}：{error}")
    _register("无法读取远端目录。", en="Failed to read the remote directory.", tw="無法讀取遠端目錄。", hk="無法讀取遠端目錄。")
    _register("显示代理监听地址与允许根", en="Show the agent listen address and allowed roots", tw="顯示代理監聽位址與允許根", hk="顯示代理監聽位址與允許根")
    _register("显示当前持久配置（不显示设备私钥）。", en="Show the current persistent configuration (never displays the device private key).", tw="顯示目前持久設定（不顯示裝置私鑰）。", hk="顯示目前持久設定（不顯示裝置私鑰）。")
    _register("暂无受信任的客户端。", en="No trusted clients yet.", tw="暫無受信任的用戶端。", hk="暫無受信任的用戶端。")
    _register("未输入配对码。", en="No pairing code was entered.", tw="未輸入配對碼。", hk="未輸入配對碼。")
    _register("本地目录路径", en="Local directory path", tw="本機目錄路徑", hk="本機目錄路徑")
    _register("本次配对的设备显示名称", en="Display name for the paired device", tw="本次配對的裝置顯示名稱", hk="本次配對的裝置顯示名稱")
    _register("查看或修改代理监听配置", en="View or modify agent listen configuration", tw="查看或修改代理監聽設定", hk="查看或修改代理監聽設定")
    _register("标准输入不是终端，无法通过 P 生成配对码。", en="Standard input is not a terminal; pairing codes cannot be generated with P.", tw="標準輸入不是終端，無法透過 P 產生配對碼。", hk="標準輸入不是終端，無法透過 P 產生配對碼。")
    _register("根别名", en="Root alias", tw="根別名", hk="根別名")
    _register("根别名不存在：{alias}", en="Root alias does not exist: {alias}", tw="根別名不存在：{alias}", hk="根別名不存在：{alias}")
    _register("根别名已存在：{alias}", en="Root alias already exists: {alias}", tw="根別名已存在：{alias}", hk="根別名已存在：{alias}")
    _register("根别名重复：{alias}", en="Duplicate root alias: {alias}", tw="根別名重複：{alias}", hk="根別名重複：{alias}")
    _register("根目录无效（{alias}）：{error}", en="Invalid root directory ({alias}): {error}", tw="根目錄無效（{alias}）：{error}", hk="根目錄無效（{alias}）：{error}")
    _register("根目录重叠：{first} 与 {second}", en="Root directories overlap: {first} and {second}", tw="根目錄重疊：{first} 與 {second}", hk="根目錄重疊：{first} 與 {second}")
    _register("根访问权限：ro、rw 或 full", en="Root access mode: ro, rw, or full", tw="根存取權限：ro、rw 或 full", hk="根存取權限：ro、rw 或 full")
    _register("正在远端计算 {role} 哈希表：{root}", en="Computing the {role} hash table on the remote peer: {root}", tw="正在遠端計算 {role} 雜湊表：{root}", hk="正在遠端計算 {role} 雜湊表：{root}")
    _register("添加、列出、调整或移除允许的根目录。", en="Add, list, adjust, or remove allowed root directories.", tw="新增、列出、調整或移除允許的根目錄。", hk="新增、列出、調整或移除允許的根目錄。")
    _register("添加允许根目录", en="Add an allowed root", tw="新增允許根目錄", hk="新增允許根目錄")
    _register("源目录（只读，.qfs 除外；必须为本地路径）", en="Source directory (read-only except .qfs; must be a local path)", tw="來源目錄（唯讀，.qfs 除外；必須為本機路徑）", hk="來源目錄（唯讀，.qfs 除外；必須為本機路徑）")
    _register("源目录（本地路径）", en="Source directory (local path)", tw="來源目錄（本機路徑）", hk="來源目錄（本機路徑）")
    _register("登记一个真实目录及其访问权限（ro、rw 或 full）。", en="Register a real directory and its access mode (ro, rw, or full).", tw="登記一個真實目錄及其存取權限（ro、rw 或 full）。", hk="登記一個真實目錄及其存取權限（ro、rw 或 full）。")
    _register("监听地址：{address}", en="Listen address: {address}", tw="監聽位址：{address}", hk="監聽位址：{address}")
    _register("目前仅目标端支持远端 URI。", en="Remote URIs are currently supported only for the destination.", tw="目前僅目標端支援遠端 URI。", hk="目前僅目標端支援遠端 URI。")
    _register("目前远端同步仅支持 --dry-run；写入目标的功能将在后续阶段提供。", en="Remote sync currently supports only --dry-run; writing to the destination will be added in a later phase.", tw="目前遠端同步僅支援 --dry-run；寫入目標的功能將在後續階段提供。", hk="目前遠端同步僅支援 --dry-run；寫入目標的功能將在後續階段提供。")
    _register("目录根路径或远端 qfs:// URI", en="Directory root path or remote qfs:// URI", tw="目錄根路徑或遠端 qfs:// URI", hk="目錄根路徑或遠端 qfs:// URI")
    _register("目标目录，或 qfs://HOST[:PORT]/ALIAS[/SUBPATH]", en="Destination directory, or qfs://HOST[:PORT]/ALIAS[/SUBPATH]", tw="目標目錄，或 qfs://HOST[:PORT]/ALIAS[/SUBPATH]", hk="目標目錄，或 qfs://HOST[:PORT]/ALIAS[/SUBPATH]")
    _register("直接复用两端已有哈希表，不扫描、不重算、不写表（与 --rehash 互斥）", en="Reuse existing hash tables on both sides without scanning, rehashing, or writing tables (mutually exclusive with --rehash)", tw="直接沿用兩端已有雜湊表，不掃描、不重算、不寫表（與 --rehash 互斥）", hk="直接沿用兩端已有雜湊表，不掃描、不重算、不寫表（與 --rehash 互斥）")
    _register("移除允许根目录", en="Remove an allowed root", tw="移除允許根目錄", hk="移除允許根目錄")
    _register("移除已配对设备", en="Remove a paired device", tw="移除已配對裝置", hk="移除已配對裝置")
    _register("移除某个已配对设备的本地信任记录。", en="Remove the local trust record for a paired device.", tw="移除某個已配對裝置的本機信任記錄。", hk="移除某個已配對裝置的本機信任記錄。")
    _register("管理代理持久配置。", en="Manage persistent agent configuration.", tw="管理代理持久設定。", hk="管理代理持久設定。")
    _register("管理允许的根目录与权限", en="Manage allowed roots and their permissions", tw="管理允許的根目錄與權限", hk="管理允許的根目錄與權限")
    _register("管理受信任的客户端", en="Manage trusted clients", tw="管理受信任的用戶端", hk="管理受信任的用戶端")
    _register("管理本机已配对的远端设备", en="Manage remote devices paired with this host", tw="管理本機已配對的遠端裝置", hk="管理本機已配對的遠端裝置")
    _register("设备指纹：{fingerprint}", en="Device fingerprint: {fingerprint}", tw="裝置指紋：{fingerprint}", hk="裝置指紋：{fingerprint}")
    _register("设备标识前缀或名称", en="Device identifier prefix or name", tw="裝置識別碼前綴或名稱", hk="裝置識別碼前綴或名稱")
    _register("设置代理监听地址", en="Set the agent listen address", tw="設定代理監聽位址", hk="設定代理監聽位址")
    _register("请输入一次性配对码：", en="Enter the one-time pairing code: ", tw="請輸入一次性配對碼：", hk="請輸入一次性配對碼：")
    _register("调整允许根权限", en="Adjust an allowed root's mode", tw="調整允許根權限", hk="調整允許根權限")
    _register("远端不存在根别名：{alias}", en="Remote root alias does not exist: {alias}", tw="遠端不存在根別名：{alias}", hk="遠端不存在根別名：{alias}")
    _register("远端不支持的操作：{operation}", en="Unsupported remote operation: {operation}", tw="遠端不支援的操作：{operation}", hk="遠端不支援的操作：{operation}")
    _register("远端响应格式无效。", en="Invalid remote response format.", tw="遠端回應格式無效。", hk="遠端回應格式無效。")
    _register("远端地址，例如 qfs://HOST[:PORT]", en="Remote address, e.g. qfs://HOST[:PORT]", tw="遠端位址，例如 qfs://HOST[:PORT]", hk="遠端位址，例如 qfs://HOST[:PORT]")
    _register("远端快照角色与请求不一致。", en="Remote snapshot role does not match the request.", tw="遠端快照角色與請求不一致。", hk="遠端快照角色與請求不一致。")
    _register("远端根“{root}”权限不足：需要 {required} 权限。", en="Insufficient permission for remote root “{root}”: {required} mode is required.", tw="遠端根「{root}」權限不足：需要 {required} 權限。", hk="遠端根「{root}」權限不足：需要 {required} 權限。")
    _register("远端目标正被其他操作占用：{root}", en="Remote destination is busy with another operation: {root}", tw="遠端目標正被其他操作占用：{root}", hk="遠端目標正被其他操作占用：{root}")
    _register("远端目标路径不存在或无法访问。", en="Remote destination path is missing or inaccessible.", tw="遠端目標路徑不存在或無法存取。", hk="遠端目標路徑不存在或無法存取。")
    _register("远端目标路径不是真实目录。", en="Remote destination path is not a real directory.", tw="遠端目標路徑不是真實目錄。", hk="遠端目標路徑不是真實目錄。")
    _register("远端缺少 {role} 角色哈希表。", en="Remote {role} role hash table is missing.", tw="遠端缺少 {role} 角色雜湊表。", hk="遠端缺少 {role} 角色雜湊表。")
    _register("远端证书与已配对设备不匹配。", en="Remote certificate does not match any paired device.", tw="遠端憑證與已配對裝置不相符。", hk="遠端憑證與已配對裝置不相符。")
    _register("远端请求格式无效。", en="Invalid remote request format.", tw="遠端請求格式無效。", hk="遠端請求格式無效。")
    _register("远端错误：{code}", en="Remote error: {code}", tw="遠端錯誤：{code}", hk="遠端錯誤：{code}")
    _register("配对码不能为空。", en="Pairing code cannot be empty.", tw="配對碼不能為空。", hk="配對碼不能為空。")
    _register("预期删除确认信息：", en="Expected deletion confirmation prompt:", tw="預期刪除確認資訊：", hk="預期刪除確認資訊：")

    # ---- Phase 2 remote sync -------------------------------------------
    _register("传输项与已确认的计划不一致。", en="Transfer item does not match the confirmed plan.", tw="傳輸項目與已確認的計畫不一致。", hk="傳輸項目與已確認的計劃不一致。")
    _register("删除失败：{detail}", en="Deletion failed: {detail}", tw="刪除失敗：{detail}", hk="刪除失敗：{detail}")
    _register("接收器尚未准备。", en="Receiver is not prepared yet.", tw="接收器尚未準備完成。", hk="接收器尚未準備好。")
    _register("无法写入审计日志，已拒绝执行。", en="Cannot write the audit log; execution was refused.", tw="無法寫入稽核日誌，已拒絕執行。", hk="無法寫入審計日誌，已拒絕執行。")
    _register("清理远端隔离区失败。", en="Failed to clean up the remote quarantine area.", tw="清理遠端隔離區失敗。", hk="清理遠端隔離區失敗。")
    _register("目标端哈希表在规划后发生变化，请重新运行。", en="The destination hash table changed after planning; please run again.", tw="目標端雜湊表在規劃後發生變化，請重新執行。", hk="目標端雜湊表在規劃後發生變化，請重新執行。")
    _register("目标端存在未完成或失败的历史执行记录；请重新哈希后再执行，不能复用旧表。", en="The destination has an unfinished or failed execution record; rehash before running and do not reuse old tables.", tw="目標端存在未完成或失敗的歷史執行記錄；請重新雜湊後再執行，不能重複使用舊表。", hk="目標端存在未完成或失敗的歷史執行記錄；請重新雜湊後再執行，不能重用舊表。")
    _register("远端上传数据长度不完整。", en="Remote upload data length is incomplete.", tw="遠端上傳資料長度不完整。", hk="遠端上傳資料長度不完整。")
    _register("远端并发上传流过多，请稍后重试。", en="Too many concurrent remote upload streams; try again later.", tw="遠端並行上傳串流過多，請稍後重試。", hk="遠端並行上傳串流過多，請稍後重試。")
    _register("远端拒绝执行计划：存在未解决的路径类型冲突或无法安全移除的障碍。", en="Remote agent rejected the plan: unresolved path-type conflicts or obstacles that cannot be removed safely.", tw="遠端拒絕執行計畫：存在未解決的路徑類型衝突或無法安全移除的障礙。", hk="遠端拒絕執行計劃：存在未解決的路徑類型衝突或無法安全移除的障礙。")
    _register("远端无法准备接收文件。", en="Remote agent could not prepare to receive the file.", tw="遠端無法準備接收檔案。", hk="遠端無法準備接收檔案。")
    _register("远端无法创建目标目录。", en="Remote agent could not create the destination directory.", tw="遠端無法建立目標目錄。", hk="遠端無法建立目標目錄。")
    _register("远端无法提交目标文件。", en="Remote agent could not commit the destination file.", tw="遠端無法提交目標檔案。", hk="遠端無法提交目標檔案。")
    _register("远端更新目标哈希表失败。", en="Failed to update the remote destination hash table.", tw="遠端更新目標雜湊表失敗。", hk="遠端更新目標雜湊表失敗。")
    _register("远端校验 BLAKE3 摘要不一致。", en="Remote BLAKE3 digest verification failed.", tw="遠端校驗 BLAKE3 摘要不一致。", hk="遠端校驗 BLAKE3 摘要不一致。")
    _register("远端模式：自动档仅监控本机 CPU、内存与发送吞吐，不包含远端磁盘活动保护。", en="Remote mode: Auto only monitors local CPU, memory, and send throughput; remote disk activity is not protected.", tw="遠端模式：自動檔僅監控本機 CPU、記憶體與傳送吞吐量，不包含遠端磁碟活動保護。", hk="遠端模式：自動檔僅監控本機 CPU、記憶體與傳送吞吐量，不包含遠端磁碟活動保護。")
    _register("远端没有对应的上传流。", en="No matching remote upload stream.", tw="遠端沒有對應的上傳串流。", hk="遠端沒有對應的上傳串流。")
    _register("远端目标可用空间不足：至少还需 {size}。", en="Insufficient space on the remote destination: at least {size} more is required.", tw="遠端目標可用空間不足：至少還需 {size}。", hk="遠端目標可用空間不足：至少還需 {size}。")
    _register("远端计划中不存在该传输项。", en="The transfer item is not in the remote plan.", tw="遠端計畫中不存在該傳輸項目。", hk="遠端計劃中不存在該傳輸項目。")
    _register("远端该文件已完成，不能重复上传。", en="The remote file is already complete and cannot be uploaded again.", tw="遠端該檔案已完成，不能重複上傳。", hk="遠端該檔案已完成，不能重複上傳。")
    _register("远端该文件正在上传。", en="The remote file is already being uploaded.", tw="遠端該檔案正在上傳。", hk="遠端該檔案正在上傳。")
    _register("远端返回的文件信息与计划不一致。", en="File information returned by the remote does not match the plan.", tw="遠端回傳的檔案資訊與計畫不一致。", hk="遠端回傳的檔案資訊與計劃不一致。")
    _register("远端连接处理失败：{error}", en="Remote connection handling failed: {error}", tw="遠端連線處理失敗：{error}", hk="遠端連線處理失敗：{error}")
    _register("远端重新生成的计划与发送端计划不一致，请重新运行。", en="The remote agent rebuilt a different plan from the sender; please run again.", tw="遠端重新產生的計畫與傳送端計畫不一致，請重新執行。", hk="遠端重新產生的計劃與傳送端計劃不一致，請重新執行。")
    _register("远端隔离区保留在目标根的 .qfs/quarantine/{id}", en="The remote quarantine area remains under the destination root at .qfs/quarantine/{id}", tw="遠端隔離區保留在目標根的 .qfs/quarantine/{id}", hk="遠端隔離區保留在目標根的 .qfs/quarantine/{id}")
    _register("远端允许根目录无效：{alias}", en="Invalid remote allowed root: {alias}", tw="遠端允許根目錄無效：{alias}", hk="遠端允許根目錄無效：{alias}")
    _register("远端目标路径不存在或不是真实目录。", en="Remote target path does not exist or is not a real directory.", tw="遠端目標路徑不存在或不是真實目錄。", hk="遠端目標路徑不存在或不是真實目錄。")
    _register("远端路径无效。", en="Invalid remote path.", tw="遠端路徑無效。", hk="遠端路徑無效。")
    _register("远端缺少 {role} 角色哈希表，请先在目标端执行 qfs hash。", en="Remote is missing the {role} role hash table; run qfs hash on the destination first.", tw="遠端缺少 {role} 角色雜湊表，請先在目標端執行 qfs hash。", hk="遠端缺少 {role} 角色雜湊表，請先在目標端執行 qfs hash。")
    _register("远端哈希计算失败。", en="Remote hash calculation failed.", tw="遠端雜湊計算失敗。", hk="遠端雜湊計算失敗。")
    _register("远端哈希表读取失败。", en="Failed to read the remote hash table.", tw="遠端雜湊表讀取失敗。", hk="遠端雜湊表讀取失敗。")
    _register("远端内部错误。", en="Remote internal error.", tw="遠端內部錯誤。", hk="遠端內部錯誤。")
    _register("远端写入目标文件失败。", en="Remote failed to write the destination file.", tw="遠端寫入目標檔案失敗。", hk="遠端寫入目標檔案失敗。")

    # ---- Phase 3 wizard remote -------------------------------------------------
    _register("目标类型：", en="Target type: ", tw="目標類型：", hk="目標類型：")
    _register("本地目录", en="Local directory", tw="本機目錄", hk="本機目錄")
    _register("远端设备（已配对 agent）", en="Remote device (paired agent)", tw="遠端裝置（已配對 agent）", hk="遠端裝置（已配對 agent）")
    _register("远端设备", en="Remote device", tw="遠端裝置", hk="遠端裝置")
    _register("刷新", en="Refresh", tw="重新整理", hk="重新整理")
    _register("刷新根", en="Refresh roots", tw="重新整理根", hk="重新整理根")
    _register("配对设备…", en="Pair device…", tw="配對裝置…", hk="配對裝置…")
    _register("允许根目录", en="Allowed roots", tw="允許根目錄", hk="允許根目錄")
    _register("浏览目录…", en="Browse…", tw="瀏覽目錄…", hk="瀏覽目錄…")
    _register("子路径（可选，仅限允许根内）", en="Subpath (optional, inside allowed root)", tw="子路徑（可選，僅限允許根內）", hk="子路徑（可選，僅限允許根內）")
    _register("例如 photos/2026（留空表示根目录）", en="e.g. photos/2026 (blank = root)", tw="例如 photos/2026（留空表示根目錄）", hk="例如 photos/2026（留空表示根目錄）")
    _register("选择已配对设备", en="Choose a paired device", tw="選擇已配對裝置", hk="選擇已配對裝置")
    _register("选择允许根目录", en="Choose an allowed root", tw="選擇允許根目錄", hk="選擇允許根目錄")
    _register("尚未选择已配对设备。", en="No paired device selected.", tw="尚未選擇已配對裝置。", hk="尚未選擇已配對裝置。")
    _register("尚未配对任何设备，请先点击“配对设备…”。", en="No paired devices yet; click “Pair device…” first.", tw="尚未配對任何裝置，請先點選「配對裝置…」。", hk="尚未配對任何裝置，請先點擊「配對裝置…」。")
    _register("正在读取远端允许根目录…", en="Reading allowed roots from the remote device…", tw="正在讀取遠端允許根目錄…", hk="正在讀取遠端允許根目錄…")
    _register("已读取 {count} 个允许根目录。", en="Loaded {count} allowed root(s).", tw="已讀取 {count} 個允許根目錄。", hk="已讀取 {count} 個允許根目錄。")
    _register("该远端设备没有配置允许根目录。", en="The remote device has no allowed roots configured.", tw="該遠端裝置沒有設定允許根目錄。", hk="該遠端裝置沒有設定允許根目錄。")
    _register("读取远端允许根目录失败：{error}", en="Failed to read remote allowed roots: {error}", tw="讀取遠端允許根目錄失敗：{error}", hk="讀取遠端允許根目錄失敗：{error}")
    _register("请选择已配对设备，或先配对设备。", en="Select a paired device, or pair one first.", tw="請選擇已配對裝置，或先配對裝置。", hk="請選擇已配對裝置，或先配對裝置。")
    _register("请选择远端允许根目录。", en="Select an allowed remote root.", tw="請選擇遠端允許根目錄。", hk="請選擇遠端允許根目錄。")
    _register("根权限：ro（仅哈希与只读预览，不能写入目标）", en="Root permission: ro (hash and read-only preview only; cannot write)", tw="根權限：ro（僅雜湊與唯讀預覽，不能寫入目標）", hk="根權限：ro（僅雜湊與唯讀預覽，不能寫入目標）")
    _register("根权限：rw（可新建与覆盖文件，不能删除或处理冲突）", en="Root permission: rw (create and overwrite files; cannot delete or resolve conflicts)", tw="根權限：rw（可新建與覆寫檔案，不能刪除或處理衝突）", hk="根權限：rw（可新建與覆寫檔案，不能刪除或處理衝突）")
    _register("根权限：full（允许删除、隔离与强制处理冲突）", en="Root permission: full (deletion, quarantine, and forced conflict handling allowed)", tw="根權限：full（允許刪除、隔離與強制處理衝突）", hk="根權限：full（允許刪除、隔離與強制處理衝突）")
    _register("根权限：未知（{mode}）", en="Root permission: unknown ({mode})", tw="根權限：未知（{mode}）", hk="根權限：未知（{mode}）")
    _register("根权限：请选择允许根目录。", en="Root permission: choose an allowed root.", tw="根權限：請選擇允許根目錄。", hk="根權限：請選擇允許根目錄。")
    _register("远端：{name}（{endpoint}）\n设备指纹：{peer_id}", en="Remote: {name} ({endpoint})\nDevice fingerprint: {peer_id}", tw="遠端：{name}（{endpoint}）\n裝置指紋：{peer_id}", hk="遠端：{name}（{endpoint}）\n裝置指紋：{peer_id}")
    _register("远端：{endpoint}\n设备指纹：{peer_id}", en="Remote: {endpoint}\nDevice fingerprint: {peer_id}", tw="遠端：{endpoint}\n裝置指紋：{peer_id}", hk="遠端：{endpoint}\n裝置指紋：{peer_id}")
    _register("配对远端设备", en="Pair remote device", tw="配對遠端裝置", hk="配對遠端裝置")
    _register("主机地址", en="Host address", tw="主機位址", hk="主機位址")
    _register("例如 192.168.1.20 或 127.0.0.1", en="e.g. 192.168.1.20 or 127.0.0.1", tw="例如 192.168.1.20 或 127.0.0.1", hk="例如 192.168.1.20 或 127.0.0.1")
    _register("端口", en="Port", tw="連接埠", hk="連接埠")
    _register("设备名称（可选）", en="Device name (optional)", tw="裝置名稱（可選）", hk="裝置名稱（可選）")
    _register("留空则使用主机名", en="Blank uses the host name", tw="留空則使用主機名稱", hk="留空則使用主機名稱")
    _register("一次性配对码", en="One-time pairing code", tw="一次性配對碼", hk="一次性配對碼")
    _register("在 agent 终端按 P 显示的一次性码", en="One-time code shown when pressing P in the agent terminal", tw="在 agent 終端按 P 顯示的一次性碼", hk="在 agent 終端按 P 顯示的一次性碼")
    _register("配对码一次性有效且短时过期；配对时会在 TLS 通道内校验双方证书。", en="The pairing code is single-use and expires quickly; both certificates are verified inside the TLS channel during pairing.", tw="配對碼一次性有效且短時間內過期；配對時會在 TLS 通道內校驗雙方憑證。", hk="配對碼一次性有效且短時間內過期；配對時會在 TLS 通道內校驗雙方憑證。")
    _register("配对", en="Pair", tw="配對", hk="配對")
    _register("正在配对…", en="Pairing…", tw="正在配對…", hk="正在配對…")
    _register("请输入主机地址。", en="Enter the host address.", tw="請輸入主機位址。", hk="請輸入主機位址。")
    _register("请输入有效端口（1-65535）。", en="Enter a valid port (1-65535).", tw="請輸入有效連接埠（1-65535）。", hk="請輸入有效連接埠（1-65535）。")
    _register("请输入一次性配对码。", en="Enter the one-time pairing code.", tw="請輸入一次性配對碼。", hk="請輸入一次性配對碼。")
    _register("配对成功：{name}（{endpoint}）", en="Paired: {name} ({endpoint})", tw="配對成功：{name}（{endpoint}）", hk="配對成功：{name}（{endpoint}）")
    _register("配对失败：{error}", en="Pairing failed: {error}", tw="配對失敗：{error}", hk="配對失敗：{error}")
    _register("选择远端目录 — {alias}（仅限允许根内）", en="Choose remote folder — {alias} (inside allowed root)", tw="選擇遠端目錄 — {alias}（僅限允許根內）", hk="選擇遠端目錄 — {alias}（僅限允許根內）")
    _register("当前子路径：{path}", en="Current subpath: {path}", tw="目前子路徑：{path}", hk="目前子路徑：{path}")
    _register("（根目录）", en="(root)", tw="（根目錄）", hk="（根目錄）")
    _register("输入允许根内的相对子路径后按 Enter", en="Enter a relative subpath inside the allowed root and press Enter", tw="輸入允許根內的相對子路徑後按 Enter", hk="輸入允許根內的相對子路徑後按 Enter")
    _register("根目录", en="Root", tw="根目錄", hk="根目錄")
    _register("只显示当前远端目录内容；单击目录进入，不能浏览允许根之外。", en="Only the current remote folder is shown; click a folder to enter. Browsing outside the allowed root is blocked.", tw="只顯示目前遠端目錄內容；點選目錄進入，不能瀏覽允許根之外。", hk="只顯示目前遠端目錄內容；點擊目錄進入，不能瀏覽允許根之外。")
    _register("正在读取远端目录…", en="Reading remote folder…", tw="正在讀取遠端目錄…", hk="正在讀取遠端目錄…")
    _register("读取远端目录失败：{error}", en="Failed to read remote folder: {error}", tw="讀取遠端目錄失敗：{error}", hk="讀取遠端目錄失敗：{error}")
    _register("此目录为空。", en="This folder is empty.", tw="此目錄為空。", hk="此目錄為空。")
    _register("加载更多", en="Load more", tw="載入更多", hk="載入更多")
    _register("已显示 {count} 项，仍有更多目录项；点击“加载更多”继续。", en="Showing {count} entries; more items are available. Choose Load more to continue.", tw="已顯示 {count} 項，仍有更多目錄項；點擊「載入更多」繼續。", hk="已顯示 {count} 項，仍有更多目錄項；點擊「載入更多」繼續。")
    _register("目录", en="Folder", tw="目錄", hk="目錄")
    _register("文件", en="File", tw="檔案", hk="檔案")
    _register("特殊项", en="Special", tw="特殊項目", hk="特殊項目")
    _register("只能进入目录。", en="Only folders can be opened.", tw="只能進入目錄。", hk="只能進入目錄。")

    # ---- Phase 4 offline signed snapshots ------------------------------------
    _register("导出、导入或管理离线签名快照", en="Export, import, or manage offline signed snapshots", tw="匯出、匯入或管理離線簽名快照", hk="匯出、匯入或管理離線簽名快照")
    _register("导出由本机设备密钥签名的 .qfsnap，或验签导入到本地导入区；导入快照不覆盖角色 SQLite 表，可用于离线只读规划。", en="Export a .qfsnap signed by the local device key, or verify and import one into the local import area; imported snapshots never overwrite role SQLite tables and can be used for offline read-only planning.", tw="匯出由本機裝置金鑰簽名的 .qfsnap，或驗簽匯入到本機匯入區；匯入快照不覆蓋角色 SQLite 表，可用於離線唯讀規劃。", hk="匯出由本機裝置金鑰簽名的 .qfsnap，或驗簽匯入到本機匯入區；匯入快照不覆蓋角色 SQLite 表，可用於離線唯讀規劃。")
    _register("导出签名离线快照", en="Export a signed offline snapshot", tw="匯出簽名離線快照", hk="匯出簽名離線快照")
    _register("读取本机已有角色哈希表，写入由本机设备密钥签名的 .qfsnap 文件。", en="Read an existing local role hash table and write a .qfsnap file signed by the local device key.", tw="讀取本機既有角色雜湊表，寫入由本機裝置金鑰簽名的 .qfsnap 檔案。", hk="讀取本機既有角色雜湊表，寫入由本機裝置金鑰簽名的 .qfsnap 檔案。")
    _register("包含角色哈希表的本地根目录", en="Local root containing the role hash table", tw="包含角色雜湊表的本機根目錄", hk="包含角色雜湊表的本機根目錄")
    _register("输出 .qfsnap 文件路径", en="Output .qfsnap file path", tw="輸出 .qfsnap 檔案路徑", hk="輸出 .qfsnap 檔案路徑")
    _register("可选：设置快照有效小时数（到期仅提示，不阻止使用）", en="Optional: set snapshot validity in hours (expiry only warns and does not block use)", tw="可選：設定快照有效小時數（到期僅提示，不阻止使用）", hk="可選：設定快照有效小時數（到期僅提示，不阻止使用）")
    _register("验签并导入离线快照", en="Verify and import an offline snapshot", tw="驗簽並匯入離線快照", hk="驗簽並匯入離線快照")
    _register("验证 .qfsnap 的 Ed25519 签名与快照完整性，并存入本地导入区。", en="Verify the .qfsnap Ed25519 signature and snapshot integrity, then store it in the local import area.", tw="驗證 .qfsnap 的 Ed25519 簽名與快照完整性，並存入本機匯入區。", hk="驗證 .qfsnap 的 Ed25519 簽名與快照完整性，並存入本機匯入區。")
    _register("已导出的 .qfsnap 文件路径", en="Path to an exported .qfsnap file", tw="已匯出的 .qfsnap 檔案路徑", hk="已匯出的 .qfsnap 檔案路徑")
    _register("列出导入区的离线快照", en="List offline snapshots in the import area", tw="列出匯入區的離線快照", hk="列出匯入區的離線快照")
    _register("列出本地导入区内的快照引用、角色、签名设备与过期信息。", en="List snapshot references, roles, signing devices, and expiry information in the local import area.", tw="列出本機匯入區內的快照參照、角色、簽名裝置與過期資訊。", hk="列出本機匯入區內的快照參照、角色、簽名裝置與過期資訊。")
    _register("移除导入的离线快照", en="Remove an imported offline snapshot", tw="移除匯入的離線快照", hk="移除匯入的離線快照")
    _register("从本地导入区移除指定引用并删除其快照文件。", en="Remove the specified reference from the local import area and delete its snapshot file.", tw="從本機匯入區移除指定參照並刪除其快照檔案。", hk="從本機匯入區移除指定參照並刪除其快照檔案。")
    _register("导入快照引用（如 snap-xxxxxxxxxxxxxxxx）", en="Imported snapshot reference (e.g. snap-xxxxxxxxxxxxxxxx)", tw="匯入快照參照（如 snap-xxxxxxxxxxxxxxxx）", hk="匯入快照參照（如 snap-xxxxxxxxxxxxxxxx）")
    _register("要求导入快照的签名设备当前仍可信（实时核对本机身份与已配对设备）", en="Require imported snapshots to be signed by a currently trusted device (recomputed from local identity and paired devices)", tw="要求匯入快照的簽名裝置目前仍可信（即時核對本機身分與已配對裝置）", hk="要求匯入快照的簽名裝置目前仍可信（即時核對本機身分與已配對裝置）")
    _register("拒绝使用已过期的导入快照", en="Reject expired imported snapshots", tw="拒絕使用已過期的匯入快照", hk="拒絕使用已過期的匯入快照")
    _register("拒绝导入已过期的快照", en="Reject importing expired snapshots", tw="拒絕匯入已過期的快照", hk="拒絕匯入已過期的快照")
    _register("无法读取本机信任状态：{error}", en="Cannot read local trust state: {error}", tw="無法讀取本機信任狀態：{error}", hk="無法讀取本機信任狀態：{error}")
    _register("快照已过期（{time}），已拒绝使用。", en="Snapshot has expired ({time}) and was rejected.", tw="快照已過期（{time}），已拒絕使用。", hk="快照已過期（{time}），已拒絕使用。")
    _register("快照签名设备不在本机可信设备中：{device_id}", en="Snapshot signing device is not a currently trusted device: {device_id}", tw="快照簽名裝置不在本機可信裝置中：{device_id}", hk="快照簽名裝置不在本機可信裝置中：{device_id}")
    _register("已导出签名快照：{path}", en="Exported signed snapshot: {path}", tw="已匯出簽名快照：{path}", hk="已匯出簽名快照：{path}")
    _register("  角色：{role}，{count} 个条目", en="  Role: {role}, {count} entries", tw="  角色：{role}，{count} 個項目", hk="  角色：{role}，{count} 個項目")
    _register("  签名设备：{device_id}", en="  Signing device: {device_id}", tw="  簽名裝置：{device_id}", hk="  簽名裝置：{device_id}")
    _register("  内容摘要：{digest}", en="  Content digest: {digest}", tw="  內容摘要：{digest}", hk="  內容摘要：{digest}")
    _register("  过期时间：{time}", en="  Expires: {time}", tw="  過期時間：{time}", hk="  過期時間：{time}")
    _register("  过期时间：未设置", en="  Expires: not set", tw="  過期時間：未設定", hk="  過期時間：未設定")
    _register("提示：快照只签名完整性，不加密文件名或路径；请通过可信渠道人工核对设备指纹。", en="Note: snapshots are signed for integrity only and do not encrypt file names or paths; manually verify device fingerprints through a trusted channel.", tw="提示：快照只簽名完整性，不加密檔案名稱或路徑；請透過可信管道人工核對裝置指紋。", hk="提示：快照只簽名完整性，不加密檔案名稱或路徑；請透過可信管道人工核對裝置指紋。")
    _register("已导入签名快照：{ref}", en="Imported signed snapshot: {ref}", tw="已匯入簽名快照：{ref}", hk="已匯入簽名快照：{ref}")
    _register("  签名设备：{device_id}（{status}）", en="  Signing device: {device_id} ({status})", tw="  簽名裝置：{device_id}（{status}）", hk="  簽名裝置：{device_id}（{status}）")
    _register("本机设备", en="local device", tw="本機裝置", hk="本機裝置")
    _register("已配对设备", en="paired device", tw="已配對裝置", hk="已配對裝置")
    _register("已配对设备：{name}", en="paired device: {name}", tw="已配對裝置：{name}", hk="已配對裝置：{name}")
    _register("未知设备（请人工核对设备指纹）", en="unknown device (verify the device fingerprint manually)", tw="未知裝置（請人工核對裝置指紋）", hk="未知裝置（請人工核對裝置指紋）")
    _register("警告：该快照已过期（{time}）。", en="Warning: this snapshot has expired ({time}).", tw="警告：該快照已過期（{time}）。", hk="警告：該快照已過期（{time}）。")
    _register("提示：快照只签名完整性，不加密文件名或路径；离线比较仅基于快照元数据，真正执行仍需连接目标端并核对基线。", en="Note: snapshots are signed for integrity only and do not encrypt file names or paths; offline comparison uses metadata only, and actual execution still requires connecting to the destination and verifying the baseline.", tw="提示：快照只簽名完整性，不加密檔案名稱或路徑；離線比較僅基於快照中繼資料，真正執行仍需連線目標端並核對基線。", hk="提示：快照只簽名完整性，不加密檔案名稱或路徑；離線比較僅基於快照中繼資料，真正執行仍需連線目標端並核對基線。")
    _register("导入区为空，尚未导入任何快照。", en="The import area is empty; no snapshots have been imported.", tw="匯入區為空，尚未匯入任何快照。", hk="匯入區為空，尚未匯入任何快照。")
    _register("{ref}  角色 {role}  {entries} 个条目  设备 {device_id}（{status}）  导入 {imported}  过期 {expiry}", en="{ref}  role {role}  {entries} entries  device {device_id} ({status})  imported {imported}  expires {expiry}", tw="{ref}  角色 {role}  {entries} 個項目  裝置 {device_id}（{status}）  匯入 {imported}  過期 {expiry}", hk="{ref}  角色 {role}  {entries} 個項目  裝置 {device_id}（{status}）  匯入 {imported}  過期 {expiry}")
    _register("（已过期）", en=" (expired)", tw="（已過期）", hk="（已過期）")
    _register("不过期", en="never", tw="不過期", hk="不過期")
    _register("已移除导入快照：{ref}", en="Removed imported snapshot: {ref}", tw="已移除匯入快照：{ref}", hk="已移除匯入快照：{ref}")
    _register("未知快照子命令：{command}", en="Unknown snapshot subcommand: {command}", tw="未知快照子命令：{command}", hk="未知快照子命令：{command}")
    _register("无效的导入快照引用：{value}", en="Invalid imported snapshot reference: {value}", tw="無效的匯入快照參照：{value}", hk="無效的匯入快照參照：{value}")
    _register("警告：导入快照已过期（{time}），仅供参考：{ref}", en="Warning: imported snapshot expired ({time}); for reference only: {ref}", tw="警告：匯入快照已過期（{time}），僅供參考：{ref}", hk="警告：匯入快照已過期（{time}），僅供參考：{ref}")
    _register("警告：导入快照的签名设备不在本机已知设备中，请人工核对设备指纹：{device_id}", en="Warning: the signing device of the imported snapshot is not known locally; verify the device fingerprint manually: {device_id}", tw="警告：匯入快照的簽名裝置不在本機已知裝置中，請人工核對裝置指紋：{device_id}", hk="警告：匯入快照的簽名裝置不在本機已知裝置中，請人工核對裝置指紋：{device_id}")
    _register("提示：使用导入快照进行离线规划；结果仅基于快照元数据，真正执行仍需连接目标端并核对基线。", en="Note: offline planning uses imported snapshots; results are based on metadata only, and actual execution still requires connecting to the destination and verifying the baseline.", tw="提示：使用匯入快照進行離線規劃；結果僅基於快照中繼資料，真正執行仍需連線目標端並核對基線。", hk="提示：使用匯入快照進行離線規劃；結果僅基於快照中繼資料，真正執行仍需連線目標端並核對基線。")
    _register("不扫描、不计算哈希、不写文件；要求两端表使用相同排除规则。目标端也可以是 qfs://HOST[:PORT]/ALIAS[/SUBPATH]，或使用 snapshot:REF 引用本地导入的离线快照。", en="No scanning, hashing, or writing; both tables must use identical exclude rules. The destination may also be qfs://HOST[:PORT]/ALIAS[/SUBPATH], or either side may reference a locally imported offline snapshot with snapshot:REF.", tw="不掃描、不計算雜湊、不寫檔案；要求兩端表使用相同排除規則。目標端也可以是 qfs://HOST[:PORT]/ALIAS[/SUBPATH]，或使用 snapshot:REF 參照本機匯入的離線快照。", hk="不掃描、不計算雜湊、不寫檔案；要求兩端表使用相同排除規則。目標端也可以是 qfs://HOST[:PORT]/ALIAS[/SUBPATH]，或使用 snapshot:REF 參照本機匯入的離線快照。")
    _register("有效小时数必须是正整数。", en="Validity hours must be a positive integer.", tw="有效小時數必須是正整數。", hk="有效小時數必須是正整數。")
    _register("快照输出路径是目录：{path}", en="Snapshot output path is a directory: {path}", tw="快照輸出路徑是目錄：{path}", hk="快照輸出路徑是目錄：{path}")
    _register("无法创建快照输出目录：{error}", en="Cannot create the snapshot output directory: {error}", tw="無法建立快照輸出目錄：{error}", hk="無法建立快照輸出目錄：{error}")
    _register("无法写入快照文件：{path}：{error}", en="Cannot write the snapshot file: {path}: {error}", tw="無法寫入快照檔案：{path}：{error}", hk="無法寫入快照檔案：{path}：{error}")
    _register("无法读取本机设备签名密钥：{error}", en="Cannot read the local device signing key: {error}", tw="無法讀取本機裝置簽名金鑰：{error}", hk="無法讀取本機裝置簽名金鑰：{error}")
    _register("本机设备签名密钥不是 Ed25519。", en="The local device signing key is not Ed25519.", tw="本機裝置簽名金鑰不是 Ed25519。", hk="本機裝置簽名金鑰不是 Ed25519。")
    _register("快照签名头超过长度限制。", en="Snapshot signature header exceeds the length limit.", tw="快照簽名標頭超過長度限制。", hk="快照簽名標頭超過長度限制。")
    _register("快照文件标识或版本无效。", en="Invalid snapshot file magic or version.", tw="快照檔案識別或版本無效。", hk="快照檔案識別或版本無效。")
    _register("快照签名数据格式无效。", en="Invalid snapshot signature format.", tw="快照簽名資料格式無效。", hk="快照簽名資料格式無效。")
    _register("快照文件被截断。", en="The snapshot file is truncated.", tw="快照檔案被截斷。", hk="快照檔案被截斷。")
    _register("快照文件缺少快照数据。", en="The snapshot file is missing snapshot data.", tw="快照檔案缺少快照資料。", hk="快照檔案缺少快照資料。")
    _register("快照签名头格式无效。", en="Invalid snapshot signature header format.", tw="快照簽名標頭格式無效。", hk="快照簽名標頭格式無效。")
    _register("不支持的快照文件版本：{version}", en="Unsupported snapshot file version: {version}", tw="不支援的快照檔案版本：{version}", hk="不支援的快照檔案版本：{version}")
    _register("快照角色无效：{role}", en="Invalid snapshot role: {role}", tw="快照角色無效：{role}", hk="快照角色無效：{role}")
    _register("快照设备标识无效。", en="Invalid snapshot device identifier.", tw="快照裝置識別無效。", hk="快照裝置識別無效。")
    _register("快照签名证书缺失。", en="The snapshot signing certificate is missing.", tw="快照簽名憑證缺失。", hk="快照簽名憑證缺失。")
    _register("快照创建时间无效。", en="Invalid snapshot creation time.", tw="快照建立時間無效。", hk="快照建立時間無效。")
    _register("快照过期时间无效。", en="Invalid snapshot expiry time.", tw="快照過期時間無效。", hk="快照過期時間無效。")
    _register("快照签名头不是规范格式。", en="The snapshot signature header is not canonical.", tw="快照簽名標頭不是規範格式。", hk="快照簽名標頭不是規範格式。")
    _register("快照签名设备证书无效：{error}", en="Invalid snapshot signing device certificate: {error}", tw="快照簽名裝置憑證無效：{error}", hk="快照簽名裝置憑證無效：{error}")
    _register("快照签名设备证书无效。", en="Invalid snapshot signing device certificate.", tw="快照簽名裝置憑證無效。", hk="快照簽名裝置憑證無效。")
    _register("快照设备标识与签名证书不匹配。", en="The snapshot device identifier does not match the signing certificate.", tw="快照裝置識別與簽名憑證不符。", hk="快照裝置識別與簽名憑證不符。")
    _register("快照签名证书公钥不是 Ed25519。", en="The snapshot signing certificate public key is not Ed25519.", tw="快照簽名憑證公鑰不是 Ed25519。", hk="快照簽名憑證公鑰不是 Ed25519。")
    _register("快照签名无效：文件可能已被篡改或签名设备不匹配。", en="Invalid snapshot signature: the file may have been tampered with or the signing device does not match.", tw="快照簽名無效：檔案可能已被竄改或簽名裝置不符。", hk="快照簽名無效：檔案可能已被竄改或簽名裝置不符。")
    _register("快照数据无效：{error}", en="Invalid snapshot data: {error}", tw="快照資料無效：{error}", hk="快照資料無效：{error}")
    _register("快照数据格式无效。", en="Invalid snapshot data format.", tw="快照資料格式無效。", hk="快照資料格式無效。")
    _register("快照角色与签名头不一致。", en="The snapshot role does not match the signed header.", tw="快照角色與簽名標頭不一致。", hk="快照角色與簽名標頭不一致。")
    _register("快照文件不存在或不是普通文件：{path}", en="Snapshot file does not exist or is not a regular file: {path}", tw="快照檔案不存在或不是普通檔案：{path}", hk="快照檔案不存在或不是普通檔案：{path}")
    _register("快照文件超过大小限制。", en="The snapshot file exceeds the size limit.", tw="快照檔案超過大小限制。", hk="快照檔案超過大小限制。")
    _register("无法读取快照文件：{path}：{error}", en="Cannot read the snapshot file: {path}: {error}", tw="無法讀取快照檔案：{path}：{error}", hk="無法讀取快照檔案：{path}：{error}")
    _register("导入快照索引格式无效。", en="Invalid imported snapshot index format.", tw="匯入快照索引格式無效。", hk="匯入快照索引格式無效。")
    _register("不支持的导入快照索引版本。", en="Unsupported imported snapshot index version.", tw="不支援的匯入快照索引版本。", hk="不支援的匯入快照索引版本。")
    _register("导入快照角色为 {actual}，但此处需要 {expected} 角色。", en="The imported snapshot has role {actual}, but role {expected} is required here.", tw="匯入快照角色為 {actual}，但此處需要 {expected} 角色。", hk="匯入快照角色為 {actual}，但此處需要 {expected} 角色。")
    _register("无法保存导入快照索引：{error}", en="Cannot save the imported snapshot index: {error}", tw="無法儲存匯入快照索引：{error}", hk="無法儲存匯入快照索引：{error}")
    _register("找不到导入快照：{ref}", en="Imported snapshot not found: {ref}", tw="找不到匯入快照：{ref}", hk="找不到匯入快照：{ref}")
    _register("该快照已导入：{ref}", en="This snapshot has already been imported: {ref}", tw="該快照已匯入：{ref}", hk="該快照已匯入：{ref}")
    _register("无法写入导入快照：{error}", en="Cannot write the imported snapshot: {error}", tw="無法寫入匯入快照：{error}", hk="無法寫入匯入快照：{error}")
    _register("无法读取导入快照文件：{ref}：{error}", en="Cannot read the imported snapshot file: {ref}: {error}", tw="無法讀取匯入快照檔案：{ref}：{error}", hk="無法讀取匯入快照檔案：{ref}：{error}")
    _register("导入快照文件与索引不一致：{ref}", en="The imported snapshot file does not match the index: {ref}", tw="匯入快照檔案與索引不一致：{ref}", hk="匯入快照檔案與索引不一致：{ref}")
    _register("无法移除导入快照文件：{ref}：{error}", en="Cannot remove the imported snapshot file: {ref}: {error}", tw="無法移除匯入快照檔案：{ref}：{error}", hk="無法移除匯入快照檔案：{ref}：{error}")
    _register("缺少 {role} 角色哈希表：{path}；{hint}", en="Missing {role} role hash table: {path}; {hint}", tw="缺少 {role} 角色雜湊表：{path}；{hint}", hk="缺少 {role} 角色雜湊表：{path}；{hint}")

    for key, values in _TRANSLATIONS.items():
        _EN[key] = values["en_US"]
        _ZH_TW[key] = values["zh_TW"]
        _ZH_HK[key] = values["zh_HK"]


_load_catalog()
_current = detect_language()


def tr(text: str) -> str:
    """Translate a zh_CN source message into the current interface language."""
    language = current_language()
    if language is Language.ZH_CN:
        return text
    return _CATALOG[language].get(text, text)


def translated_keys() -> tuple[str, ...]:
    """Return every registered zh_CN source key (used by catalog checks)."""
    return tuple(_TRANSLATIONS)


def has_translation(key: str, language: Language) -> bool:
    return key in _CATALOG[language]
