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

"""Textual-based interactive sync wizard."""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.screen import ModalScreen, Screen
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    DirectoryTree,
    Input,
    Label,
    RichLog,
    Select,
    Static,
    TextArea,
)

from qfs.errors import CancelledError, PlanError, QfsError, UsageError
from qfs.exclude import ExcludeRules
from qfs.fs import ensure_roots_distinct, validate_root
from qfs.net.client import (
    DIR_LIST_PAGE_LIMIT,
    RemoteSession,
    remote_list_dir_page,
    remote_roots,
)
from qfs.net.identity import Peer, PeerStore, client_state_dir
from qfs.net.pairing import pair_with_agent
from qfs.net.uri import (
    RemoteTarget,
    parse_remote_target,
    validate_alias,
    validate_subpath,
)
from qfs.remote_sync import (
    RemotePrepared,
    execute_remote_prepared,
    prepare_remote_sync,
)
from qfs.i18n import (
    SUPPORTED_LANGUAGES,
    Language,
    current_language,
    set_language,
    tr,
)
from qfs.output import ColorMode, Console, colorize_message
from qfs.terminal import sanitize_terminal_text
from qfs.sync import (
    PreparedSync,
    SyncResult,
    _human_size,
    emit_plan,
    execute_prepared,
    prepare_sync,
)
from qfs.ui import (
    HashProgressBoard,
    apply_hash_progress_update,
    render_dashboard,
)
from qfs.wizard_state import (
    DST_LOCAL,
    DST_REMOTE,
    MODE_ADVANCED,
    MODE_SIMPLE,
    PHASE_CONFIG,
    PHASE_DONE,
    PHASE_PREVIEW,
    PHASE_TRANSFER,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_IN_PROGRESS,
    Session,
    SessionOptions,
    SessionStore,
    filter_and_sort_sessions,
    format_timestamp,
    now_iso,
    status_category,
    validate_session_name,
)

MIN_TERMINAL_COLS = 100
MIN_TERMINAL_ROWS = 30

_LANGUAGE_LABELS = {
    Language.EN_US: "English",
    Language.ZH_CN: "简体中文",
    Language.ZH_TW: "繁體中文（台灣）",
    Language.ZH_HK: "繁體中文（香港）",
}
_LANGUAGE_BY_ID = {
    language.value.lower(): language for language in SUPPORTED_LANGUAGES
}


def terminal_size_ok(columns: int, rows: int) -> bool:
    return columns >= MIN_TERMINAL_COLS and rows >= MIN_TERMINAL_ROWS


def terminal_requirement_message(columns: int, rows: int) -> str:
    return tr(
        "终端尺寸过小：向导需要至少 {min_cols}×{min_rows}（宽×高），"
        "当前为 {cols}×{rows}。请放大终端后重试。"
    ).format(
        min_cols=MIN_TERMINAL_COLS,
        min_rows=MIN_TERMINAL_ROWS,
        cols=columns,
        rows=rows,
    )


def current_terminal_size() -> tuple[int, int]:
    size = shutil.get_terminal_size(fallback=(100, 30))
    return size.columns, size.lines


def _status_label(status: str) -> str:
    if status == STATUS_COMPLETED:
        return tr("已完成")
    if status == STATUS_FAILED:
        return tr("失败")
    return tr("进行中")


def _phase_label(phase: str) -> str:
    if phase == PHASE_PREVIEW:
        return tr("预览")
    if phase == PHASE_TRANSFER:
        return tr("传输")
    if phase == PHASE_DONE:
        return tr("完成")
    return tr("配置")


def _mode_label(mode: str) -> str:
    return tr("高级模式") if mode == MODE_ADVANCED else tr("简易模式")


def _safe(text: str) -> str:
    """Sanitize one dynamic field (no line breaks) for TUI display."""
    return sanitize_terminal_text(text)


def _safe_message(text: str) -> str:
    """Sanitize a multi-line message while keeping its own line layout."""
    return sanitize_terminal_text(text, keep_newlines=True)


def _colorize_lines(lines: list[str]) -> list[Text]:
    console = Console(color_mode=ColorMode.AUTO)
    palette = console.palette
    return [
        Text.from_ansi(
            colorize_message(palette, sanitize_terminal_text(line))
        )
        for line in lines
    ]


@dataclass(slots=True)
class WizardOutcome:
    exit_code: int = 0
    paused: bool = False
    session_name: str | None = None
    message: str | None = None
    error: bool = False


class _HashTracker:
    """Thread-safe dual-end progress state shared by workers and the TUI timer."""

    def __init__(self) -> None:
        self._board = HashProgressBoard(["src", "dst"])

    def configure(self, role: str, label: str) -> None:
        self._board.configure(role, label)

    def scanning(self, role: str) -> None:
        self._board.scanning(role)

    def start(self, role: str, total_files: int, total_bytes: int) -> None:
        self._board.start(role, total_files, total_bytes)

    def add_file(self, role: str, byte_count: int) -> None:
        self._board.add_file(role, byte_count)

    def complete(self, role: str) -> None:
        self._board.complete(role)

    def apply_remote_progress(
        self, role: str, header: dict[str, Any]
    ) -> None:
        apply_hash_progress_update(self._board, role, header)

    def render(self, width: int) -> Any:
        return self._board.render(width)


class _TuiHashProgress:
    def __init__(
        self, tracker: _HashTracker, label: str, role: Any
    ) -> None:
        self._tracker = tracker
        self._role = getattr(role, "value", str(role))
        tracker.configure(self._role, label)
        tracker.scanning(self._role)

    def start(self, total_files: int, total_bytes: int) -> None:
        self._tracker.start(self._role, total_files, total_bytes)

    def add_file(self, byte_count: int) -> None:
        self._tracker.add_file(self._role, byte_count)

    def stop(self) -> None:
        self._tracker.complete(self._role)

    def apply_remote_progress(self, header: dict[str, Any]) -> None:
        self._tracker.apply_remote_progress(self._role, header)


class WizardCheckbox(Checkbox):
    """Checkbox rendered as an explicit ``[ ]`` / ``[✓]`` glyph."""

    @property
    def _button(self) -> Content:
        style = self.get_visual_style("toggle--button")
        mark = "✓" if self.value else " "
        return Content.assemble(
            ("[", style),
            (mark, style),
            ("]", style),
        )


