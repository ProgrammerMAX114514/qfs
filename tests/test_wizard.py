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

import asyncio
import io
from datetime import datetime

from textual.widgets import Input, Label, Select

from qfs.i18n import Language, current_language, set_language
from qfs.output import ColorMode, Console
from qfs.exclude import ExcludeRules
from qfs.sync import SyncOptions, emit_plan, execute_prepared, prepare_sync
from qfs.wizard import (
    ConfigScreen,
    ConfirmModal,
    ExecutionScreen,
    HomeScreen,
    LanguageScreen,
    NewSessionScreen,
    PreviewScreen,
    RenameSessionModal,
    ResultScreen,
    SessionListScreen,
    WizardApp,
    WizardCheckbox,
    run_wizard,
    terminal_requirement_message,
    terminal_size_ok,
)
from qfs.wizard_state import (
    MODE_ADVANCED,
    MODE_SIMPLE,
    PHASE_CONFIG,
    PHASE_PREVIEW,
    STATUS_COMPLETED,
    STATUS_IN_PROGRESS,
    Session,
    SessionOptions,
    SessionStore,
    filter_and_sort_sessions,
    status_category,
    validate_session_name,
)


from tests.helpers import write_file


def test_prepare_sync_and_execute_prepared_with_observer(tmp_path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    write_file(src, "nested/a.txt", b"new-content", mtime_ns=1_600_000_000_000_000_000)
    write_file(dst, "nested/a.txt", b"old-content")
    write_file(dst, "extra.txt", b"extra")
    prepared = prepare_sync(
        src,
        dst,
        ExcludeRules(()),
        SyncOptions(delete=True, yes=True),
        emit=lambda _line: None,
    )
    assert prepared.validation_error is None
    assert prepared.plan.noop_files == 0
    controls = []
    lines: list[str] = []
    result = execute_prepared(
        prepared,
        emit=lines.append,
        transfer_observer=lambda control, plan: controls.append((control, plan)),
    )
    assert result.exit_code == 0
    assert result.transferred == 1
    assert result.deleted == 1
    assert (dst / "nested" / "a.txt").read_bytes() == b"new-content"
    assert not (dst / "extra.txt").exists()
    assert len(controls) == 1
    assert controls[0][0].snapshot().total_bytes > 0
    assert any("同步完成" in line for line in lines)


def _store(tmp_path) -> SessionStore:
    return SessionStore(tmp_path / "state")


def test_session_store_create_save_reload_and_delete(tmp_path) -> None:
    store = _store(tmp_path)
    session = store.create()
    assert session.name.startswith("session-")
    assert session.mode == MODE_SIMPLE
    assert session.status == STATUS_IN_PROGRESS
    assert session.phase == PHASE_CONFIG
    session.options.src = str(tmp_path / "src")
    session.options.dst = str(tmp_path / "dst")
    session.options.delete = True
    session.options.jobs = 3
    session.options.excludes = ["*.tmp", "!keep.tmp"]
    session.mode = MODE_ADVANCED
    session.phase = PHASE_PREVIEW
    store.save(session)

    loaded = store.get(session.id)
    assert loaded is not None
    assert loaded.name == session.name
    assert loaded.options.src == str(tmp_path / "src")
    assert loaded.options.dst == str(tmp_path / "dst")
    assert loaded.options.delete is True
    assert loaded.options.jobs == 3
    assert loaded.options.excludes == ["*.tmp", "!keep.tmp"]
    assert loaded.mode == MODE_ADVANCED
    assert loaded.phase == PHASE_PREVIEW

    assert store.find_by_name(session.name).id == session.id
    store.delete(session.id)
    assert store.get(session.id) is None
    assert store.list_sessions() == []


def test_session_names_validation_and_default_uniqueness(tmp_path) -> None:
    store = _store(tmp_path)
    first = store.create()
    assert validate_session_name("", existing=[first]) is not None
    assert validate_session_name("x" * 81, existing=[first]) is not None
    assert validate_session_name("bad/name", existing=[first]) is not None
    assert validate_session_name("bad:name", existing=[first]) is not None
    assert validate_session_name(first.name, existing=[first]) is not None
    assert validate_session_name(first.name, existing=[first], exclude_id=first.id) is None
    second = store.create(name="自定义会话")
    assert second.name == "自定义会话"
    assert store.find_by_name("自定义会话").id == second.id
    assert validate_session_name("自定义会话", existing=store.list_sessions()) is not None


def test_options_effective_simple_ignores_advanced_and_advanced_uses_all() -> None:
    opts = SessionOptions(
        src="S",
        dst="D",
        excludes=["*.tmp"],
        delete=True,
        force=True,
        no_quarantine=True,
        rehash=True,
        no_resume=True,
        jobs=4,
        retries=7,
        dry_run=True,
        yes=True,
    )
    simple = opts.effective(MODE_SIMPLE)
    assert simple.src == "S" and simple.dst == "D"
    assert simple.delete is False
    assert simple.force is False
    assert simple.excludes == []
    assert simple.jobs is None
    assert simple.retries == 3
    simple_sync = opts.to_sync_options(MODE_SIMPLE)
    assert simple_sync.delete is False
    assert simple_sync.resume is True
    assert simple_sync.retries == 3
    advanced = opts.effective(MODE_ADVANCED)
    assert advanced.delete is True
    assert advanced.force is True
    assert advanced.no_quarantine is True
    assert advanced.rehash is True
    assert advanced.no_resume is True
    assert advanced.jobs == 4
    assert advanced.retries == 7
    assert advanced.dry_run is True
    assert advanced.yes is True
    advanced_sync = opts.to_sync_options(MODE_ADVANCED)
    assert advanced_sync.no_quarantine is True
    assert advanced_sync.resume is False
    assert advanced_sync.jobs == 4
    assert advanced_sync.retries == 7


def test_session_search_filter_sort_and_status_categories(tmp_path) -> None:
    store = _store(tmp_path)
    done = store.create(name="alpha-backup")
    done.status = STATUS_COMPLETED
    done.options.src = r"R:\photos"
    done.options.dst = r"R:\archive"
    done.created_at = "2026-12-22T10:00:00+08:00"
    done.updated_at = "2026-12-22T11:00:00+08:00"
    store.save(done, touch=False)
    failed = store.create(name="beta-sync")
    failed.status = "failed"
    failed.options.src = r"R:\music"
    failed.updated_at = "2026-12-22T12:00:00+08:00"
    store.save(failed, touch=False)
    active = store.create(name="gamma-work")
    active.options.src = r"R:\docs"
    active.updated_at = "2026-12-22T09:00:00+08:00"
    store.save(active, touch=False)

    sessions = store.list_sessions()
    assert status_category(done) == "completed"
    assert status_category(failed) == "failed"
    assert status_category(active) == "unfinished"

    by_time = filter_and_sort_sessions(sessions, sort_by="updated", reverse=True)
    assert [s.name for s in by_time] == [
        "beta-sync",
        "alpha-backup",
        "gamma-work",
    ]
    filtered = filter_and_sort_sessions(sessions, status_filter="unfinished")
    assert [s.name for s in filtered] == ["gamma-work"]
    completed = filter_and_sort_sessions(sessions, status_filter="completed")
    assert [s.name for s in completed] == ["alpha-backup"]
    failed_only = filter_and_sort_sessions(sessions, status_filter="failed")
    assert [s.name for s in failed_only] == ["beta-sync"]
    searched = filter_and_sort_sessions(sessions, query="PHOTOS")
    assert [s.name for s in searched] == ["alpha-backup"]
    searched_path = filter_and_sort_sessions(sessions, query="music")
    assert [s.name for s in searched_path] == ["beta-sync"]
    sorted_names = filter_and_sort_sessions(
        sessions, sort_by="name", reverse=False
    )
    assert [s.name for s in sorted_names] == [
        "alpha-backup",
        "beta-sync",
        "gamma-work",
    ]


def test_default_name_timestamp_and_snapshot_roundtrip(tmp_path) -> None:
    from qfs.wizard_state import default_session_name

    assert default_session_name(datetime(2026, 12, 23, 8, 9, 10)) == (
        "session-20261223-080910"
    )
    session = Session(
        id="abc123",
        name="demo",
        mode=MODE_ADVANCED,
        status=STATUS_COMPLETED,
        phase="done",
        options=SessionOptions(src="R:\\s", dst="R:\\d", excludes=["*.log"]),
        summary={"transferred": 2, "deleted": 1, "failed": []},
    )
    restored = Session.from_dict(session.to_dict())
    assert restored == session


def test_terminal_size_requirement_and_non_tty_abort() -> None:
    assert terminal_size_ok(100, 30) is True
    assert terminal_size_ok(120, 40) is True
    assert terminal_size_ok(99, 30) is False
    assert terminal_size_ok(100, 29) is False
    set_language(Language.ZH_CN)
    message = terminal_requirement_message(80, 24)
    assert "100×30" in message
    assert "80×24" in message

    out = io.StringIO()
    err = io.StringIO()
    console = Console(
        out=out,
        err=err,
        inp=io.StringIO(),
        color_mode=ColorMode.NEVER,
    )
    assert run_wizard(console=console) == 2
    assert "交互式终端" in err.getvalue()


def test_wizard_textual_smoke_language_home_list_new_and_config(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("QFS_WIZARD_STATE_DIR", str(tmp_path / "state"))

    async def wait_for(app: WizardApp, screen_type: type, pilot) -> None:
        for _ in range(30):
            if isinstance(app.screen, screen_type):
                return
            await pilot.pause()
        raise AssertionError(
            f"expected {screen_type.__name__}, got {type(app.screen).__name__}"
        )

    async def scenario() -> None:
        store = _store(tmp_path)
        app = WizardApp(store=store)
        async with app.run_test(size=(120, 40)) as pilot:
            await wait_for(app, LanguageScreen, pilot)
            await pilot.click("#lang-en_us")
            await wait_for(app, HomeScreen, pilot)
            assert current_language() is Language.EN_US
            await pilot.click("#home-manage")
            await wait_for(app, SessionListScreen, pilot)
            await pilot.click("#session-back")
            await wait_for(app, HomeScreen, pilot)
            await pilot.click("#home-new")
            await wait_for(app, NewSessionScreen, pilot)
            await pilot.click("#new-create")
            await wait_for(app, ConfigScreen, pilot)
            assert app.current_session is not None
            assert app.current_session.mode == MODE_SIMPLE
            mode_select = app.screen.query_one("#cfg-mode", Select)
            assert mode_select.value == MODE_SIMPLE

    try:
        asyncio.run(scenario())
    finally:
        set_language(Language.ZH_CN)


def test_preview_keeps_footer_visible_and_scrolls_with_long_errors(
    tmp_path,
) -> None:
    set_language(Language.ZH_CN)
    store = _store(tmp_path)
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    pair = "/".join(
        [
            "long_pager_section_conflict",
            "nested_level_two_directory_segment_00",
            "nested_level_three_directory_segment_00",
            "nested_level_four_directory_segment_00",
            "very_long_file_name_for_pager_wrapping_demo_conflict_{index:02d}.txt",
        ]
    )
    for index in range(12):
        rel = pair.format(index=index)
        (src.joinpath(*rel.split("/")).parent).mkdir(
            parents=True, exist_ok=True
        )
        (src.joinpath(*rel.split("/"))).write_bytes(
            f"source file {index}".encode("ascii")
        )
        dst_child = dst.joinpath(*rel.split("/"))
        dst_child.mkdir(parents=True, exist_ok=True)
        (dst_child / "old.txt").write_bytes(b"old")
    prepared = prepare_sync(
        src,
        dst,
        ExcludeRules(()),
        SyncOptions(delete=True, force=False),
        emit=lambda _line: None,
    )
    assert prepared.validation_error is not None
    plan_lines: list[str] = []
    emit_plan(
        plan_lines.append,
        prepared.plan,
        delete=True,
        obstacles=prepared.obstacles,
    )
    session = store.create(name="preview-layout")
    session.mode = MODE_ADVANCED
    session.options.src = str(src)
    session.options.dst = str(dst)
    session.options.delete = True
    store.save(session)

    async def scenario() -> None:
        app = WizardApp(store=store)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            app.switch_screen(
                PreviewScreen(
                    session,
                    prepared,
                    plan_lines,
                    validation_error=prepared.validation_error,
                )
            )
            for _ in range(3):
                await pilot.pause()
            start = app.screen.query_one("#preview-start")
            hint = app.screen.query_one(".footer-hint")
            scroll = app.screen.query_one("#preview-scroll")
            assert start.disabled is False
            assert start.region.bottom <= 30
            assert hint.region.bottom <= 30
            assert scroll.max_scroll_y > 0
            start.focus()
            await pilot.pause()
            await pilot.click("#preview-start")
            await pilot.pause()
            assert isinstance(app.screen, ConfirmModal)
            assert app.screen._danger is True
            assert "永远无法恢复" in app.screen._message
            await pilot.click("#modal-no")
            await pilot.pause()
            assert isinstance(app.screen, PreviewScreen)
            assert session.options.force is False
            await pilot.press("pagedown")
            await pilot.pause()
            assert scroll.scroll_y > 0
            await pilot.press("end")
            await pilot.pause()
            assert scroll.scroll_y == scroll.max_scroll_y
            await pilot.press("home")
            await pilot.pause()
            assert scroll.scroll_y == 0
            await pilot.press("down")
            await pilot.pause()
            assert scroll.scroll_y == 1
            await pilot.press("up")
            await pilot.pause()
            assert scroll.scroll_y == 0

    try:
        asyncio.run(scenario())
    finally:
        set_language(Language.ZH_CN)


def _preview_lines(prepared) -> list[str]:
    lines: list[str] = []
    emit_plan(
        lines.append,
        prepared.plan,
        delete=prepared.options.delete,
        obstacles=prepared.obstacles,
        no_quarantine=prepared.options.no_quarantine,
    )
    return lines


async def _wait_screen(app: WizardApp, pilot, screen_type: type) -> None:
    for _ in range(120):
        if isinstance(app.screen, screen_type) and app.screen.is_mounted:
            await pilot.pause()
            return
        await pilot.pause()
    raise AssertionError(
        f"expected {screen_type.__name__}, got {type(app.screen).__name__}"
    )


def test_preview_confirmations_for_new_and_destructive_plans(tmp_path) -> None:
    set_language(Language.ZH_CN)
    store = _store(tmp_path)

    async def scenario() -> None:
        app = WizardApp(store=store)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause()
            # Non-destructive: only a new file, simple confirmation.
            src = tmp_path / "new-src"
            dst = tmp_path / "new-dst"
            src.mkdir()
            dst.mkdir()
            (src / "new.txt").write_bytes(b"new")
            prepared = prepare_sync(
                src,
                dst,
                ExcludeRules(()),
                SyncOptions(),
                emit=lambda _line: None,
            )
            session = store.create(name="non-destructive")
            session.mode = MODE_ADVANCED
            session.options.src = str(src)
            session.options.dst = str(dst)
            store.save(session)
            app.switch_screen(
                PreviewScreen(session, prepared, _preview_lines(prepared))
            )
            await pilot.pause()
            await pilot.pause()
            await pilot.click("#preview-start")
            await pilot.pause()
            assert isinstance(app.screen, ConfirmModal)
            assert app.screen._danger is False
            assert "确认开始执行吗" in app.screen._message
            await pilot.click("#modal-no")
            await pilot.pause()
            assert isinstance(app.screen, PreviewScreen)
            await pilot.click("#preview-start")
            await pilot.pause()
            await pilot.click("#modal-yes")
            await pilot.pause()
            await _wait_screen(app, pilot, ResultScreen)
            assert (dst / "new.txt").read_bytes() == b"new"

            # Destructive overwrite: --yes does not skip the wizard warning.
            src = tmp_path / "over-src"
            dst = tmp_path / "over-dst"
            src.mkdir()
            dst.mkdir()
            (src / "a.txt").write_bytes(b"new")
            (dst / "a.txt").write_bytes(b"old")
            prepared = prepare_sync(
                src,
                dst,
                ExcludeRules(()),
                SyncOptions(yes=True),
                emit=lambda _line: None,
            )
            session = store.create(name="overwrite")
            session.mode = MODE_ADVANCED
            session.options.src = str(src)
            session.options.dst = str(dst)
            session.options.yes = True
            store.save(session)
            app.switch_screen(
                PreviewScreen(session, prepared, _preview_lines(prepared))
            )
            await pilot.pause()
            await pilot.pause()
            await pilot.click("#preview-start")
            await pilot.pause()
            assert isinstance(app.screen, ConfirmModal)
            assert app.screen._danger is True
            assert "覆盖目标端已有文件：1 个" in app.screen._message
            assert "永远无法恢复" in app.screen._message
            await pilot.click("#modal-yes")
            await pilot.pause()
            await _wait_screen(app, pilot, ResultScreen)
            assert (dst / "a.txt").read_bytes() == b"new"

    try:
        asyncio.run(scenario())
    finally:
        set_language(Language.ZH_CN)


def test_preview_conflict_confirm_enables_delete_and_force_and_runs(
    tmp_path,
) -> None:
    set_language(Language.ZH_CN)
    store = _store(tmp_path)
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    (src / "conflict").write_bytes(b"src file")
    (dst / "conflict").mkdir()
    (dst / "conflict" / "old.txt").write_bytes(b"old")
    prepared = prepare_sync(
        src,
        dst,
        ExcludeRules(()),
        SyncOptions(delete=False, force=False),
        emit=lambda _line: None,
    )
    assert prepared.validation_error is not None
    lines = _preview_lines(prepared)
    session = store.create(name="conflicts", mode=MODE_SIMPLE)
    session.options.src = str(src)
    session.options.dst = str(dst)
    store.save(session)

    async def scenario() -> None:
        app = WizardApp(store=store)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause()
            app.switch_screen(
                PreviewScreen(
                    session,
                    prepared,
                    lines,
                    validation_error=prepared.validation_error,
                )
            )
            await pilot.pause()
            await pilot.pause()
            start = app.screen.query_one("#preview-start")
            assert start.disabled is False
            await pilot.click("#preview-start")
            await pilot.pause()
            assert isinstance(app.screen, ConfirmModal)
            assert app.screen._danger is True
            assert "永远无法恢复" in app.screen._message
            await pilot.click("#modal-no")
            await pilot.pause()
            assert isinstance(app.screen, PreviewScreen)
            assert session.mode == MODE_SIMPLE
            assert session.options.delete is False
            assert session.options.force is False
            await pilot.click("#preview-start")
            await pilot.pause()
            await pilot.click("#modal-yes")
            await pilot.pause()
            assert session.mode == MODE_ADVANCED
            assert session.options.delete is True
            assert session.options.force is True
            await _wait_screen(app, pilot, ResultScreen)
            assert (dst / "conflict").is_file()
            assert (dst / "conflict").read_bytes() == b"src file"

    try:
        asyncio.run(scenario())
    finally:
        set_language(Language.ZH_CN)


def test_wizard_checkbox_glyphs_and_toggle(tmp_path) -> None:
    set_language(Language.ZH_CN)
    store = _store(tmp_path)
    session = store.create(name="checkbox", mode=MODE_ADVANCED)
    session.options = SessionOptions(src="R:\\src", dst="R:\\dst")
    store.save(session)

    async def scenario() -> None:
        app = WizardApp(store=store)
        async with app.run_test(size=(160, 50)) as pilot:
            await pilot.pause()
            app.switch_screen(ConfigScreen(session))
            await pilot.pause()
            await pilot.pause()
            box = app.screen.query_one("#opt-delete", WizardCheckbox)
            assert box.value is False
            assert "[ ]" in box.render().plain
            assert "[✓]" not in box.render().plain
            await pilot.click("#opt-delete")
            await pilot.pause()
            assert box.value is True
            assert session.options.delete is True
            assert "[✓]" in box.render().plain
            box.focus()
            await pilot.pause()
            await pilot.press("space")
            await pilot.pause()
            assert box.value is False
            assert session.options.delete is False
            assert "[ ]" in box.render().plain

    try:
        asyncio.run(scenario())
    finally:
        set_language(Language.ZH_CN)


def test_session_rename_modal_validates_and_persists(tmp_path) -> None:
    set_language(Language.ZH_CN)
    store = _store(tmp_path)
    first = store.create(name="alpha-backup")
    second = store.create(name="beta-sync")
    second.updated_at = "2026-12-24T09:00:00+08:00"
    store.save(second, touch=False)
    first.updated_at = "2026-12-24T10:00:00+08:00"
    store.save(first, touch=False)

    async def scenario() -> None:
        app = WizardApp(store=store)
        app.current_session = first
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause()
            app.switch_screen(SessionListScreen())
            await pilot.pause()
            await pilot.pause()
            await pilot.press("f2")
            await pilot.pause()
            assert isinstance(app.screen, RenameSessionModal)
            field = app.screen.query_one("#rename-input", Input)
            error = app.screen.query_one("#rename-error", Label)
            assert field.value == "alpha-backup"

            field.value = "   "
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, RenameSessionModal)
            assert "不能为空" in str(error.content)

            field.value = "beta-sync"
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, RenameSessionModal)
            assert "已存在同名会话" in str(error.content)

            field.value = "gamma-archive"
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, SessionListScreen)
            loaded = store.get(first.id)
            assert loaded is not None and loaded.name == "gamma-archive"
            assert first.name == "gamma-archive"
            assert app.current_session is first
            assert app.current_session.name == "gamma-archive"

            await pilot.press("f2")
            await pilot.pause()
            assert isinstance(app.screen, RenameSessionModal)
            await pilot.click("#rename-cancel")
            await pilot.pause()
            assert isinstance(app.screen, SessionListScreen)
            assert store.get(first.id).name == "gamma-archive"

    try:
        asyncio.run(scenario())
    finally:
        set_language(Language.ZH_CN)


def test_preview_no_quarantine_confirmation_and_execution(tmp_path) -> None:
    set_language(Language.ZH_CN)
    store = _store(tmp_path)
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    (src / "node").write_bytes(b"new file")
    (dst / "node").mkdir()
    (dst / "node" / "old.txt").write_bytes(b"old")
    prepared = prepare_sync(
        src,
        dst,
        ExcludeRules(()),
        SyncOptions(delete=True, force=True, no_quarantine=True),
        emit=lambda _line: None,
    )
    assert prepared.validation_error is None
    session = store.create(name="purge-conflict", mode=MODE_ADVANCED)
    session.options.src = str(src)
    session.options.dst = str(dst)
    session.options.delete = True
    session.options.force = True
    session.options.no_quarantine = True
    store.save(session)

    async def scenario() -> None:
        app = WizardApp(store=store)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause()
            app.switch_screen(
                PreviewScreen(session, prepared, _preview_lines(prepared))
            )
            await pilot.pause()
            await pilot.pause()
            await pilot.click("#preview-start")
            await pilot.pause()
            assert isinstance(app.screen, ConfirmModal)
            assert "直接删除类型冲突项：1 个" in app.screen._message
            assert "不会保留隔离副本" in app.screen._message
            await pilot.click("#modal-yes")
            await pilot.pause()
            await _wait_screen(app, pilot, ResultScreen)
            assert (dst / "node").is_file()
            assert (dst / "node").read_bytes() == b"new file"
            quarantine = dst / ".qfs" / "quarantine"
            assert not quarantine.exists() or not any(quarantine.iterdir())

    try:
        asyncio.run(scenario())
    finally:
        set_language(Language.ZH_CN)


def test_config_no_quarantine_requires_delete_and_force(tmp_path) -> None:
    set_language(Language.ZH_CN)
    store = _store(tmp_path)
    session = store.create(name="cfg-check", mode=MODE_ADVANCED)
    session.options.src = str(tmp_path / "src")
    session.options.dst = str(tmp_path / "dst")
    store.save(session)

    async def scenario() -> None:
        app = WizardApp(store=store)
        async with app.run_test(size=(160, 50)) as pilot:
            await pilot.pause()
            app.switch_screen(ConfigScreen(session))
            await pilot.pause()
            await pilot.pause()
            box = app.screen.query_one("#opt-no-quarantine", WizardCheckbox)
            box.value = True
            await pilot.pause()
            await pilot.click("#cfg-next")
            await pilot.pause()
            error = app.screen.query_one("#cfg-error", Label)
            assert "--no-quarantine" in str(error.content)

    try:
        asyncio.run(scenario())
    finally:
        set_language(Language.ZH_CN)