class ConfirmModal(ModalScreen[bool]):
    """Simple yes/no modal with mouse-clickable buttons."""

    BINDINGS = [Binding("escape", "cancel", "取消", show=False)]

    def __init__(
        self,
        *,
        title: str,
        message: str,
        confirm_label: str,
        cancel_label: str | None = None,
        danger: bool = False,
    ) -> None:
        super().__init__()
        self._title = title
        self._message = message
        self._confirm_label = confirm_label
        self._cancel_label = cancel_label or tr("取消")
        self._danger = danger

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box"):
            yield Static(_safe(self._title), classes="wizard-title")
            yield Static(
                _safe_message(self._message),
                classes="modal-message",
                markup=False,
            )
            with Horizontal(classes="modal-actions"):
                yield Button(
                    self._cancel_label, id="modal-no", classes="modal-button"
                )
                yield Button(
                    self._confirm_label,
                    id="modal-yes",
                    variant="error" if self._danger else "primary",
                    classes="modal-button",
                )

    def on_mount(self) -> None:
        self.query_one("#modal-no", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "modal-yes":
            self.dismiss(True)
        else:
            self.dismiss(False)

    def action_cancel(self) -> None:
        self.dismiss(False)


class RenameSessionModal(ModalScreen[str | None]):
    """Prompt for a new session name and validate it before dismissing."""

    BINDINGS = [Binding("escape", "cancel", "取消", show=False)]

    def __init__(
        self,
        current_name: str,
        validator: Callable[[str], str | None],
    ) -> None:
        super().__init__()
        self._current_name = current_name
        self._validator = validator

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box"):
            yield Static(tr("重命名会话"), classes="wizard-title")
            yield Label(tr("会话名称"), classes="field-label")
            yield Input(
                value=self._current_name,
                placeholder=tr("输入新的会话名称"),
                id="rename-input",
            )
            yield Label("", id="rename-error", classes="error", markup=False)
            with Horizontal(classes="modal-actions"):
                yield Button(tr("取消"), id="rename-cancel")
                yield Button(
                    tr("保存名称"), id="rename-save", variant="primary"
                )

    def on_mount(self) -> None:
        field = self.query_one("#rename-input", Input)
        field.focus()
        field.cursor_position = len(field.value)

    def _submit(self) -> None:
        name = self.query_one("#rename-input", Input).value
        error = self._validator(name)
        if error is not None:
            self.query_one("#rename-error", Label).update(error)
            return
        self.dismiss(name.strip())

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "rename-input":
            event.stop()
            self._submit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "rename-save":
            self._submit()
        elif event.button.id == "rename-cancel":
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class WizardScreen(Screen):
    def on_resize(self, event: events.Resize) -> None:
        self.app.handle_terminal_resize(
            event.size.width, event.size.height
        )


class LanguageScreen(WizardScreen):
    BINDINGS = [Binding("escape", "exit_wizard", "退出", show=False)]

    def compose(self) -> ComposeResult:
        with Vertical(classes="page"):
            yield Static(tr("选择界面语言"), classes="wizard-title")
            yield Static(
                tr("本次向导将使用所选语言；默认选中自动检测到的语言。"),
                classes="wizard-subtitle",
            )
            detected = current_language()
            yield Static(
                tr("当前自动检测：{language}").format(
                    language=f"{_LANGUAGE_LABELS[detected]} ({detected.value})"
                ),
                classes="hint",
            )
            with Vertical(classes="language-list"):
                for index, language in enumerate(SUPPORTED_LANGUAGES, 1):
                    yield Button(
                        f"{index}. {_LANGUAGE_LABELS[language]}  ({language.value})",
                        id=f"lang-{language.value.lower()}",
                        classes="language-button",
                    )
            yield Static(
                tr("提示：按 Enter 确认当前聚焦的语言，按 Esc 退出向导。"),
                classes="hint footer-hint",
            )

    def on_mount(self) -> None:
        language = current_language()
        button = self.query_one(
            f"#lang-{language.value.lower()}", Button
        )
        button.focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        button_id = event.button.id or ""
        if button_id.startswith("lang-"):
            language = _LANGUAGE_BY_ID.get(button_id[len("lang-") :])
            if language is None:
                return
            self._select_language(language)

    def on_key(self, event: events.Key) -> None:
        char = event.character or ""
        if char in ("1", "2", "3", "4"):
            event.stop()
            event.prevent_default()
            index = int(char) - 1
            if index < len(SUPPORTED_LANGUAGES):
                self._select_language(SUPPORTED_LANGUAGES[index])

    def _select_language(self, language: Language) -> None:
        set_language(language)
        self.app.after_language_selected()

    def action_exit_wizard(self) -> None:
        self.app.exit(WizardOutcome(exit_code=0))


class ResumePromptScreen(WizardScreen):
    BINDINGS = [Binding("escape", "exit_wizard", "退出", show=False)]

    def __init__(self, session: Session) -> None:
        super().__init__()
        self._session = session

    def compose(self) -> ComposeResult:
        session = self._session
        with Vertical(classes="page"):
            yield Static(tr("发现未完成的会话"), classes="wizard-title")
            yield Static(
                tr("是否恢复上次会话？"), classes="wizard-subtitle"
            )
            detail = (
                f"{tr('会话名称：')}{_safe(session.name)}\n"
                f"{tr('状态：')}{_status_label(session.status)}  "
                f"{tr('阶段：')}{_phase_label(session.phase)}  "
                f"{tr('模式：')}{_mode_label(session.mode)}\n"
                f"{tr('最后修改：')}{format_timestamp(session.updated_at)}\n"
                f"{tr('源目录：')}{_safe(session.options.src) or tr('（未设置）')}\n"
                f"{tr('目标目录：')}{_safe(session.options.dst) or tr('（未设置）')}"
            )
            yield Static(detail, classes="session-detail", markup=False)
            with Horizontal(classes="actions"):
                yield Button(
                    tr("恢复上次会话"),
                    id="resume-last",
                    variant="primary",
                )
                yield Button(tr("新建会话"), id="new-session")
                yield Button(tr("管理会话"), id="manage-sessions")
                yield Button(tr("退出"), id="exit-wizard")

    def on_mount(self) -> None:
        self.query_one("#resume-last", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "resume-last":
            self.app.open_session(self._session)
        elif event.button.id == "new-session":
            self.app.show_new_session()
        elif event.button.id == "manage-sessions":
            self.app.show_sessions()
        else:
            self.app.exit(WizardOutcome(exit_code=0))

    def action_exit_wizard(self) -> None:
        self.app.exit(WizardOutcome(exit_code=0))


class HomeScreen(WizardScreen):
    BINDINGS = [Binding("escape", "exit_wizard", "退出", show=False)]

    def __init__(self, notice: str | None = None) -> None:
        super().__init__()
        self._notice = notice

    def compose(self) -> ComposeResult:
        with Vertical(classes="page"):
            yield Static(tr("qfs 同步向导"), classes="wizard-title")
            yield Static(
                tr("通过交互界面完成路径设置、预览与同步。"),
                classes="wizard-subtitle",
            )
            if self._notice:
                yield Static(
                    _safe_message(self._notice),
                    classes="warning",
                    markup=False,
                )
            with Horizontal(classes="actions"):
                yield Button(tr("新建会话"), id="home-new", variant="primary")
                yield Button(tr("管理会话"), id="home-manage")
                yield Button(tr("退出"), id="home-exit")

    def on_mount(self) -> None:
        self.query_one("#home-new", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "home-new":
            self.app.show_new_session()
        elif event.button.id == "home-manage":
            self.app.show_sessions()
        else:
            self.app.exit(WizardOutcome(exit_code=0))

    def action_exit_wizard(self) -> None:
        self.app.exit(WizardOutcome(exit_code=0))


class NewSessionScreen(WizardScreen):
    BINDINGS = [Binding("escape", "back", "返回", show=False)]

    def __init__(self) -> None:
        super().__init__()
        self._loading = True

    def compose(self) -> ComposeResult:
        with Vertical(classes="page"):
            yield Static(tr("新建向导会话"), classes="wizard-title")
            yield Static(
                tr("请选择向导模式并输入会话名称。"),
                classes="wizard-subtitle",
            )
            yield Label(tr("会话名称"), classes="field-label")
            yield Input(
                value=self.app.suggest_new_session_name(),
                placeholder=tr("会话名称"),
                id="new-name",
            )
            yield Label(tr("向导模式"), classes="field-label")
            yield Select(
                [
                    (tr("简易模式（仅路径）"), MODE_SIMPLE),
                    (tr("高级模式（全部选项）"), MODE_ADVANCED),
                ],
                value=MODE_SIMPLE,
                allow_blank=False,
                id="new-mode",
            )
            yield Static(
                tr(
                    "简易模式只需填写源/目标路径；高级模式额外提供排除规则、"
                    "镜像删除、重算、并行/重试、干跑等全部 sync 选项。"
                ),
                classes="hint",
            )
            yield Label("", id="new-error", classes="error", markup=False)
            with Horizontal(classes="actions"):
                yield Button(tr("返回"), id="new-back")
                yield Button(tr("创建并继续"), id="new-create", variant="primary")

    def on_mount(self) -> None:
        self._loading = False
        self.query_one("#new-name", Input).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "new-back":
            self.app.show_home()
            return
        if event.button.id != "new-create":
            return
        name_input = self.query_one("#new-name", Input)
        mode_select = self.query_one("#new-mode", Select)
        error_label = self.query_one("#new-error", Label)
        name = name_input.value.strip()
        error = validate_session_name(
            name, existing=self.app.store.list_sessions()
        )
        if error:
            error_label.update(_safe(error))
            return
        mode = mode_select.value
        if mode not in (MODE_SIMPLE, MODE_ADVANCED):
            mode = MODE_SIMPLE
        session = self.app.store.create(name=name, mode=mode)
        self.app.current_session = session
        self.app.switch_screen(ConfigScreen(session))

    def action_back(self) -> None:
        self.app.show_home()


def _remote_mode_label(mode: str) -> str:
    if mode == "ro":
        return tr("根权限：ro（仅哈希与只读预览，不能写入目标）")
    if mode == "rw":
        return tr("根权限：rw（可新建与覆盖文件，不能删除或处理冲突）")
    if mode == "full":
        return tr("根权限：full（允许删除、隔离与强制处理冲突）")
    if mode:
        return tr("根权限：未知（{mode}）").format(mode=mode)
    return tr("根权限：请选择允许根目录。")


class ConfigScreen(WizardScreen):
    BINDINGS = [Binding("escape", "to_sessions", "会话列表", show=False)]

    def __init__(self, session: Session) -> None:
        super().__init__()
        self._session = session
        self._loading = True
        self._peers: list[Peer] = []
        self._roots: list[dict[str, str]] = []
        self._roots_generation = 0
        if session.options.is_remote:
            self._peers = self._load_peers_safe()

    def _load_peers_safe(self) -> list[Peer]:
        try:
            return PeerStore(client_state_dir()).list()
        except Exception:
            return []

    def _peer_options(self) -> list[tuple[str, str]]:
        return [
            (
                f"{_safe(peer.name)} — {_safe(peer.endpoint_label)} "
                f"({_safe(peer.id[:12])})",
                peer.id,
            )
            for peer in self._peers
        ]

    def _root_options(self) -> list[tuple[str, str]]:
        return [
            (f"{_safe(root['alias'])}  [{root['mode']}]", root["alias"])
            for root in self._roots
            if isinstance(root.get("alias"), str)
            and isinstance(root.get("mode"), str)
        ]

    def compose(self) -> ComposeResult:
        session = self._session
        opts = session.options
        peer_values = [value for _, value in self._peer_options()]
        root_values = [value for _, value in self._root_options()]
        peer_value = (
            opts.remote_peer_id if opts.remote_peer_id in peer_values else None
        )
        root_value = (
            opts.remote_alias if opts.remote_alias in root_values else None
        )
        with Vertical(classes="page"):
            yield Static(
                tr("向导配置 — {name}").format(name=_safe(session.name)),
                classes="wizard-title",
            )
            with Horizontal(classes="field-row"):
                yield Label(tr("模式："), classes="inline-label")
                yield Select(
                    [
                        (tr("简易模式（仅路径）"), MODE_SIMPLE),
                        (tr("高级模式（全部选项）"), MODE_ADVANCED),
                    ],
                    value=session.mode,
                    allow_blank=False,
                    id="cfg-mode",
                )
                yield Label(tr("目标类型："), classes="inline-label")
                yield Select(
                    [
                        (tr("本地目录"), DST_LOCAL),
                        (tr("远端设备（已配对 agent）"), DST_REMOTE),
                    ],
                    value=opts.dst_type,
                    allow_blank=False,
                    id="cfg-dst-type",
                )
            with VerticalScroll(id="config-scroll"):
                yield Label(tr("源目录"), classes="field-label")
                with Horizontal(classes="field-row"):
                    yield Input(
                        value=opts.src,
                        placeholder=tr("源目录路径（必填，必须已存在）"),
                        id="src-input",
                    )
                    yield Button(tr("浏览…"), id="browse-src")
                with Vertical(id="local-dst-panel"):
                    yield Label(tr("目标目录"), classes="field-label")
                    with Horizontal(classes="field-row"):
                        yield Input(
                            value=opts.dst,
                            placeholder=tr("目标目录路径（必填，不存在时可创建）"),
                            id="dst-input",
                        )
                        yield Button(tr("浏览…"), id="browse-dst")
                with Vertical(id="remote-dst-panel"):
                    yield Label(tr("远端设备"), classes="field-label")
                    with Horizontal(classes="field-row"):
                        yield Select(
                            self._peer_options(),
                            value=peer_value if peer_value else Select.NULL,
                            allow_blank=True,
                            prompt=tr("选择已配对设备"),
                            id="cfg-remote-peer",
                        )
                        yield Button(tr("刷新"), id="btn-refresh-peers")
                        yield Button(tr("配对设备…"), id="btn-pair")
                    yield Static(
                        "",
                        id="remote-endpoint-label",
                        classes="session-detail",
                        markup=False,
                    )
                    yield Label(tr("允许根目录"), classes="field-label")
                    with Horizontal(classes="field-row"):
                        yield Select(
                            self._root_options(),
                            value=root_value if root_value else Select.NULL,
                            allow_blank=True,
                            prompt=tr("选择允许根目录"),
                            id="cfg-remote-alias",
                        )
                        yield Button(tr("刷新根"), id="btn-refresh-roots")
                        yield Button(tr("浏览目录…"), id="btn-browse-remote")
                    yield Static(
                        "",
                        id="remote-mode-label",
                        classes="session-detail",
                        markup=False,
                    )
                    yield Label(
                        tr("子路径（可选，仅限允许根内）"),
                        classes="field-label",
                    )
                    yield Input(
                        value=opts.remote_subpath,
                        placeholder=tr("例如 photos/2026（留空表示根目录）"),
                        id="remote-subpath-input",
                    )
                    yield Static(
                        "",
                        id="remote-status",
                        classes="hint",
                        markup=False,
                    )
                with Vertical(id="advanced"):
                    yield Label(
                        tr("排除规则（Git 风格，每行一条）"),
                        classes="field-label",
                    )
                    yield TextArea(
                        "\n".join(opts.excludes),
                        id="exclude-area",
                        soft_wrap=True,
                        show_line_numbers=False,
                        placeholder=tr(
                            "例如：*.tmp、build/、!build/keep.txt"
                        ),
                    )
                    yield Label(tr("同步选项"), classes="field-label")
                    with Vertical(id="option-checks"):
                        yield WizardCheckbox(
                            tr("镜像删除目标端多余项（--delete）"),
                            value=opts.delete,
                            id="opt-delete",
                        )
                        yield WizardCheckbox(
                            tr("允许处理类型冲突障碍（--force，需先启用 --delete）"),
                            value=opts.force,
                            id="opt-force",
                        )
                        yield WizardCheckbox(
                            tr(
                                "不隔离冲突项：直接删除且不可恢复"
                                "（--no-quarantine，需 --delete 与 --force）"
                            ),
                            value=opts.no_quarantine,
                            id="opt-no-quarantine",
                        )
                        yield WizardCheckbox(
                            tr("忽略缓存，强制重算全部哈希（--rehash）"),
                            value=opts.rehash,
                            id="opt-rehash",
                        )
                        yield WizardCheckbox(
                            tr("丢弃旧传输进度，从头开始（--no-resume）"),
                            value=opts.no_resume,
                            id="opt-no-resume",
                        )
                        yield WizardCheckbox(
                            tr("干跑：只生成哈希与预览，不写入目标（--dry-run）"),
                            value=opts.dry_run,
                            id="opt-dry-run",
                        )
                        yield WizardCheckbox(
                            tr(
                                "跳过删除确认（--yes；仅命令行生效，向导仍会确认）"
                            ),
                            value=opts.yes,
                            id="opt-yes",
                        )
                    with Horizontal(classes="field-row"):
                        yield Label(tr("并行上限："), classes="inline-label")
                        yield Input(
                            value="" if opts.jobs is None else str(opts.jobs),
                            placeholder=tr("留空=自动"),
                            restrict=r"[0-9]*",
                            id="jobs-input",
                        )
                        yield Label(tr("重试次数："), classes="inline-label")
                        yield Input(
                            value=str(opts.retries),
                            restrict=r"[0-9]*",
                            id="retries-input",
                        )
            yield Label("", id="cfg-error", classes="error", markup=False)
            yield Static(
                tr(
                    "提示：Enter/点击“生成计划”开始校验并重算哈希与计划；"
                    "Ctrl+E 暂停并退出；Esc 返回会话列表。"
                ),
                classes="hint footer-hint",
            )
            with Horizontal(classes="actions"):
                yield Button(tr("会话列表"), id="cfg-sessions")
                yield Button(tr("暂停并退出"), id="cfg-pause")
                yield Button(tr("生成计划"), id="cfg-next", variant="primary")

    def on_mount(self) -> None:
        self._loading = False
        self._apply_mode_visibility()
        self._apply_dst_type_visibility()
        self._sync_remote_labels()
        if self._session.options.is_remote:
            if not self._peers:
                self._set_remote_status(
                    tr("尚未配对任何设备，请先点击“配对设备…”。")
                )
            self._refresh_roots_async()
        if not self._session.options.src:
            self.query_one("#src-input", Input).focus()
        else:
            self.query_one("#cfg-next", Button).focus()

    def _apply_mode_visibility(self) -> None:
        advanced = self.query_one("#advanced")
        advanced.display = self._session.mode == MODE_ADVANCED

    def _apply_dst_type_visibility(self) -> None:
        remote = self._session.options.is_remote
        try:
            self.query_one("#local-dst-panel").display = not remote
            self.query_one("#remote-dst-panel").display = remote
        except Exception:
            pass

    def _save_silent(self) -> None:
        if self._loading:
            return
        self.app.save_session(self._session)

    def _set_error(self, message: str) -> None:
        self.query_one("#cfg-error", Label).update(_safe(message))

    def _set_remote_status(self, message: str) -> None:
        try:
            self.query_one("#remote-status", Static).update(
                _safe(message)
            )
        except Exception:
            pass

    def _current_peer(self) -> Peer | None:
        opts = self._session.options
        for peer in self._peers:
            if peer.id == opts.remote_peer_id:
                return peer
        return None

    def _sync_remote_labels(self) -> None:
        opts = self._session.options
        try:
            endpoint = self.query_one("#remote-endpoint-label", Static)
            mode_label = self.query_one("#remote-mode-label", Static)
        except Exception:
            return
        if not opts.is_remote:
            endpoint.update("")
            mode_label.update("")
            return
        peer = self._current_peer()
        if opts.remote_peer_id:
            name = opts.remote_peer_name or (peer.name if peer else "")
            endpoint_text = f"{opts.remote_host}:{opts.remote_port}"
            if opts.remote_host and ":" in opts.remote_host:
                endpoint_text = f"[{opts.remote_host}]:{opts.remote_port}"
            if name:
                endpoint.update(
                    _safe_message(
                        tr(
                            "远端：{name}（{endpoint}）\n设备指纹：{peer_id}"
                        ).format(
                            name=_safe(name),
                            endpoint=_safe(endpoint_text),
                            peer_id=_safe(opts.remote_peer_id),
                        )
                    )
                )
            else:
                endpoint.update(
                    _safe_message(
                        tr("远端：{endpoint}\n设备指纹：{peer_id}").format(
                            endpoint=_safe(endpoint_text),
                            peer_id=_safe(opts.remote_peer_id),
                        )
                    )
                )
        else:
            endpoint.update(tr("尚未选择已配对设备。"))
        mode_label.update(
            _remote_mode_label(opts.remote_mode)
            if opts.remote_alias
            else _remote_mode_label("")
        )

    def _refresh_peers_ui(self, *, select_id: str | None = None) -> None:
        was_loading = self._loading
        self._loading = True
        try:
            self._peers = self._load_peers_safe()
            select = self.query_one("#cfg-remote-peer", Select)
            select.set_options(self._peer_options())
            target_id = select_id or self._session.options.remote_peer_id
            if target_id and any(
                peer.id == target_id for peer in self._peers
            ):
                select.value = target_id
            else:
                try:
                    select.value = Select.NULL
                except Exception:
                    pass
        finally:
            self._loading = was_loading

    def _refresh_roots_async(self) -> None:
        opts = self._session.options
        peer = self._current_peer()
        self._roots_generation += 1
        generation = self._roots_generation
        if peer is None:
            self._roots = []
            self._apply_roots_ui()
            return
        self._roots = []
        self._apply_roots_ui()
        if not self._loading:
            self._set_remote_status(tr("正在读取远端允许根目录…"))
        peer_id = peer.id
        target = RemoteTarget(host=peer.host, port=peer.port, alias="probe")

        def work() -> None:
            try:
                with RemoteSession(target) as session:
                    roots = remote_roots(session)
            except BaseException as exc:
                message = str(exc) or type(exc).__name__
                self._call_ui(
                    self._on_roots_failed, peer_id, generation, message
                )
            else:
                self._call_ui(
                    self._on_roots_loaded, peer_id, generation, roots
                )

        threading.Thread(
            target=work, name="qfs-wizard-roots", daemon=True
        ).start()

    def _call_ui(self, callback: Any, *args: Any) -> None:
        try:
            self.app.call_from_thread(callback, *args)
        except Exception:
            pass

    def _apply_roots_ui(self) -> None:
        was_loading = self._loading
        self._loading = True
        try:
            select = self.query_one("#cfg-remote-alias", Select)
            select.set_options(self._root_options())
            opts = self._session.options
            aliases = [root["alias"] for root in self._roots]
            if opts.remote_alias in aliases:
                select.value = opts.remote_alias
            else:
                try:
                    select.value = Select.NULL
                except Exception:
                    pass
        except Exception:
            pass
        finally:
            self._loading = was_loading
        self._sync_remote_labels()

    def _on_roots_loaded(
        self,
        peer_id: str,
        generation: int,
        roots: list[dict[str, str]],
    ) -> None:
        opts = self._session.options
        if generation != self._roots_generation or opts.remote_peer_id != peer_id:
            return
        self._roots = [
            root
            for root in roots
            if isinstance(root.get("alias"), str)
            and isinstance(root.get("mode"), str)
        ]
        was_loading = self._loading
        self._loading = True
        try:
            select = self.query_one("#cfg-remote-alias", Select)
            select.set_options(self._root_options())
            aliases = [root["alias"] for root in self._roots]
            if opts.remote_alias in aliases:
                chosen = opts.remote_alias
            elif self._roots:
                chosen = self._roots[0]["alias"]
            else:
                chosen = ""
            if chosen:
                select.value = chosen
                opts.remote_alias = chosen
                opts.remote_mode = next(
                    root["mode"]
                    for root in self._roots
                    if root["alias"] == chosen
                )
            else:
                try:
                    select.value = Select.NULL
                except Exception:
                    pass
                opts.remote_alias = ""
                opts.remote_mode = ""
                opts.remote_subpath = ""
        finally:
            self._loading = was_loading
        self._sync_remote_labels()
        if self._roots:
            self._set_remote_status(
                tr("已读取 {count} 个允许根目录。").format(
                    count=len(self._roots)
                )
            )
            if not opts.remote_subpath:
                try:
                    field = self.query_one("#remote-subpath-input", Input)
                    self._loading = True
                    try:
                        field.value = ""
                    finally:
                        self._loading = False
                except Exception:
                    pass
        else:
            self._set_remote_status(tr("该远端设备没有配置允许根目录。"))
        self._save_silent()

    def _on_roots_failed(
        self, peer_id: str, generation: int, message: str
    ) -> None:
        opts = self._session.options
        if generation != self._roots_generation or opts.remote_peer_id != peer_id:
            return
        self._roots = []
        self._apply_roots_ui()
        self._set_remote_status(
            tr("读取远端允许根目录失败：{error}").format(error=message)
        )

    def on_select_changed(self, event: Select.Changed) -> None:
        if self._loading:
            event.stop()
            return
        select_id = event.select.id
        opts = self._session.options
        if select_id == "cfg-mode":
            value = event.value
            if value == self._session.mode:
                event.stop()
                return
            if value in (MODE_SIMPLE, MODE_ADVANCED):
                self._session.mode = value
                self._apply_mode_visibility()
                self._save_silent()
            event.stop()
            return
        if select_id == "cfg-dst-type":
            value = event.value
            if value == opts.dst_type:
                event.stop()
                return
            if value in (DST_LOCAL, DST_REMOTE):
                opts.dst_type = value
                self._apply_dst_type_visibility()
                if value == DST_REMOTE:
                    self._refresh_peers_ui()
                    if not self._peers:
                        self._set_remote_status(
                            tr("尚未配对任何设备，请先点击“配对设备…”。")
                        )
                    else:
                        self._refresh_roots_async()
                self._set_error("")
                self._save_silent()
            event.stop()
            return
        if select_id == "cfg-remote-peer":
            value = event.value
            if (value if isinstance(value, str) else "") == opts.remote_peer_id:
                event.stop()
                return
            peer = (
                next((p for p in self._peers if p.id == value), None)
                if isinstance(value, str)
                else None
            )
            if peer is None:
                opts.remote_peer_id = ""
                opts.remote_peer_name = ""
                opts.remote_host = ""
                opts.remote_port = 7443
                opts.remote_alias = ""
                opts.remote_subpath = ""
                opts.remote_mode = ""
                self._roots = []
                self._apply_roots_ui()
            else:
                opts.remote_peer_id = peer.id
                opts.remote_peer_name = peer.name
                opts.remote_host = peer.host
                opts.remote_port = peer.port
                opts.remote_alias = ""
                opts.remote_subpath = ""
                opts.remote_mode = ""
                self._roots = []
                self._apply_roots_ui()
                self._refresh_roots_async()
            self._sync_remote_labels()
            self._set_error("")
            self._save_silent()
            event.stop()
            return
        if select_id == "cfg-remote-alias":
            value = event.value
            if (value if isinstance(value, str) else "") == opts.remote_alias:
                event.stop()
                return
            if isinstance(value, str) and value:
                opts.remote_alias = value
                opts.remote_mode = next(
                    (
                        root["mode"]
                        for root in self._roots
                        if root["alias"] == value
                    ),
                    "",
                )
            else:
                opts.remote_alias = ""
                opts.remote_mode = ""
            opts.remote_subpath = ""
            try:
                field = self.query_one("#remote-subpath-input", Input)
                self._loading = True
                try:
                    field.value = ""
                finally:
                    self._loading = False
            except Exception:
                pass
            self._sync_remote_labels()
            self._set_error("")
            self._save_silent()
            event.stop()

    def on_input_changed(self, event: Input.Changed) -> None:
        if self._loading:
            return
        input_id = event.input.id
        opts = self._session.options
        if input_id == "src-input":
            opts.src = event.value
        elif input_id == "dst-input":
            opts.dst = event.value
        elif input_id == "remote-subpath-input":
            opts.remote_subpath = event.value.strip()
        elif input_id == "jobs-input":
            raw = event.value.strip()
            opts.jobs = int(raw) if raw.isdigit() and int(raw) > 0 else None
        elif input_id == "retries-input":
            raw = event.value.strip()
            opts.retries = int(raw) if raw.isdigit() else 3
        else:
            return
        self._set_error("")
        self._save_silent()

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if self._loading or event.text_area.id != "exclude-area":
            return
        lines = [
            line.rstrip()
            for line in event.text_area.text.splitlines()
            if line.rstrip()
        ]
        self._session.options.excludes = lines
        self._set_error("")
        self._save_silent()

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        if self._loading:
            return
        mapping = {
            "opt-delete": "delete",
            "opt-force": "force",
            "opt-no-quarantine": "no_quarantine",
            "opt-rehash": "rehash",
            "opt-no-resume": "no_resume",
            "opt-dry-run": "dry_run",
            "opt-yes": "yes",
        }
        attr = mapping.get(event.checkbox.id)
        if attr is None:
            return
        setattr(self._session.options, attr, bool(event.value))
        self._set_error("")
        self._save_silent()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        button_id = event.button.id
        if button_id == "browse-src":
            self._browse("src-input", tr("选择源目录"))
        elif button_id == "browse-dst":
            self._browse("dst-input", tr("选择目标目录"))
        elif button_id == "cfg-pause":
            self.app.pause_and_exit(self._session)
        elif button_id == "cfg-sessions":
            self.app.show_sessions()
        elif button_id == "cfg-next":
            self._submit()
        elif button_id == "btn-pair":
            self.app.push_screen(
                PairingScreen(), callback=self._after_pair
            )
        elif button_id == "btn-refresh-peers":
            self._refresh_peers_ui()
            if not self._peers:
                self._set_remote_status(
                    tr("尚未配对任何设备，请先点击“配对设备…”。")
                )
            else:
                self._refresh_roots_async()
        elif button_id == "btn-refresh-roots":
            self._refresh_roots_async()
        elif button_id == "btn-browse-remote":
            self._browse_remote()

    def _after_pair(self, peer: Peer | None) -> None:
        if peer is None:
            return
        opts = self._session.options
        opts.dst_type = DST_REMOTE
        opts.remote_peer_id = peer.id
        opts.remote_peer_name = peer.name
        opts.remote_host = peer.host
        opts.remote_port = peer.port
        opts.remote_alias = ""
        opts.remote_subpath = ""
        opts.remote_mode = ""
        self._refresh_peers_ui(select_id=peer.id)
        self._apply_dst_type_visibility()
        self._sync_remote_labels()
        self._set_error("")
        self._set_remote_status(
            tr("配对成功：{name}（{endpoint}）").format(
                name=peer.name, endpoint=peer.endpoint_label
            )
        )
        self._save_silent()
        self._refresh_roots_async()

    def _browse_remote(self) -> None:
        opts = self._session.options
        peer = self._current_peer()
        if peer is None:
            self._set_remote_status(
                tr("请选择已配对设备，或先配对设备。")
            )
            return
        if not opts.remote_alias:
            self._set_remote_status(tr("请选择远端允许根目录。"))
            return
        self.app.push_screen(
            RemoteBrowserScreen(
                host=opts.remote_host,
                port=opts.remote_port,
                alias=opts.remote_alias,
                initial=opts.remote_subpath,
            ),
            callback=self._after_remote_browse,
        )

    def _after_remote_browse(self, subpath: str | None) -> None:
        if subpath is None:
            return
        self._session.options.remote_subpath = subpath
        try:
            field = self.query_one("#remote-subpath-input", Input)
            self._loading = True
            try:
                field.value = subpath
            finally:
                self._loading = False
        except Exception:
            pass
        self._set_error("")
        self._save_silent()

    def _browse(self, target_input_id: str, title: str) -> None:
        current = self.query_one(f"#{target_input_id}", Input).value.strip()
        self.app.push_screen(
            DirectoryBrowserScreen(title=title, initial=current),
            callback=lambda path: self._after_browse(
                target_input_id, path
            ),
        )

    def _after_browse(self, target_input_id: str, path: Path | None) -> None:
        if path is None:
            return
        target = self.query_one(f"#{target_input_id}", Input)
        self._loading = True
        try:
            target.value = str(path)
        finally:
            self._loading = False
        self._session.options.src = self.query_one(
            "#src-input", Input
        ).value.strip()
        self._session.options.dst = self.query_one(
            "#dst-input", Input
        ).value.strip()
        self._set_error("")
        self._save_silent()

    def _read_form(self) -> tuple[SessionOptions, str | None]:
        opts = self._session.options
        opts.src = self.query_one("#src-input", Input).value.strip()
        opts.dst = self.query_one("#dst-input", Input).value.strip()
        opts.excludes = [
            line.rstrip()
            for line in self.query_one(
                "#exclude-area", TextArea
            ).text.splitlines()
            if line.rstrip()
        ]
        opts.delete = self.query_one("#opt-delete", Checkbox).value
        opts.force = self.query_one("#opt-force", Checkbox).value
        opts.no_quarantine = self.query_one(
            "#opt-no-quarantine", Checkbox
        ).value
        opts.rehash = self.query_one("#opt-rehash", Checkbox).value
        opts.no_resume = self.query_one(
            "#opt-no-resume", Checkbox
        ).value
        opts.dry_run = self.query_one("#opt-dry-run", Checkbox).value
        opts.yes = self.query_one("#opt-yes", Checkbox).value

        jobs_raw = self.query_one("#jobs-input", Input).value.strip()
        retries_raw = self.query_one("#retries-input", Input).value.strip()
        error: str | None = None
        if self._session.mode == MODE_ADVANCED:
            if opts.force and not opts.delete:
                error = tr("--force 只能与 --delete 一起使用。")
            if (
                error is None
                and opts.no_quarantine
                and not (opts.delete and opts.force)
            ):
                error = tr(
                    "--no-quarantine 需要与 --delete --force 一起使用。"
                )
            if error is None and jobs_raw:
                if not jobs_raw.isdigit() or int(jobs_raw) < 1:
                    error = tr("并行上限必须是正整数，或留空表示自动。")
                else:
                    opts.jobs = int(jobs_raw)
            elif error is None:
                opts.jobs = None
            if error is None:
                if not retries_raw.isdigit():
                    error = tr("重试次数必须是非负整数。")
                else:
                    opts.retries = int(retries_raw)
        else:
            if jobs_raw.isdigit() and int(jobs_raw) > 0:
                opts.jobs = int(jobs_raw)
            else:
                opts.jobs = None
            opts.retries = (
                int(retries_raw) if retries_raw.isdigit() else 3
            )
        if error is not None:
            return opts, error
        if not opts.src:
            return opts, tr("请填写源目录路径。")
        if opts.is_remote:
            peer_sel = self.query_one("#cfg-remote-peer", Select).value
            if isinstance(peer_sel, str) and peer_sel:
                peer = next(
                    (p for p in self._peers if p.id == peer_sel), None
                )
                if peer is not None:
                    opts.remote_peer_id = peer.id
                    opts.remote_peer_name = peer.name
                    opts.remote_host = peer.host
                    opts.remote_port = peer.port
            alias_sel = self.query_one("#cfg-remote-alias", Select).value
            if isinstance(alias_sel, str) and alias_sel:
                opts.remote_alias = alias_sel
                opts.remote_mode = next(
                    (
                        root["mode"]
                        for root in self._roots
                        if root["alias"] == alias_sel
                    ),
                    opts.remote_mode,
                )
            opts.remote_subpath = self.query_one(
                "#remote-subpath-input", Input
            ).value.strip()
            if not opts.remote_peer_id or not opts.remote_host:
                return opts, tr("请选择已配对设备，或先配对设备。")
            if not opts.remote_alias:
                return opts, tr("请选择远端允许根目录。")
            try:
                validate_alias(opts.remote_alias)
                validate_subpath(opts.remote_subpath)
            except UsageError as exc:
                return opts, str(exc)
        else:
            if not opts.dst:
                return opts, tr("请填写目标目录路径。")
        return opts, None

    def _normalized_paths(
        self, opts: SessionOptions
    ) -> tuple[Path, Path]:
        src_path = Path(os.path.abspath(os.path.expanduser(opts.src)))
        dst_path = Path(os.path.abspath(os.path.expanduser(opts.dst)))
        return src_path, dst_path

    def _submit(self) -> None:
        opts, error = self._read_form()
        self._save_silent()
        if error is not None:
            self._set_error(error)
            return
        if opts.is_remote:
            try:
                src = validate_root(
                    Path(os.path.abspath(os.path.expanduser(opts.src)))
                )
                parse_remote_target(opts.remote_uri())
            except QfsError as exc:
                self._set_error(str(exc))
                return
            opts.src = str(src)
            self._session.phase = PHASE_PREVIEW
            self._session.last_error = None
            self.app.save_session(self._session)
            self.app.switch_screen(PrepareScreen(self._session))
            return
        src_path, dst_path = self._normalized_paths(opts)
        try:
            src = validate_root(src_path)
        except QfsError as exc:
            self._set_error(str(exc))
            return
        if os.path.lexists(dst_path):
            try:
                dst = validate_root(dst_path)
                ensure_roots_distinct(src, dst)
            except QfsError as exc:
                self._set_error(str(exc))
                return
            self._begin_planning(src, dst)
            return
        try:
            ensure_roots_distinct(src, dst_path)
        except QfsError as exc:
            self._set_error(str(exc))
            return
        message = tr(
            "目标目录不存在：{path}\n是否自动创建该目录并继续？"
        ).format(path=dst_path)
        self.app.push_screen(
            ConfirmModal(
                title=tr("创建目标目录"),
                message=message,
                confirm_label=tr("创建并继续"),
                cancel_label=tr("取消"),
            ),
            callback=lambda ok: self._after_create_target(
                ok, src, dst_path
            ),
        )

    def _after_create_target(
        self, confirmed: bool | None, src: Path, dst_path: Path
    ) -> None:
        if not confirmed:
            return
        try:
            dst_path.mkdir(parents=True, exist_ok=True)
            dst = validate_root(dst_path)
            ensure_roots_distinct(src, dst)
        except (OSError, QfsError) as exc:
            self._set_error(str(exc))
            return
        self._begin_planning(src, dst)

    def _begin_planning(self, src: Path, dst: Path) -> None:
        opts = self._session.options
        opts.src = str(src)
        opts.dst = str(dst)
        self._loading = True
        try:
            self.query_one("#src-input", Input).value = str(src)
            self.query_one("#dst-input", Input).value = str(dst)
        finally:
            self._loading = False
        self._session.phase = PHASE_PREVIEW
        self._session.last_error = None
        self.app.save_session(self._session)
        self.app.switch_screen(PrepareScreen(self._session))

    def action_to_sessions(self) -> None:
        self.app.show_sessions()


class PairingScreen(ModalScreen[Peer | None]):
    BINDINGS = [Binding("escape", "cancel", "取消", show=False)]

    def __init__(self) -> None:
        super().__init__()
        self._working = False

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box wide-modal"):
            yield Static(tr("配对远端设备"), classes="wizard-title")
            yield Label(tr("主机地址"), classes="field-label")
            yield Input(
                placeholder=tr("例如 192.168.1.20 或 127.0.0.1"),
                id="pair-host",
            )
            with Horizontal(classes="field-row"):
                yield Label(tr("端口"), classes="inline-label")
                yield Input(
                    value="7443",
                    restrict=r"[0-9]*",
                    id="pair-port",
                )
                yield Label(tr("设备名称（可选）"), classes="inline-label")
                yield Input(
                    placeholder=tr("留空则使用主机名"),
                    id="pair-name",
                )
            yield Label(tr("一次性配对码"), classes="field-label")
            yield Input(
                placeholder=tr("在 agent 终端按 P 显示的一次性码"),
                password=True,
                id="pair-code",
            )
            yield Static("", id="pair-status", classes="hint", markup=False)
            yield Label("", id="pair-error", classes="error", markup=False)
            yield Static(
                tr(
                    "配对码一次性有效且短时过期；配对时会在 TLS 通道内校验双方证书。"
                ),
                classes="hint",
            )
            with Horizontal(classes="modal-actions"):
                yield Button(tr("取消"), id="pair-cancel")
                yield Button(
                    tr("配对"), id="pair-start", variant="primary"
                )

    def on_mount(self) -> None:
        self.query_one("#pair-host", Input).focus()

    def _set_error(self, message: str) -> None:
        self.query_one("#pair-error", Label).update(_safe(message))

    def _set_status(self, message: str) -> None:
        self.query_one("#pair-status", Static).update(_safe(message))

    def _set_busy(self, busy: bool) -> None:
        self._working = busy
        for widget_id in (
            "#pair-host",
            "#pair-port",
            "#pair-name",
            "#pair-code",
            "#pair-start",
            "#pair-cancel",
        ):
            try:
                self.query_one(widget_id).disabled = busy
            except Exception:
                pass

    def _start(self) -> None:
        if self._working:
            return
        host = self.query_one("#pair-host", Input).value.strip()
        port_raw = self.query_one("#pair-port", Input).value.strip()
        name = self.query_one("#pair-name", Input).value.strip()
        code = self.query_one("#pair-code", Input).value.strip()
        self._set_error("")
        if not host:
            self._set_error(tr("请输入主机地址。"))
            return
        if not port_raw.isdigit() or not (1 <= int(port_raw) <= 65535):
            self._set_error(tr("请输入有效端口（1-65535）。"))
            return
        if not code:
            self._set_error(tr("请输入一次性配对码。"))
            return
        port = int(port_raw)
        self._set_busy(True)
        self._set_status(tr("正在配对…"))

        def work() -> None:
            try:
                peer = pair_with_agent(
                    host,
                    port,
                    code,
                    client_state_dir_path=client_state_dir(),
                    name=name or host,
                )
            except BaseException as exc:
                message = str(exc) or type(exc).__name__
                self._call_ui(self._on_failed, message)
            else:
                self._call_ui(self._on_success, peer)

        threading.Thread(
            target=work, name="qfs-wizard-pair", daemon=True
        ).start()

    def _call_ui(self, callback: Any, *args: Any) -> None:
        try:
            self.app.call_from_thread(callback, *args)
        except Exception:
            pass

    def _on_success(self, peer: Peer) -> None:
        self._set_busy(False)
        self.dismiss(peer)

    def _on_failed(self, message: str) -> None:
        self._set_busy(False)
        self._set_status("")
        self._set_error(tr("配对失败：{error}").format(error=message))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._start()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "pair-start":
            self._start()
        elif event.button.id == "pair-cancel":
            if not self._working:
                self.dismiss(None)

    def action_cancel(self) -> None:
        if not self._working:
            self.dismiss(None)


class RemoteBrowserScreen(ModalScreen[str | None]):
    BINDINGS = [Binding("escape", "cancel", "取消", show=False)]

    def __init__(
        self,
        *,
        host: str,
        port: int,
        alias: str,
        initial: str = "",
    ) -> None:
        super().__init__()
        self._host = host
        self._port = port
        self._alias = alias
        self._current = initial
        self._entries: list[dict[str, str]] = []
        self._next_cursor: str | None = None
        self._busy = False

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box wide-modal"):
            yield Static(
                tr("选择远端目录 — {alias}（仅限允许根内）").format(
                    alias=_safe(self._alias)
                ),
                classes="wizard-title",
            )
            yield Static(
                tr("当前子路径：{path}").format(
                    path=_safe(self._current) or tr("（根目录）")
                ),
                id="rbrowse-current",
                classes="session-detail",
                markup=False,
            )
            with Horizontal(classes="field-row"):
                yield Input(
                    value=self._current,
                    placeholder=tr("输入允许根内的相对子路径后按 Enter"),
                    id="rbrowse-path",
                )
                yield Button(tr("转到"), id="rbrowse-go")
                yield Button(tr("上一级"), id="rbrowse-up")
                yield Button(tr("根目录"), id="rbrowse-root")
            yield VerticalScroll(id="rbrowse-box")
            yield Label("", id="rbrowse-error", classes="error", markup=False)
            yield Static(
                tr("只显示当前远端目录内容；单击目录进入，不能浏览允许根之外。"),
                classes="hint",
            )
            with Horizontal(classes="modal-actions"):
                yield Button(tr("取消"), id="rbrowse-cancel")
                yield Button(
                    tr("选择当前目录"),
                    id="rbrowse-select",
                    variant="primary",
                )

    async def on_mount(self) -> None:
        await self._load(self._current)

    def _target(self, subpath: str) -> RemoteTarget:
        return RemoteTarget(
            host=self._host,
            port=self._port,
            alias=self._alias,
            subpath=subpath,
        )

    def _fetch_page(
        self, subpath: str, cursor: str | None = None
    ) -> tuple[list[dict[str, str]], str | None]:
        target = self._target(subpath)
        with RemoteSession(target) as session:
            return remote_list_dir_page(
                session,
                target,
                limit=DIR_LIST_PAGE_LIMIT,
                cursor=cursor,
            )

    def _fetch(self, subpath: str) -> list[dict[str, str]]:
        entries, _next_cursor = self._fetch_page(subpath)
        return entries

    @staticmethod
    def _clean_entries(entries: list[dict[str, str]]) -> list[dict[str, str]]:
        return [
            entry
            for entry in entries
            if isinstance(entry, dict)
            and isinstance(entry.get("name"), str)
            and isinstance(entry.get("kind"), str)
        ]

    def _set_error(self, message: str) -> None:
        self.query_one("#rbrowse-error", Label).update(_safe(message))

    async def _render_entries(self, box: VerticalScroll) -> None:
        if not self._entries:
            await box.mount(Static(tr("此目录为空。")))
            return
        kind_labels = {
            "dir": tr("目录"),
            "file": tr("文件"),
            "special": tr("特殊项"),
        }
        for index, entry in enumerate(self._entries):
            kind = entry["kind"]
            label = (
                f"[{kind_labels.get(kind, kind)}] {_safe(entry['name'])}"
            )
            await box.mount(
                Button(label, id=f"rb-entry-{index}", classes="rbrowse-entry")
            )
        if self._next_cursor:
            await box.mount(
                Static(
                    tr(
                        "已显示 {count} 项，仍有更多目录项；"
                        "点击“加载更多”继续。"
                    ).format(count=len(self._entries))
                )
            )
            await box.mount(
                Button(tr("加载更多"), id="rbrowse-more", classes="rbrowse-entry")
            )

    async def _load(self, subpath: str) -> None:
        if self._busy:
            return
        try:
            clean = validate_subpath(subpath.strip().strip("/"))
        except UsageError as exc:
            self._set_error(str(exc))
            return
        self._busy = True
        self._set_error("")
        box = self.query_one("#rbrowse-box", VerticalScroll)
        await box.remove_children()
        await box.mount(Static(tr("正在读取远端目录…")))
        try:
            entries, next_cursor = await asyncio.to_thread(
                self._fetch_page, clean
            )
        except BaseException as exc:
            message = str(exc) or type(exc).__name__
            self._entries = []
            self._next_cursor = None
            await box.remove_children()
            await box.mount(
                Static(
                    _safe_message(
                        tr("读取远端目录失败：{error}").format(
                            error=_safe(message)
                        )
                    ),
                    classes="warning",
                )
            )
            self._set_error(message)
            self._busy = False
            return
        self._busy = False
        self._current = clean
        self._entries = self._clean_entries(entries)
        self._next_cursor = next_cursor
        self.query_one("#rbrowse-current", Static).update(
            tr("当前子路径：{path}").format(
                path=_safe(self._current) or tr("（根目录）")
            )
        )
        field = self.query_one("#rbrowse-path", Input)
        field.value = self._current
        await box.remove_children()
        await self._render_entries(box)

    async def _load_more(self) -> None:
        if self._busy or not self._next_cursor:
            return
        cursor = self._next_cursor
        self._busy = True
        self._set_error("")
        box = self.query_one("#rbrowse-box", VerticalScroll)
        try:
            entries, next_cursor = await asyncio.to_thread(
                self._fetch_page, self._current, cursor
            )
        except BaseException as exc:
            self._set_error(str(exc) or type(exc).__name__)
            self._busy = False
            return
        self._busy = False
        self._entries.extend(self._clean_entries(entries))
        self._next_cursor = (
            None if next_cursor == cursor else next_cursor
        )
        await box.remove_children()
        await self._render_entries(box)

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "rbrowse-path":
            event.stop()
            await self._load(event.input.value)

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        button_id = event.button.id or ""
        if button_id.startswith("rb-entry-"):
            try:
                index = int(button_id[len("rb-entry-") :])
            except ValueError:
                return
            if index < 0 or index >= len(self._entries):
                return
            entry = self._entries[index]
            if entry["kind"] != "dir":
                self._set_error(tr("只能进入目录。"))
                return
            child = (
                f"{self._current}/{entry['name']}"
                if self._current
                else entry["name"]
            )
            await self._load(child)
            return
        if button_id == "rbrowse-more":
            await self._load_more()
            return
        if button_id == "rbrowse-go":
            await self._load(self.query_one("#rbrowse-path", Input).value)
        elif button_id == "rbrowse-up":
            if not self._current:
                return
            parent = self._current.rsplit("/", 1)[0] if "/" in self._current else ""
            await self._load(parent)
        elif button_id == "rbrowse-root":
            await self._load("")
        elif button_id == "rbrowse-cancel":
            self.dismiss(None)
        elif button_id == "rbrowse-select":
            raw = self.query_one("#rbrowse-path", Input).value.strip().strip("/")
            try:
                clean = validate_subpath(raw)
            except UsageError as exc:
                self._set_error(str(exc))
                return
            if clean == self._current:
                self.dismiss(clean)
                return
            self._busy = True
            self._set_error("")
            try:
                entries = await asyncio.to_thread(self._fetch, clean)
            except BaseException as exc:
                message = str(exc) or type(exc).__name__
                self._set_error(message)
                self._busy = False
                return
            self._busy = False
            self._current = clean
            self._entries = [
                entry
                for entry in entries
                if isinstance(entry, dict)
                and isinstance(entry.get("name"), str)
                and isinstance(entry.get("kind"), str)
            ]
            self.dismiss(clean)

    def action_cancel(self) -> None:
        if not self._busy:
            self.dismiss(None)


class DirectoryBrowserScreen(ModalScreen[Path | None]):
    BINDINGS = [Binding("escape", "cancel", "取消", show=False)]

    def __init__(self, *, title: str, initial: str = "") -> None:
        super().__init__()
        self._title = title
        initial_path: Path | None = None
        if initial:
            candidate = Path(os.path.abspath(os.path.expanduser(initial)))
            if candidate.is_dir():
                initial_path = candidate
            elif candidate.parent.is_dir():
                initial_path = candidate.parent
        if initial_path is None:
            cwd = Path.cwd()
            initial_path = cwd if cwd.is_dir() else Path.home()
            if not initial_path.is_dir():
                initial_path = Path(Path.cwd().anchor or "/")
        self._current_dir = initial_path
        self._loading = True

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box wide-modal"):
            yield Static(self._title, classes="wizard-title")
            with Horizontal(classes="field-row"):
                yield Input(
                    value=str(self._current_dir),
                    placeholder=tr("输入目录路径后按 Enter 或点击“转到”"),
                    id="browse-path",
                )
                yield Button(tr("转到"), id="browse-go")
                yield Button(tr("上一级"), id="browse-up")
            yield VerticalScroll(id="tree-box")
            yield Label("", id="browse-error", classes="error", markup=False)
            yield Static(
                tr(
                    "在目录树中单击目录可展开并选中；点击“选择当前目录”确认。"
                    "可输入不存在的目标路径后直接确认，向导会询问是否创建。"
                ),
                classes="hint",
            )
            with Horizontal(classes="modal-actions"):
                yield Button(tr("取消"), id="browse-cancel")
                yield Button(
                    tr("选择当前目录"),
                    id="browse-select",
                    variant="primary",
                )

    async def on_mount(self) -> None:
        self._loading = False
        await self._load_path(self._current_dir)
        self.query_one("#browse-path", Input).focus()

    async def _load_path(self, path: Path) -> None:
        box = self.query_one("#tree-box", VerticalScroll)
        await box.remove_children()
        tree = DirectoryTree(path, id="dir-tree")
        await box.mount(tree)
        self._current_dir = path
        path_input = self.query_one("#browse-path", Input)
        self._loading = True
        try:
            path_input.value = str(path)
        finally:
            self._loading = False
        self.query_one("#browse-error", Label).update("")

    def _set_error(self, message: str) -> None:
        self.query_one("#browse-error", Label).update(_safe(message))

    def _resolve_input_path(self) -> Path | None:
        raw = self.query_one("#browse-path", Input).value.strip()
        if not raw:
            self._set_error(tr("请输入目录路径。"))
            return None
        path = Path(os.path.abspath(os.path.expanduser(raw)))
        return path

    async def _go_to_input(self) -> None:
        path = self._resolve_input_path()
        if path is None:
            return
        if not path.exists() or not path.is_dir():
            self._set_error(
                tr("目录不存在或不是目录：{path}").format(path=path)
            )
            return
        await self._load_path(path)

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "browse-path":
            event.stop()
            await self._go_to_input()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        button_id = event.button.id
        if button_id == "browse-go":
            await self._go_to_input()
        elif button_id == "browse-up":
            parent = self._current_dir.parent
            if parent != self._current_dir and parent.is_dir():
                await self._load_path(parent)
        elif button_id == "browse-cancel":
            self.dismiss(None)
        elif button_id == "browse-select":
            path = self._resolve_input_path()
            if path is None:
                return
            if os.path.lexists(path) and not path.is_dir():
                self._set_error(
                    tr("路径已存在但不是目录：{path}").format(path=path)
                )
                return
            self.dismiss(path)

    def on_directory_tree_directory_selected(
        self, event: DirectoryTree.DirectorySelected
    ) -> None:
        path = Path(event.path)
        self._current_dir = path
        self._loading = True
        try:
            self.query_one("#browse-path", Input).value = str(path)
        finally:
            self._loading = False
        self._set_error("")

    def action_cancel(self) -> None:
        self.dismiss(None)


class PrepareScreen(WizardScreen):
    BINDINGS = [
        Binding("ctrl+x", "temp_exit", "临时退出", show=False, priority=True)
    ]

    def __init__(
        self,
        session: Session,
        notice: str | None = None,
        *,
        auto_execute: bool = False,
    ) -> None:
        super().__init__()
        self._session = session
        self._notice = notice
        self._auto_execute = auto_execute
        self._tracker = _HashTracker()
        self._cancel_event = threading.Event()
        self._temp_exit = False
        self._done = False
        self._worker: threading.Thread | None = None
        self._logs: list[str] = []

    def compose(self) -> ComposeResult:
        with Vertical(classes="page progress-page"):
            yield Static(
                tr("正在计算哈希与计划 — {name}").format(
                    name=_safe(self._session.name)
                ),
                classes="wizard-title",
            )
            yield Static(tr("准备扫描目录…"), id="hash-view")
            yield Label("", id="hash-hint", classes="hint")
            with Horizontal(classes="actions"):
                yield Button(
                    tr("临时退出（Ctrl+X）"), id="hash-exit"
                )

    def on_mount(self) -> None:
        self.query_one("#hash-hint", Label).update(
            tr("哈希在任务边界停止；会话已保存，可稍后恢复。")
        )
        self.set_interval(0.1, self._tick)
        self.query_one("#hash-exit", Button).focus()
        self._worker = threading.Thread(
            target=self._run_worker,
            name="qfs-wizard-prepare",
            daemon=True,
        )
        self._worker.start()

    def _emit(self, line: str) -> None:
        self._logs.append(line)

    def _progress_factory(self, label: str, role: Any) -> _TuiHashProgress:
        return _TuiHashProgress(self._tracker, label, role)

    def _run_worker(self) -> None:
        session = self._session
        try:
            effective = session.options.effective(session.mode)
            rules = ExcludeRules(tuple(effective.excludes))
            sync_options = effective.to_sync_options(session.mode)
            if session.options.is_remote:
                prepared = prepare_remote_sync(
                    session.options.src,
                    session.options.remote_uri(),
                    rules,
                    sync_options,
                    emit=self._emit,
                    hash_progress_factory=self._progress_factory,
                    cancel_event=self._cancel_event,
                )
            else:
                prepared = prepare_sync(
                    Path(session.options.src),
                    Path(session.options.dst),
                    rules,
                    sync_options,
                    emit=self._emit,
                    hash_progress_factory=self._progress_factory,
                    cancel_event=self._cancel_event,
                )
        except CancelledError as exc:
            self._call_ui(self._on_cancelled, str(exc))
        except BaseException as exc:
            self._call_ui(self._on_failed, exc)
        else:
            self._call_ui(self._on_prepared, prepared)

    def _call_ui(self, callback: Any, *args: Any) -> None:
        try:
            self.app.call_from_thread(callback, *args)
        except Exception:
            pass

    def _tick(self) -> None:
        if self._done:
            return
        try:
            view = self.query_one("#hash-view", Static)
        except Exception:
            return
        width = max(20, self.size.width)
        view.update(self._tracker.render(width))

    def _on_prepared(
        self, prepared: PreparedSync | RemotePrepared
    ) -> None:
        if self._done:
            return
        self._done = True
        if self._temp_exit:
            self.app.finish_temp_exit(self._session)
            return
        plan_lines: list[str] = []
        emit_plan(
            plan_lines.append,
            prepared.plan,
            delete=prepared.options.delete,
            obstacles=prepared.obstacles,
            no_quarantine=prepared.options.no_quarantine,
        )
        if self._auto_execute:
            if prepared.validation_error is None:
                self._session.phase = PHASE_TRANSFER
                self._session.status = STATUS_IN_PROGRESS
                self._session.last_error = None
                self.app.save_session(self._session)
                self.app.switch_screen(
                    ExecutionScreen(self._session, prepared, plan_lines)
                )
                return
            self._session.phase = PHASE_PREVIEW
            self._session.status = STATUS_IN_PROGRESS
            self._session.last_error = prepared.validation_error
            self.app.save_session(self._session)
            self.app.switch_screen(
                PreviewScreen(
                    self._session,
                    prepared,
                    plan_lines,
                    validation_error=prepared.validation_error,
                    notice=tr(
                        "已自动启用镜像删除与强制隔离，但仍无法执行；"
                        "请返回修改配置处理冲突或障碍。"
                    ),
                )
            )
            return
        self._session.phase = PHASE_PREVIEW
        self._session.status = STATUS_IN_PROGRESS
        self._session.last_error = prepared.validation_error
        self.app.save_session(self._session)
        self.app.switch_screen(
            PreviewScreen(
                self._session,
                prepared,
                plan_lines,
                validation_error=prepared.validation_error,
                notice=self._notice,
            )
        )

    def _on_cancelled(self, message: str) -> None:
        if self._done:
            return
        self._done = True
        if self._temp_exit:
            self.app.finish_temp_exit(self._session)
            return
        self._session.status = STATUS_FAILED
        self._session.phase = PHASE_PREVIEW
        self._session.last_error = message
        self.app.save_session(self._session)
        self.app.switch_screen(
            ErrorScreen(self._session, tr("已取消"), message)
        )

    def _on_failed(self, exc: BaseException) -> None:
        if self._done:
            return
        self._done = True
        if self._temp_exit:
            self.app.finish_temp_exit(self._session)
            return
        message = str(exc) or type(exc).__name__
        self._session.status = STATUS_FAILED
        self._session.phase = PHASE_CONFIG
        self._session.last_error = message
        self.app.save_session(self._session)
        self.app.switch_screen(
            ErrorScreen(
                self._session, tr("无法生成同步计划"), message
            )
        )

    def request_temp_exit(self) -> bool:
        if self._done:
            return False
        self._temp_exit = True
        self._cancel_event.set()
        try:
            self.query_one("#hash-hint", Label).update(
                tr("正在暂停哈希计算，等待当前任务停止…")
            )
            self.query_one("#hash-exit", Button).disabled = True
        except Exception:
            pass
        return True

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "hash-exit":
            self.request_temp_exit()

    def action_temp_exit(self) -> None:
        self.request_temp_exit()


class PreviewScreen(WizardScreen):
    BINDINGS = [
        Binding("pageup", "scroll_page_up", show=False, priority=True),
        Binding("pagedown", "scroll_page_down", show=False, priority=True),
        Binding("up", "scroll_line_up", show=False, priority=True),
        Binding("down", "scroll_line_down", show=False, priority=True),
        Binding("home", "scroll_home", show=False, priority=True),
        Binding("end", "scroll_end", show=False, priority=True),
    ]

    def __init__(
        self,
        session: Session,
        prepared: PreparedSync | RemotePrepared,
        plan_lines: list[str],
        *,
        validation_error: str | None = None,
        notice: str | None = None,
    ) -> None:
        super().__init__()
        self._session = session
        self._prepared = prepared
        self._plan_lines = plan_lines
        self._validation_error = validation_error
        self._notice = notice

    def compose(self) -> ComposeResult:
        with Vertical(classes="page"):
            yield Static(
                tr("同步计划预览 — {name}").format(
                    name=_safe(self._session.name)
                ),
                classes="wizard-title",
            )
            mode_text = _mode_label(self._session.mode)
            summary = (
                f"{tr('模式：')}{mode_text}  "
                f"{tr('源目录：')}{_safe(str(self._prepared.src))}  "
                f"{tr('目标目录：')}{_safe(str(self._prepared.dst))}"
            )
            yield Static(summary, classes="session-detail", markup=False)
            if self._notice:
                yield Static(
                    _safe_message(self._notice),
                    classes="warning",
                    markup=False,
                )
            with VerticalScroll(id="preview-scroll"):
                if self._validation_error:
                    yield Static(
                        _safe_message(self._validation_error),
                        id="preview-alert",
                        classes="error",
                        markup=False,
                    )
                yield RichLog(
                    id="plan-log",
                    highlight=False,
                    markup=False,
                    wrap=True,
                    auto_scroll=False,
                )
            yield Static(
                tr(
                    "↑/↓ 或 PageUp/PageDown 滚动计划；确认无误后点击“开始执行”；"
                    "返回修改可调整配置，Ctrl+E 暂停并退出。"
                ),
                classes="hint footer-hint",
            )
            with Horizontal(classes="actions"):
                yield Button(tr("返回修改"), id="preview-edit")
                yield Button(tr("暂停并退出"), id="preview-pause")
                yield Button(
                    tr("开始执行"),
                    id="preview-start",
                    variant="primary",
                )

    def _preview_scroll(self) -> VerticalScroll | None:
        try:
            return self.query_one("#preview-scroll", VerticalScroll)
        except Exception:
            return None

    def action_scroll_page_up(self) -> None:
        scroll = self._preview_scroll()
        if scroll is not None:
            scroll.scroll_page_up(animate=False)

    def action_scroll_page_down(self) -> None:
        scroll = self._preview_scroll()
        if scroll is not None:
            scroll.scroll_page_down(animate=False)

    def action_scroll_line_up(self) -> None:
        scroll = self._preview_scroll()
        if scroll is not None:
            scroll.scroll_up(animate=False)

    def action_scroll_line_down(self) -> None:
        scroll = self._preview_scroll()
        if scroll is not None:
            scroll.scroll_down(animate=False)

    def action_scroll_home(self) -> None:
        scroll = self._preview_scroll()
        if scroll is not None:
            scroll.scroll_home(animate=False)

    def action_scroll_end(self) -> None:
        scroll = self._preview_scroll()
        if scroll is not None:
            scroll.scroll_end(animate=False)

    def on_mount(self) -> None:
        log = self.query_one("#plan-log", RichLog)
        for text in _colorize_lines(self._plan_lines):
            log.write(text)
        self.query_one("#preview-start", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        button_id = event.button.id
        if button_id == "preview-edit":
            self._session.phase = PHASE_CONFIG
            self.app.save_session(self._session)
            self.app.switch_screen(ConfigScreen(self._session))
        elif button_id == "preview-pause":
            self.app.pause_and_exit(self._session)
        elif button_id == "preview-start":
            self._start()

    def _can_auto_enable(self) -> bool:
        opts = self._prepared.options
        return (
            self._validation_error is not None
            and bool(self._prepared.plan.conflicts)
            and not (opts.delete and opts.force)
        )

    def _confirmation_text(self) -> tuple[str, bool]:
        plan = self._prepared.plan
        overwrites = [
            item for item in plan.transfers if item.overwrite
        ]
        overwrite_bytes = sum(item.entry.size or 0 for item in overwrites)
        delete_files = len(plan.delete_files)
        delete_dirs = len(plan.delete_dirs)
        obstacles = len(self._prepared.obstacles)
        destructive = bool(
            overwrites or delete_files or delete_dirs or obstacles
        )
        if not destructive:
            return (
                tr(
                    "本次计划不包含覆盖、删除或隔离操作。\n"
                    "确认开始执行吗？"
                ),
                False,
            )
        lines = [tr("本次计划包含破坏性操作：")]
        if overwrites:
            lines.append(
                "  - "
                + tr("覆盖目标端已有文件：{count} 个（{size}）").format(
                    count=len(overwrites),
                    size=_human_size(overwrite_bytes),
                )
            )
        if delete_files or delete_dirs:
            lines.append(
                "  - "
                + tr(
                    "删除目标端多余项：{files} 个文件、{dirs} 个目录"
                ).format(files=delete_files, dirs=delete_dirs)
            )
        if obstacles:
            if self._prepared.options.no_quarantine:
                lines.append(
                    "  - "
                    + tr(
                        "直接删除类型冲突项：{count} 个（不隔离，无隔离副本）"
                    ).format(count=obstacles)
                )
            else:
                lines.append(
                    "  - "
                    + tr("隔离类型冲突障碍：{count} 个").format(
                        count=obstacles
                    )
                )
        lines.append(
            tr("警告：被替换、删除或隔离的文件将永远无法恢复。")
        )
        if self._prepared.options.no_quarantine and obstacles:
            lines.append(
                tr(
                    "直接删除的冲突项不会保留隔离副本，删除后永远无法恢复。"
                )
            )
        return "\n".join(lines), True

    def _start(self) -> None:
        opts = self._prepared.options
        if opts.dry_run:
            self._finish_dry_run()
            return
        if self._validation_error is not None:
            if self._can_auto_enable():
                self._confirm_auto_enable()
            else:
                self._show_cannot_execute()
            return
        message, destructive = self._confirmation_text()
        self.app.push_screen(
            ConfirmModal(
                title=(
                    tr("确认执行破坏性操作")
                    if destructive
                    else tr("确认开始执行")
                ),
                message=message,
                confirm_label=(
                    tr("确认并执行") if destructive else tr("开始执行")
                ),
                cancel_label=tr("取消"),
                danger=destructive,
            ),
            callback=self._after_execute_confirm,
        )

    def _after_execute_confirm(self, confirmed: bool | None) -> None:
        if confirmed:
            self._execute()

    def _confirm_auto_enable(self) -> None:
        count = len(self._prepared.plan.conflicts)
        lines = [
            tr(
                "检测到 {count} 个路径类型冲突，需要启用镜像删除（--delete）"
                "与强制隔离（--force）才能继续。"
            ).format(count=count)
        ]
        if self._session.mode == MODE_ADVANCED:
            lines.append(tr("确认后将自动启用这两个选项。"))
        else:
            lines.append(
                tr("确认后将切换到高级模式，并自动启用这两个选项。")
            )
        lines.append(
            tr(
                "重新生成计划后会立即开始执行；目标端多余项将被删除、"
                "冲突障碍将被隔离，被替换、删除或隔离的文件将永远无法恢复。"
            )
            if not self._session.options.no_quarantine
            else tr(
                "重新生成计划后会立即开始执行；目标端多余项将被删除、"
                "冲突项将被直接删除且不保留隔离副本，"
                "被替换或删除的文件将永远无法恢复。"
            )
        )
        self.app.push_screen(
            ConfirmModal(
                title=(
                    tr("启用删除并直接删除冲突项")
                    if self._session.options.no_quarantine
                    else tr("启用删除与强制隔离并执行")
                ),
                message="\n".join(lines),
                confirm_label=tr("启用并执行"),
                cancel_label=tr("取消"),
                danger=True,
            ),
            callback=self._after_auto_enable_confirm,
        )

    def _after_auto_enable_confirm(self, confirmed: bool | None) -> None:
        if not confirmed:
            return
        session = self._session
        session.mode = MODE_ADVANCED
        session.options.delete = True
        session.options.force = True
        self.app.save_session(session)
        self.app.switch_screen(
            PrepareScreen(session, auto_execute=True)
        )

    def _show_cannot_execute(self) -> None:
        detail = (self._validation_error or "").splitlines()
        reason = detail[0] if detail else (self._validation_error or "")
        self.app.push_screen(
            ConfirmModal(
                title=tr("无法执行计划"),
                message=tr(
                    "当前计划仍无法执行：{reason}\n"
                    "请返回修改配置或先处理目标端障碍后再试。"
                ).format(reason=reason),
                confirm_label=tr("返回修改"),
                cancel_label=tr("关闭"),
            ),
            callback=self._after_cannot_execute,
        )

    def _after_cannot_execute(self, confirmed: bool | None) -> None:
        if confirmed:
            self._session.phase = PHASE_CONFIG
            self.app.save_session(self._session)
            self.app.switch_screen(ConfigScreen(self._session))

    def _execute(self) -> None:
        self._session.phase = PHASE_TRANSFER
        self._session.status = STATUS_IN_PROGRESS
        self.app.save_session(self._session)
        self.app.switch_screen(
            ExecutionScreen(
                self._session, self._prepared, self._plan_lines
            )
        )

    def _finish_dry_run(self) -> None:
        lines = [tr("干跑结束：未写入目标文件，未执行删除或隔离。")]
        result = SyncResult(exit_code=0, dry_run=True)
        self._session.status = STATUS_COMPLETED
        self._session.phase = PHASE_DONE
        self._session.last_error = None
        self._session.summary = {
            "exit_code": 0,
            "transferred": 0,
            "deleted": 0,
            "failed": [],
            "dry_run": True,
            "finished_at": now_iso(),
        }
        self.app.save_session(self._session)
        self.app.switch_screen(
            ResultScreen(self._session, result, lines, dry_run=True)
        )


class ExecutionScreen(WizardScreen):
    BINDINGS = [
        Binding("ctrl+x", "temp_exit", "临时退出", show=False, priority=True)
    ]

    def __init__(
        self,
        session: Session,
        prepared: PreparedSync | RemotePrepared,
        plan_lines: list[str],
    ) -> None:
        super().__init__()
        self._session = session
        self._prepared = prepared
        self._plan_lines = plan_lines
        self._control: Any = None
        self._control_lock = threading.Lock()
        self._show_help = False
        self._cancel_armed = False
        self._temp_exit = False
        self._done = False
        self._logs: list[str] = []
        self._worker: threading.Thread | None = None
        self._finished_via_cancel = False

    def compose(self) -> ComposeResult:
        yield Static(
            tr("正在准备传输…"),
            id="transfer-view",
        )

    def on_mount(self) -> None:
        self.set_interval(0.1, self._tick)
        self._worker = threading.Thread(
            target=self._run_worker,
            name="qfs-wizard-execute",
            daemon=True,
        )
        self._worker.start()

    def _emit(self, line: str) -> None:
        self._logs.append(line)

    def _observer(self, control: Any, plan: Any) -> None:
        with self._control_lock:
            self._control = control
        if self._temp_exit:
            control.request_cancel()

    def _run_worker(self) -> None:
        try:
            if isinstance(self._prepared, RemotePrepared):
                result = execute_remote_prepared(
                    self._prepared,
                    emit=self._emit,
                    transfer_observer=self._observer,
                )
            else:
                result = execute_prepared(
                    self._prepared,
                    emit=self._emit,
                    transfer_observer=self._observer,
                )
        except CancelledError as exc:
            self._call_ui(self._on_cancelled, str(exc))
        except BaseException as exc:
            self._call_ui(self._on_failed, exc)
        else:
            self._call_ui(self._on_success, result)

    def _call_ui(self, callback: Any, *args: Any) -> None:
        try:
            self.app.call_from_thread(callback, *args)
        except Exception:
            pass

    def _tick(self) -> None:
        if self._done:
            return
        with self._control_lock:
            control = self._control
        try:
            view = self.query_one("#transfer-view", Static)
        except Exception:
            return
        if control is None:
            view.update(tr("正在准备传输并创建目录…"))
            return
        snapshot = control.snapshot()
        frame = render_dashboard(
            snapshot,
            width=max(20, self.app.size.width),
            height=max(4, self.app.size.height),
            show_help=self._show_help,
            cancel_armed=self._cancel_armed,
            keys_enabled=True,
        )
        view.update(frame)

    def _remember_summary(self, result: SyncResult) -> None:
        self._session.summary = {
            "exit_code": result.exit_code,
            "transferred": result.transferred,
            "deleted": result.deleted,
            "failed": list(result.failed),
            "dry_run": result.dry_run,
            "finished_at": now_iso(),
        }

    def _on_success(self, result: SyncResult) -> None:
        if self._done:
            return
        self._done = True
        self._remember_summary(result)
        if self._temp_exit:
            self._session.status = STATUS_IN_PROGRESS
            self._session.phase = PHASE_PREVIEW
            self._session.last_error = None
            self.app.save_session(self._session)
            self.app.finish_temp_exit(self._session)
            return
        if result.exit_code == 0:
            self._session.status = STATUS_COMPLETED
            self._session.phase = PHASE_DONE
            self._session.last_error = None
        else:
            self._session.status = STATUS_FAILED
            self._session.phase = PHASE_PREVIEW
            self._session.last_error = (
                result.failed[0] if result.failed else tr("同步未完全成功")
            )
        self.app.save_session(self._session)
        self.app.last_exit_code = result.exit_code
        self.app.switch_screen(
            ResultScreen(
                self._session, result, list(self._logs), dry_run=False
            )
        )

    def _on_cancelled(self, message: str) -> None:
        if self._done:
            return
        self._done = True
        if self._temp_exit:
            self._session.status = STATUS_IN_PROGRESS
            self._session.phase = PHASE_PREVIEW
            self._session.last_error = None
            self.app.save_session(self._session)
            self.app.finish_temp_exit(self._session)
            return
        self._finished_via_cancel = True
        self._session.status = STATUS_IN_PROGRESS
        self._session.phase = PHASE_PREVIEW
        self._session.last_error = None
        self.app.save_session(self._session)
        self.app.switch_screen(
            PrepareScreen(self._session, notice=message)
        )

    def _on_failed(self, exc: BaseException) -> None:
        if self._done:
            return
        self._done = True
        if self._temp_exit:
            self._session.status = STATUS_IN_PROGRESS
            self._session.phase = PHASE_PREVIEW
            self.app.save_session(self._session)
            self.app.finish_temp_exit(self._session)
            return
        message = str(exc) or type(exc).__name__
        self._session.status = STATUS_FAILED
        self._session.phase = PHASE_PREVIEW
        self._session.last_error = message
        self._session.summary = {
            "exit_code": 1,
            "transferred": 0,
            "deleted": 0,
            "failed": [message],
            "dry_run": False,
            "finished_at": now_iso(),
        }
        self.app.save_session(self._session)
        self.app.last_exit_code = 1
        self.app.switch_screen(
            ErrorScreen(
                self._session, tr("同步执行失败"), message, show_result=True
            )
        )

    def request_temp_exit(self) -> bool:
        if self._done:
            return False
        self._temp_exit = True
        with self._control_lock:
            control = self._control
        if control is not None:
            control.request_cancel()
        try:
            view = self.query_one("#transfer-view", Static)
            view.update(
                tr("正在临时退出，等待当前块结束并保存检查点…")
            )
        except Exception:
            pass
        return True

    def on_key(self, event: events.Key) -> None:
        char = event.character or ""
        if event.key in ("ctrl+x",):
            event.stop()
            event.prevent_default()
            self.request_temp_exit()
            return
        with self._control_lock:
            control = self._control
        handled = False
        if char in ("q", "Q"):
            if self._cancel_armed:
                self._cancel_armed = False
                if control is not None:
                    control.request_cancel()
            else:
                self._cancel_armed = True
            handled = True
        elif char == " ":
            self._cancel_armed = False
            if control is not None:
                control.toggle_pause()
            handled = True
        elif char in ("s", "S"):
            self._cancel_armed = False
            if control is not None:
                control.cycle_mode()
            handled = True
        elif char in ("h", "H", "?"):
            self._cancel_armed = False
            self._show_help = not self._show_help
            handled = True
        elif event.key == "escape":
            was_armed = self._cancel_armed
            self._cancel_armed = False
            if self._show_help:
                self._show_help = False
            elif not was_armed and control is not None:
                control.cancel_graceful_pause()
            handled = True
        if handled:
            event.stop()
            event.prevent_default()

    def action_temp_exit(self) -> None:
        self.request_temp_exit()


class ResultScreen(WizardScreen):
    def __init__(
        self,
        session: Session,
        result: SyncResult,
        lines: list[str],
        *,
        dry_run: bool,
    ) -> None:
        super().__init__()
        self._session = session
        self._result = result
        self._lines = lines
        self._dry_run = dry_run

    def compose(self) -> ComposeResult:
        result = self._result
        if self._dry_run:
            title = tr("干跑结束")
        elif result.exit_code == 0:
            title = tr("同步完成")
        else:
            title = tr("同步未完全成功")
        with Vertical(classes="page"):
            yield Static(title, classes="wizard-title")
            summary = (
                f"{tr('会话：')}{_safe(self._session.name)}  "
                f"{tr('传输：')}{result.transferred}  "
                f"{tr('删除：')}{result.deleted}  "
                f"{tr('失败：')}{len(result.failed)}"
            )
            yield Static(summary, classes="session-detail", markup=False)
            yield RichLog(
                id="result-log",
                highlight=False,
                markup=False,
                wrap=True,
                auto_scroll=False,
            )
            yield Static(
                tr("会话已保留，可在“会话列表”中再次打开复用或删除。"),
                classes="hint footer-hint",
            )
            with Horizontal(classes="actions"):
                yield Button(tr("会话列表"), id="result-sessions")
                yield Button(tr("新建会话"), id="result-new")
                yield Button(tr("退出向导"), id="result-exit", variant="primary")

    def on_mount(self) -> None:
        log = self.query_one("#result-log", RichLog)
        lines = list(self._lines)
        for failure in self._result.failed:
            lines.append(tr("失败：{message}").format(message=failure))
        for text in _colorize_lines(lines):
            log.write(text)
        self.query_one("#result-exit", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        button_id = event.button.id
        if button_id == "result-sessions":
            self.app.show_sessions()
        elif button_id == "result-new":
            self.app.show_new_session()
        else:
            self.app.exit(
                WizardOutcome(
                    exit_code=self._result.exit_code,
                )
            )


class ErrorScreen(WizardScreen):
    def __init__(
        self,
        session: Session,
        title: str,
        message: str,
        *,
        show_result: bool = False,
    ) -> None:
        super().__init__()
        self._session = session
        self._title = title
        self._message = message
        self._show_result = show_result

    def compose(self) -> ComposeResult:
        with Vertical(classes="page"):
            yield Static(_safe(self._title), classes="wizard-title")
            yield Static(
                tr("会话：{name}").format(name=_safe(self._session.name)),
                classes="session-detail",
                markup=False,
            )
            yield RichLog(
                id="error-log",
                highlight=False,
                markup=False,
                wrap=True,
                auto_scroll=False,
            )
            yield Static(
                tr(
                    "会话已保存；可返回修改配置、查看会话列表或暂停并退出。"
                ),
                classes="hint footer-hint",
            )
            with Horizontal(classes="actions"):
                yield Button(tr("返回修改"), id="error-edit", variant="primary")
                yield Button(tr("会话列表"), id="error-sessions")
                yield Button(tr("暂停并退出"), id="error-pause")

    def on_mount(self) -> None:
        log = self.query_one("#error-log", RichLog)
        message = self._message
        if self._session.last_error and self._session.last_error not in message:
            message = f"{message}\n{self._session.last_error}"
        clean = _safe_message(message)
        for text in _colorize_lines(clean.splitlines() or [clean]):
            log.write(text)
        self.query_one("#error-edit", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        button_id = event.button.id
        if button_id == "error-edit":
            self._session.phase = PHASE_CONFIG
            self._session.status = STATUS_IN_PROGRESS
            self.app.save_session(self._session)
            self.app.switch_screen(ConfigScreen(self._session))
        elif button_id == "error-sessions":
            self.app.show_sessions()
        else:
            self.app.pause_and_exit(self._session)


class TooSmallScreen(WizardScreen):
    def compose(self) -> ComposeResult:
        with Vertical(classes="too-small-box"):
            yield Static(
                tr("终端尺寸过小"), id="too-small-title", classes="wizard-title"
            )
            yield Static(
                "", id="too-small-text", classes="error", markup=False
            )
            yield Static(
                tr(
                    "请在放大终端后继续；向导会自动恢复当前页面。"
                    "会话已静默保存，也可按 Ctrl+E 暂停并退出。"
                ),
                classes="hint",
            )
            with Horizontal(classes="actions"):
                yield Button(tr("暂停并退出"), id="toosmall-pause")

    def on_mount(self) -> None:
        self._update_text(self.app.size.width, self.app.size.height)

    def _update_text(self, columns: int, rows: int) -> None:
        self.query_one("#too-small-text", Static).update(
            terminal_requirement_message(columns, rows)
        )

    def refresh_size(self, columns: int, rows: int) -> None:
        self._update_text(columns, rows)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "toosmall-pause":
            self.app.pause_and_exit()

    def action_pause_exit(self) -> None:
        self.app.pause_and_exit()


class SessionListScreen(WizardScreen):
    BINDINGS = [
        Binding("ctrl+f", "focus_search", "搜索", show=False),
        Binding("f2", "rename", "重命名", show=False),
        Binding("escape", "back", "返回", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._query = ""
        self._status_filter = "all"
        self._sort_by = "updated"
        self._reverse = True
        self._visible: list[Session] = []
        self._loading = True
        self._rebuild_timer: Any = None

    def compose(self) -> ComposeResult:
        with Vertical(classes="page"):
            yield Static(tr("会话管理"), classes="wizard-title")
            with Horizontal(classes="field-row"):
                yield Input(
                    placeholder=tr("搜索名称或路径（Ctrl+F）"),
                    id="session-search",
                )
                yield Button(tr("搜索"), id="btn-focus-search")
                yield Select(
                    [
                        (tr("全部状态"), "all"),
                        (tr("未完成"), "unfinished"),
                        (tr("失败"), "failed"),
                        (tr("已完成"), "completed"),
                    ],
                    value="all",
                    allow_blank=False,
                    id="session-filter",
                )
                yield Select(
                    [
                        (tr("修改时间"), "updated"),
                        (tr("创建时间"), "created"),
                        (tr("名称"), "name"),
                        (tr("状态"), "status"),
                    ],
                    value="updated",
                    allow_blank=False,
                    id="session-sort",
                )
                yield Button(tr("降序 ↓"), id="session-sort-dir")
            yield DataTable(
                id="session-table",
                cursor_type="row",
                zebra_stripes=True,
            )
            with Horizontal(classes="actions"):
                yield Button(tr("打开/复用"), id="session-open", variant="primary")
                yield Button(tr("重命名"), id="session-rename")
                yield Button(tr("新建会话"), id="session-new")
                yield Button(tr("删除"), id="session-delete", variant="error")
                yield Button(tr("返回"), id="session-back")

    def on_mount(self) -> None:
        table = self.query_one("#session-table", DataTable)
        table.add_columns(
            tr("名称"),
            tr("状态"),
            tr("阶段"),
            tr("模式"),
            tr("源 → 目标"),
            tr("修改时间"),
        )
        self._loading = False
        self._refresh()
        self.query_one("#session-search", Input).focus()

    def _current_search(self) -> str:
        return self._query

    def _refresh(self, select_id: str | None = None) -> None:
        table = self.query_one("#session-table", DataTable)
        sessions = self.app.store.list_sessions()
        self._visible = filter_and_sort_sessions(
            sessions,
            query=self._query,
            status_filter=self._status_filter,
            sort_by=self._sort_by,
            reverse=self._reverse,
        )
        table.clear()
        for session in self._visible:
            source = session.options.src or "—"
            dest = session.options.destination_text() or "—"
            mode = _mode_label(session.mode)
            table.add_row(
                _safe(session.name),
                _status_label(session.status),
                _phase_label(session.phase),
                mode,
                f"{_safe(source)} → {_safe(dest)}",
                format_timestamp(session.updated_at),
                key=session.id,
            )
        if self._visible:
            row = 0
            if select_id is not None:
                for index, session in enumerate(self._visible):
                    if session.id == select_id:
                        row = index
                        break
            table.move_cursor(row=row)
        table.refresh()

    def _selected_session(self) -> Session | None:
        if not self._visible:
            return None
        table = self.query_one("#session-table", DataTable)
        row = table.cursor_row
        if 0 <= row < len(self._visible):
            return self._visible[row]
        return None

    def _open_selected(self) -> None:
        session = self._selected_session()
        if session is None:
            self.app.notify(tr("请先选择一个会话。"), severity="warning")
            return
        self.app.open_session(session)

    def _rename_selected(self) -> None:
        session = self._selected_session()
        if session is None:
            self.app.notify(tr("请先选择一个会话。"), severity="warning")
            return
        existing = self.app.store.list_sessions()

        def validate(name: str) -> str | None:
            return validate_session_name(
                name, existing=existing, exclude_id=session.id
            )

        self.app.push_screen(
            RenameSessionModal(session.name, validate),
            callback=lambda new_name: self._after_rename(
                new_name, session.id
            ),
        )

    def _after_rename(
        self, new_name: str | None, session_id: str
    ) -> None:
        if new_name is None:
            return
        session = self.app.store.get(session_id)
        if session is None:
            self._refresh()
            return
        error = validate_session_name(
            new_name,
            existing=self.app.store.list_sessions(),
            exclude_id=session_id,
        )
        if error is not None:
            self.app.notify(error, severity="error")
            return
        cleaned = new_name.strip()
        if cleaned == session.name:
            return
        session.name = cleaned
        try:
            self.app.store.save(session)
        except OSError as exc:
            self.app.notify(
                tr("保存会话失败：{error}").format(error=exc),
                severity="error",
            )
            return
        current = self.app.current_session
        if current is not None and current.id == session_id:
            current.name = cleaned
        self.app.notify(
            tr("会话已重命名为“{name}”。").format(name=cleaned),
            severity="information",
        )
        self._refresh(select_id=session_id)

    def _delete_selected(self) -> None:
        session = self._selected_session()
        if session is None:
            self.app.notify(tr("请先选择一个会话。"), severity="warning")
            return
        message = tr(
            "确定删除会话“{name}”吗？\n仅删除会话记录，不会修改源目录或目标目录中的文件。"
        ).format(name=session.name)
        self.app.push_screen(
            ConfirmModal(
                title=tr("删除会话"),
                message=message,
                confirm_label=tr("删除"),
                cancel_label=tr("取消"),
                danger=True,
            ),
            callback=lambda ok: self._after_delete(ok, session.id),
        )

    def _after_delete(self, confirmed: bool | None, session_id: str) -> None:
        if not confirmed:
            return
        self.app.store.delete(session_id)
        if self.app.current_session and self.app.current_session.id == session_id:
            self.app.current_session = None
        self._refresh()

    def on_input_changed(self, event: Input.Changed) -> None:
        if self._loading or event.input.id != "session-search":
            return
        self._query = event.value
        self._refresh()

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "session-filter":
            self._status_filter = str(event.value or "all")
            self._refresh()
            event.stop()
        elif event.select.id == "session-sort":
            self._sort_by = str(event.value or "updated")
            self._refresh()
            event.stop()

    def on_data_table_row_selected(
        self, event: DataTable.RowSelected
    ) -> None:
        event.stop()
        self._open_selected()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        button_id = event.button.id
        if button_id == "btn-focus-search":
            self.query_one("#session-search", Input).focus()
        elif button_id == "session-sort-dir":
            self._reverse = not self._reverse
            event.button.label = tr("降序 ↓") if self._reverse else tr("升序 ↑")
            self._refresh()
        elif button_id == "session-open":
            self._open_selected()
        elif button_id == "session-rename":
            self._rename_selected()
        elif button_id == "session-new":
            self.app.show_new_session()
        elif button_id == "session-delete":
            self._delete_selected()
        elif button_id == "session-back":
            self.app.show_home()

    def on_key(self, event: events.Key) -> None:
        if isinstance(self.focused, (Input, Select, TextArea)):
            return
        char = event.character or ""
        if char in ("n", "N"):
            event.stop()
            event.prevent_default()
            self.app.show_new_session()
        elif event.key == "delete":
            event.stop()
            event.prevent_default()
            self._delete_selected()
        elif event.key == "enter":
            event.stop()
            event.prevent_default()
            self._open_selected()

    def action_focus_search(self) -> None:
        self.query_one("#session-search", Input).focus()

    def action_rename(self) -> None:
        self._rename_selected()

    def action_back(self) -> None:
        self.app.show_home()


class WizardApp(App[WizardOutcome]):
    CSS = """
    Screen {
        background: #0B1220;
        color: #E2E8F0;
        padding: 1 2;
    }
    .page {
        height: 100%;
    }
    .wizard-title {
        color: #38BDF8;
        text-style: bold;
        height: auto;
        margin-bottom: 1;
    }
    .wizard-subtitle {
        color: #94A3B8;
        height: auto;
        margin-bottom: 1;
    }
    .session-detail {
        color: #CBD5E1;
        height: auto;
        margin-bottom: 1;
    }
    .field-label {
        color: #94A3B8;
        height: auto;
        margin-top: 1;
    }
    .inline-label {
        color: #94A3B8;
        height: auto;
        margin-right: 1;
        content-align: left middle;
    }
    .field-row {
        height: auto;
        align: left middle;
        margin-bottom: 0;
    }
    .field-row Input {
        width: 1fr;
    }
    .field-row Button {
        width: auto;
        min-width: 10;
        margin-left: 1;
    }
    .actions {
        height: auto;
        margin-top: 1;
    }
    .actions Button {
        margin-right: 1;
    }
    .hint {
        color: #94A3B8;
        height: auto;
    }
    .footer-hint {
        margin-top: 1;
    }
    .error {
        color: #F87171;
        height: auto;
        margin-top: 1;
    }
    .warning {
        color: #FBBF24;
        height: auto;
        margin-top: 1;
    }
    .language-list {
        height: auto;
        margin-top: 1;
    }
    .language-button {
        width: 100%;
        margin-bottom: 1;
    }
    #config-scroll {
        height: 1fr;
    }
    #advanced {
        height: auto;
    }
    #exclude-area {
        height: 5;
        margin-bottom: 1;
    }
    #option-checks {
        height: auto;
    }
    #option-checks WizardCheckbox {
        height: 1;
        width: 100%;
        border: none;
        padding: 0;
        margin: 0;
        background: #0B1220;
        color: #E2E8F0;
    }
    #option-checks WizardCheckbox > .toggle--button {
        color: #94A3B8;
        background: #0B1220;
        text-style: bold;
    }
    #option-checks WizardCheckbox.-on > .toggle--button {
        color: #4ADE80;
        background: #0B1220;
        text-style: bold;
    }
    #option-checks WizardCheckbox > .toggle--label {
        color: #E2E8F0;
        background: #0B1220;
    }
    #option-checks WizardCheckbox:focus {
        border: none;
        background: #1E293B;
        color: #F8FAFC;
    }
    #option-checks WizardCheckbox:focus > .toggle--label {
        color: #F8FAFC;
        background: #1E293B;
        text-style: bold;
    }
    #option-checks WizardCheckbox:blur:hover > .toggle--label {
        color: #F8FAFC;
        background: #172033;
    }
    #plan-log, #result-log, #error-log {
        height: 1fr;
        border: solid #334155;
        padding: 0 1;
        margin-top: 1;
    }
    #preview-scroll {
        height: 1fr;
        overflow-y: auto;
    }
    #preview-scroll #plan-log {
        height: auto;
    }
    #preview-scroll #preview-alert {
        margin-top: 0;
    }
    #session-table {
        height: 1fr;
        margin-top: 1;
    }
    #tree-box, #rbrowse-box {
        height: 1fr;
        border: solid #334155;
        padding: 0 1;
        margin-top: 1;
    }
    #rbrowse-box Button {
        width: 100%;
        margin-bottom: 0;
        height: 1;
        border: none;
        background: #0B1220;
        color: #E2E8F0;
        text-align: left;
    }
    #rbrowse-box Button:hover, #rbrowse-box Button:focus {
        background: #1E293B;
        color: #F8FAFC;
    }
    #remote-dst-panel, #local-dst-panel {
        height: auto;
    }
    #hash-view {
        height: auto;
        margin-top: 1;
    }
    .progress-page {
        align: center middle;
    }
    ExecutionScreen {
        padding: 0;
        overflow: hidden;
    }
    #transfer-view {
        width: 100%;
        height: 100%;
    }
    .modal-box {
        width: 70;
        height: auto;
        max-height: 85%;
        background: #172033;
        border: thick #38BDF8;
        padding: 1 2;
    }
    .wide-modal {
        width: 80;
        height: 80%;
    }
    .modal-message {
        height: auto;
        margin-bottom: 1;
    }
    .modal-actions {
        height: auto;
        align: right middle;
        margin-top: 1;
    }
    .modal-actions Button, .actions Button {
        margin-left: 1;
    }
    .too-small-box {
        width: 80;
        height: auto;
        padding: 1 2;
        border: thick #FBBF24;
        background: #172033;
    }
    TooSmallScreen {
        align: center middle;
    }
    """

    BINDINGS = [
        Binding(
            "ctrl+e", "pause_exit", "Pause and exit", show=False, priority=True
        ),
        Binding(
            "ctrl+c", "pause_exit", "Pause and exit", show=False, priority=True
        ),
        Binding(
            "ctrl+q", "pause_exit", "Pause and exit", show=False, priority=True
        ),
    ]

    def __init__(
        self,
        *,
        store: SessionStore,
        resume_token: str | None = None,
        new_only: bool = False,
    ) -> None:
        super().__init__()
        self.store = store
        self.current_session: Session | None = None
        self.last_exit_code = 0
        self._resume_token = resume_token
        self._new_only = new_only
        self._resize_busy = False
        self.title = tr("qfs 向导")
        self.sub_title = tr("交互式同步向导")

    def on_mount(self) -> None:
        width, height = self.size.width, self.size.height
        if not terminal_size_ok(width, height):
            self.exit(
                WizardOutcome(
                    exit_code=2,
                    message=terminal_requirement_message(width, height),
                    error=True,
                )
            )
            return
        self.push_screen(LanguageScreen())

    def suggest_new_session_name(self) -> str:
        from qfs.wizard_state import default_session_name

        base = default_session_name()
        taken = {
            session.name.casefold()
            for session in self.store.list_sessions()
        }
        candidate = base
        suffix = 2
        while candidate.casefold() in taken:
            candidate = f"{base}-{suffix}"
            suffix += 1
        return candidate

    def save_session(self, session: Session | None = None) -> None:
        target = session or self.current_session
        if target is None:
            return
        try:
            self.store.save(target)
        except OSError as exc:
            try:
                self.notify(
                    tr("保存会话失败：{error}").format(error=exc),
                    severity="error",
                )
            except Exception:
                pass

    def after_language_selected(self) -> None:
        self.title = tr("qfs 向导")
        self.sub_title = tr("交互式同步向导")
        try:
            if self._new_only:
                self._new_only = False
                self.show_new_session()
                return
            token = self._resume_token
            self._resume_token = None
            if token is not None:
                if token == "":
                    session = self.store.latest_unfinished()
                    if session is not None:
                        self.open_session(session)
                    else:
                        self.show_home(
                            notice=tr("没有未完成的会话。")
                        )
                else:
                    session = self.store.find(token)
                    if session is not None:
                        self.open_session(session)
                    else:
                        self.exit(
                            WizardOutcome(
                                exit_code=2,
                                message=tr("找不到会话：{name}").format(
                                    name=token
                                ),
                                error=True,
                            )
                        )
                return
            latest = self.store.latest_unfinished()
            if latest is not None:
                self.switch_screen(ResumePromptScreen(latest))
            else:
                self.switch_screen(HomeScreen())
        except Exception:
            raise

    def show_new_session(self) -> None:
        self.current_session = None
        self.switch_screen(NewSessionScreen())

    def show_home(self, notice: str | None = None) -> None:
        self.current_session = None
        self.switch_screen(HomeScreen(notice))

    def show_sessions(self) -> None:
        self.current_session = None
        self.switch_screen(SessionListScreen())

    def open_session(self, session: Session) -> None:
        self.current_session = session
        if session.status == STATUS_COMPLETED:
            session.status = STATUS_IN_PROGRESS
            session.phase = PHASE_CONFIG
            session.last_error = None
        elif session.status == STATUS_FAILED:
            session.status = STATUS_IN_PROGRESS
            session.last_error = None
            if session.phase not in (PHASE_PREVIEW, PHASE_TRANSFER):
                session.phase = PHASE_CONFIG
        self.save_session(session)
        has_target = (
            bool(session.options.remote_peer_id and session.options.remote_alias)
            if session.options.is_remote
            else bool(session.options.dst)
        )
        if (
            session.phase in (PHASE_PREVIEW, PHASE_TRANSFER)
            and session.options.src
            and has_target
        ):
            self.switch_screen(PrepareScreen(session))
        else:
            session.phase = PHASE_CONFIG
            self.save_session(session)
            self.switch_screen(ConfigScreen(session))

    def pause_and_exit(self, session: Session | None = None) -> None:
        target = session or self.current_session
        if target is not None:
            self.save_session(target)
            self.exit(
                WizardOutcome(
                    exit_code=0,
                    paused=True,
                    session_name=target.name,
                )
            )
        else:
            self.exit(WizardOutcome(exit_code=0))

    def finish_temp_exit(self, session: Session | None = None) -> None:
        target = session or self.current_session
        if target is not None:
            self.save_session(target)
            self.exit(
                WizardOutcome(
                    exit_code=0,
                    paused=True,
                    session_name=target.name,
                )
            )
        else:
            self.exit(WizardOutcome(exit_code=0))

    def action_help_quit(self) -> None:
        self.action_pause_exit()

    def action_quit(self) -> None:
        self.action_pause_exit()

    def action_pause_exit(self) -> None:
        screen = self.screen
        handler = getattr(screen, "request_temp_exit", None)
        if handler is not None:
            if handler():
                return
        self.pause_and_exit()

    def action_temp_exit(self) -> None:
        screen = self.screen
        handler = getattr(screen, "request_temp_exit", None)
        if handler is not None:
            if handler():
                return
        self.pause_and_exit()

    def handle_terminal_resize(self, width: int, height: int) -> None:
        if self._resize_busy:
            return
        self._resize_busy = True
        try:
            current = self.screen
            if not terminal_size_ok(width, height):
                if self.current_session is not None:
                    self.save_session(self.current_session)
                if isinstance(current, TooSmallScreen):
                    current.refresh_size(width, height)
                else:
                    self.push_screen(TooSmallScreen())
            else:
                if isinstance(current, TooSmallScreen):
                    self.pop_screen()
        finally:
            self._resize_busy = False


def run_wizard(
    *,
    resume: str | None = None,
    new: bool = False,
    console: Console | None = None,
) -> int:
    """Run the interactive wizard; return process exit code."""
    if console is None:
        console = Console()
    if resume is not None and new:
        from qfs.errors import UsageError

        raise UsageError(
            tr("--resume 与 --new 不能同时使用。")
        )
    if not console.is_out_tty() or not console.is_in_tty():
        console.error(tr("向导模式需要交互式终端（标准输入和输出均为 TTY）。"))
        return 2
    columns, rows = current_terminal_size()
    if not terminal_size_ok(columns, rows):
        console.error(terminal_requirement_message(columns, rows))
        return 2
    store = SessionStore()
    app = WizardApp(store=store, resume_token=resume, new_only=new)
    outcome = app.run()
    if outcome is None:
        return 0
    if outcome.message:
        if outcome.error:
            console.error(outcome.message)
        else:
            console.message(outcome.message)
    if outcome.paused and outcome.session_name:
        console.message(
            tr("已暂停并退出向导；会话“{name}”已保存，可稍后恢复。").format(
                name=outcome.session_name
            )
        )
    return outcome.exit_code
