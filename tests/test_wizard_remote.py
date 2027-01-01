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
import time
from pathlib import Path

from textual.widgets import Input, Label, Select

from qfs.agent_config import AgentConfigStore
from qfs.execution_store import unfinished_records
from qfs.i18n import Language, set_language
from qfs.models import Role
from qfs.net.client import RemoteSession, remote_hash
from qfs.net.execution_client import RemoteExecution
from qfs.net.identity import PeerStore
from qfs.net.pairing import pair_with_agent
from qfs.net.permissions import RootMode
from qfs.net.server import AgentServer
from qfs.wizard import (
    ConfigScreen,
    ConfirmModal,
    ErrorScreen,
    ExecutionScreen,
    PairingScreen,
    PreviewScreen,
    RemoteBrowserScreen,
    ResultScreen,
    SessionListScreen,
    WizardApp,
)
from qfs.wizard_state import (
    DST_LOCAL,
    DST_REMOTE,
    MODE_ADVANCED,
    MODE_SIMPLE,
    PHASE_PREVIEW,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_IN_PROGRESS,
    Session,
    SessionOptions,
    SessionStore,
    filter_and_sort_sessions,
)


class WizardRemoteEnv:
    def __init__(
        self,
        tmp_path: Path,
        monkeypatch,
        mode: str = "full",
        *,
        extra_roots: list[tuple[str, Path, str]] | None = None,
    ) -> None:
        self.root = tmp_path
        self.root.mkdir(parents=True, exist_ok=True)
        self.agent_state = tmp_path / "agent-state"
        self.client_state = tmp_path / "client-state"
        self.wizard_state = tmp_path / "wizard-state"
        self.src = tmp_path / "src"
        self.dst = tmp_path / "dst"
        self.src.mkdir()
        self.dst.mkdir()
        monkeypatch.setenv("QFS_AGENT_STATE_DIR", str(self.agent_state))
        monkeypatch.setenv("QFS_CLIENT_STATE_DIR", str(self.client_state))
        monkeypatch.setenv("QFS_WIZARD_STATE_DIR", str(self.wizard_state))
        store = AgentConfigStore(self.agent_state)
        store.add_root("backup", str(self.dst), RootMode(mode))
        if extra_roots:
            for alias, path, extra_mode in extra_roots:
                path.mkdir(parents=True, exist_ok=True)
                store.add_root(alias, str(path), RootMode(extra_mode))
        self.server = AgentServer(
            store.load(),
            state_dir=self.agent_state,
            host="127.0.0.1",
            port=0,
            checkpoint_bytes=8,
            checkpoint_seconds=0.05,
        )
        _host, self.port = self.server.bind()
        self.server.start_background()
        self.uri = f"qfs://127.0.0.1:{self.port}/backup"

    def pair(self, name: str = "wizard-agent"):
        invite = self.server.invitations.create_invitation()
        return pair_with_agent(
            "127.0.0.1",
            self.port,
            invite.code,
            client_state_dir_path=self.client_state,
            name=name,
        )

    def __enter__(self) -> "WizardRemoteEnv":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.server.stop()


def _store(tmp_path: Path) -> SessionStore:
    return SessionStore(tmp_path / "wizard-state")


def _remote_session(
    store: SessionStore,
    env: WizardRemoteEnv,
    *,
    name: str = "remote-session",
    mode: str = MODE_SIMPLE,
    alias: str = "backup",
    subpath: str = "",
    **options,
) -> Session:
    peer = PeerStore(env.client_state).list()[0]
    session = store.create(name=name, mode=mode)
    opts = session.options
    opts.src = str(env.src)
    opts.dst_type = DST_REMOTE
    opts.remote_peer_id = peer.id
    opts.remote_peer_name = peer.name
    opts.remote_host = peer.host
    opts.remote_port = peer.port
    opts.remote_alias = alias
    opts.remote_subpath = subpath
    for key, value in options.items():
        setattr(opts, key, value)
    store.save(session)
    return session


def _visible(app, selector: str) -> bool:
    try:
        widget = app.screen.query_one(selector)
        return widget.display and widget.region.width > 0 and widget.region.height > 0
    except Exception:  # noqa: BLE001
        return False


async def _wait(predicate, pilot, *, tries: int = 250) -> None:
    for _ in range(tries):
        if predicate():
            return
        await pilot.pause()
        await asyncio.sleep(0.02)
    raise AssertionError("condition not reached in time")


def _label_text(widget: Label) -> str:
    try:
        content = widget.content
        return content.plain if hasattr(content, "plain") else str(content)
    except Exception:  # noqa: BLE001
        return ""


def _static_text(widget) -> str:
    try:
        content = widget.content
        return content.plain if hasattr(content, "plain") else str(content)
    except Exception:  # noqa: BLE001
        try:
            return str(widget.render())
        except Exception:  # noqa: BLE001
            return ""


def test_remote_session_options_roundtrip_legacy_and_search(tmp_path) -> None:
    legacy = SessionOptions.from_dict(
        {"src": "S", "dst": "D", "delete": True, "retries": 5}
    )
    assert legacy.dst_type == DST_LOCAL
    assert legacy.is_remote is False
    assert legacy.destination_text() == "D"
    assert legacy.delete is True
    assert legacy.retries == 5

    remote = SessionOptions(
        src="S",
        dst="D-local-kept",
        dst_type=DST_REMOTE,
        remote_peer_id="a" * 64,
        remote_peer_name="office",
        remote_host="192.168.1.20",
        remote_port=7443,
        remote_alias="backup",
        remote_subpath="photos/2026",
        remote_mode="full",
        delete=True,
    )
    loaded = SessionOptions.from_dict(remote.to_dict())
    assert loaded.dst_type == DST_REMOTE
    assert loaded.remote_peer_id == "a" * 64
    assert loaded.remote_peer_name == "office"
    assert loaded.remote_host == "192.168.1.20"
    assert loaded.remote_port == 7443
    assert loaded.remote_alias == "backup"
    assert loaded.remote_subpath == "photos/2026"
    assert loaded.remote_mode == "full"
    assert loaded.dst == "D-local-kept"
    assert (
        loaded.destination_text()
        == "qfs://192.168.1.20:7443/backup/photos/2026"
    )

    simple = remote.effective(MODE_SIMPLE)
    assert simple.is_remote is True
    assert simple.remote_alias == "backup"
    assert simple.dst == "D-local-kept"
    assert simple.delete is False
    advanced = remote.effective(MODE_ADVANCED)
    assert advanced.is_remote is True
    assert advanced.delete is True
    assert advanced.remote_subpath == "photos/2026"

    bad_port = SessionOptions.from_dict(
        {"remote_port": "oops", "dst_type": "weird"}
    )
    assert bad_port.remote_port == 7443
    assert bad_port.dst_type == DST_LOCAL

    store = _store(tmp_path)
    session = store.create(name="search-target")
    session.options = loaded
    store.save(session)
    sessions = store.list_sessions()
    assert filter_and_sort_sessions(sessions, query="office")
    assert filter_and_sort_sessions(sessions, query="photos")
    assert filter_and_sort_sessions(sessions, query="192.168.1.20")
    assert not filter_and_sort_sessions(sessions, query="missing")


def test_wizard_remote_pairing_roots_permission_and_browser(
    tmp_path, monkeypatch
) -> None:
    set_language(Language.ZH_CN)
    photos = tmp_path / "photos-root"
    with WizardRemoteEnv(
        tmp_path, monkeypatch, "full", extra_roots=[("photos", photos, "ro")]
    ) as env:
        (photos / "sub").mkdir()
        (photos / "top.txt").write_bytes(b"top")
        store = _store(tmp_path)
        session = store.create(name="pair-flow")
        session.options.src = str(env.src)
        store.save(session)
        invite = env.server.invitations.create_invitation()

        async def scenario() -> None:
            app = WizardApp(store=store)
            app.current_session = session
            async with app.run_test(size=(140, 45)) as pilot:
                await pilot.pause()
                app.switch_screen(ConfigScreen(session))
                await pilot.pause()
                app.screen.query_one("#cfg-dst-type", Select).value = DST_REMOTE
                await _wait(
                    lambda: session.options.dst_type == DST_REMOTE, pilot
                )
                await _wait(
                    lambda: app.screen.query_one("#remote-dst-panel").display,
                    pilot,
                )
                await pilot.click("#btn-pair")
                await _wait(lambda: isinstance(app.screen, PairingScreen), pilot)
                wrong = (
                    "AAAAA-AAAAA"
                    if invite.code != "AAAAA-AAAAA"
                    else "BBBBB-BBBBBB"
                )
                app.screen.query_one("#pair-host", Input).value = "127.0.0.1"
                app.screen.query_one("#pair-port", Input).value = str(env.port)
                app.screen.query_one("#pair-name", Input).value = "ui-agent"
                app.screen.query_one("#pair-code", Input).value = wrong
                await pilot.pause()
                await pilot.click("#pair-start")
                await _wait(
                    lambda: "配对失败" in _label_text(
                        app.screen.query_one("#pair-error", Label)
                    ),
                    pilot,
                )
                assert isinstance(app.screen, PairingScreen)
                app.screen.query_one("#pair-code", Input).value = invite.code
                await pilot.pause()
                await pilot.click("#pair-start")
                await _wait(
                    lambda: isinstance(app.screen, ConfigScreen)
                    and bool(session.options.remote_peer_id),
                    pilot,
                )
                peers = PeerStore(env.client_state).list()
                assert len(peers) == 1
                assert peers[0].name == "ui-agent"
                assert session.options.dst_type == DST_REMOTE
                assert session.options.remote_peer_id == peers[0].id
                assert session.options.remote_host == "127.0.0.1"
                assert session.options.remote_port == env.port

                await _wait(
                    lambda: isinstance(app.screen, ConfigScreen)
                    and app.screen.query("#cfg-remote-alias")
                    and session.options.remote_alias != ""
                    and app.screen.query_one(
                        "#cfg-remote-alias", Select
                    ).value
                    == session.options.remote_alias,
                    pilot,
                )
                alias_select = app.screen.query_one(
                    "#cfg-remote-alias", Select
                )
                assert alias_select.value == "backup"
                assert session.options.remote_mode == "full"
                mode_label = app.screen.query_one("#remote-mode-label")
                assert "full" in _static_text(mode_label)
                peer_label = app.screen.query_one("#remote-endpoint-label")
                assert "ui-agent" in _static_text(peer_label)
                assert peers[0].id in _static_text(peer_label)

                alias_select.value = "photos"
                await _wait(
                    lambda: session.options.remote_alias == "photos", pilot
                )
                assert session.options.remote_mode == "ro"
                assert "ro" in _static_text(mode_label)
                assert "不能写入" in _static_text(mode_label)

                await pilot.click("#btn-browse-remote")
                await _wait(
                    lambda: isinstance(app.screen, RemoteBrowserScreen), pilot
                )
                await _wait(
                    lambda: _visible(app, "#rb-entry-0"), pilot
                )
                # Invalid parent traversal is rejected inside the browser.
                app.screen.query_one("#rbrowse-path", Input).value = "../x"
                await pilot.pause()
                await pilot.click("#rbrowse-go")
                await _wait(
                    lambda: "无效" in _label_text(
                        app.screen.query_one("#rbrowse-error", Label)
                    ),
                    pilot,
                )
                await pilot.click("#rbrowse-root")
                await _wait(
                    lambda: _visible(app, "#rb-entry-0"), pilot
                )
                await pilot.click("#rb-entry-0")
                await _wait(
                    lambda: "sub"
                    in str(
                        _static_text(
                            app.screen.query_one("#rbrowse-current")
                        )
                    ),
                    pilot,
                )
                await pilot.click("#rbrowse-select")
                await _wait(
                    lambda: isinstance(app.screen, ConfigScreen), pilot
                )
                assert session.options.remote_subpath == "sub"
                assert (
                    app.screen.query_one("#remote-subpath-input", Input).value
                    == "sub"
                )

        try:
            asyncio.run(scenario())
        finally:
            set_language(Language.ZH_CN)


def test_wizard_remote_preview_confirm_execute_and_result(
    tmp_path, monkeypatch
) -> None:
    set_language(Language.ZH_CN)
    with WizardRemoteEnv(tmp_path, monkeypatch, "full") as env:
        env.pair()
        (env.src / "a.txt").write_bytes(b"new a")
        (env.src / "b.txt").write_bytes(b"new b")
        (env.dst / "a.txt").write_bytes(b"old a")
        (env.dst / "extra.txt").write_bytes(b"extra")
        store = _store(tmp_path)
        session = _remote_session(
            store,
            env,
            name="remote-run",
            mode=MODE_ADVANCED,
            delete=True,
            retries=2,
        )

        async def scenario() -> None:
            app = WizardApp(store=store)
            app.current_session = session
            async with app.run_test(size=(140, 45)) as pilot:
                await pilot.pause()
                app.switch_screen(ConfigScreen(session))
                await _wait(
                    lambda: isinstance(app.screen, ConfigScreen)
                    and app.screen.query("#cfg-remote-alias")
                    and session.options.remote_alias == "backup"
                    and app.screen.query_one(
                        "#cfg-remote-alias", Select
                    ).value
                    == "backup",
                    pilot,
                )
                await pilot.click("#cfg-next")
                await _wait(
                    lambda: isinstance(app.screen, PreviewScreen)
                    and _visible(app, "#preview-start"), pilot
                )
                preview = app.screen
                assert session.phase == PHASE_PREVIEW
                assert "qfs://" in str(preview._prepared.dst)
                assert preview.query_one("#preview-start").disabled is False
                await pilot.click("#preview-start")
                await _wait(lambda: isinstance(app.screen, ConfirmModal)
                    and _visible(app, "#modal-yes"), pilot)
                assert app.screen._danger is True
                assert "永远无法恢复" in app.screen._message
                await pilot.click("#modal-yes")
                await _wait(
                    lambda: isinstance(app.screen, ResultScreen)
                    and _visible(app, "#result-log"), pilot,
                    tries=400,
                )
                result = app.screen._result
                assert result.exit_code == 0
                assert result.transferred == 2
                assert result.deleted == 1
                assert (env.dst / "a.txt").read_bytes() == b"new a"
                assert (env.dst / "b.txt").read_bytes() == b"new b"
                assert not (env.dst / "extra.txt").exists()
                assert session.status == STATUS_COMPLETED
                assert unfinished_records(env.dst) == 0

        try:
            asyncio.run(scenario())
        finally:
            set_language(Language.ZH_CN)


def test_wizard_remote_permission_denied_before_writes(
    tmp_path, monkeypatch
) -> None:
    set_language(Language.ZH_CN)
    with WizardRemoteEnv(tmp_path, monkeypatch, "ro") as env:
        env.pair()
        (env.src / "a.txt").write_bytes(b"new")
        (env.dst / "a.txt").write_bytes(b"old")
        store = _store(tmp_path)
        session = _remote_session(store, env, name="ro-denied")

        async def scenario() -> None:
            app = WizardApp(store=store)
            app.current_session = session
            async with app.run_test(size=(140, 45)) as pilot:
                await pilot.pause()
                app.switch_screen(ConfigScreen(session))
                await _wait(
                    lambda: isinstance(app.screen, ConfigScreen)
                    and app.screen.query("#cfg-remote-alias")
                    and session.options.remote_alias == "backup"
                    and app.screen.query_one(
                        "#cfg-remote-alias", Select
                    ).value
                    == "backup",
                    pilot,
                )
                assert session.options.remote_mode == "ro"
                await pilot.click("#cfg-next")
                await _wait(lambda: isinstance(app.screen, ErrorScreen)
                    and _visible(app, "#error-log"), pilot)
                message = app.screen._message
                assert "权限不足" in message and "rw" in message
                assert session.status == STATUS_FAILED
                assert not (env.dst / ".qfs").exists()
                assert (env.dst / "a.txt").read_bytes() == b"old"

        try:
            asyncio.run(scenario())
        finally:
            set_language(Language.ZH_CN)


def test_wizard_remote_stale_baseline_fails_execution(
    tmp_path, monkeypatch
) -> None:
    set_language(Language.ZH_CN)
    with WizardRemoteEnv(tmp_path, monkeypatch, "full") as env:
        env.pair()
        (env.src / "a.txt").write_bytes(b"new")
        (env.dst / "a.txt").write_bytes(b"old")
        store = _store(tmp_path)
        session = _remote_session(store, env, name="stale")

        async def scenario() -> None:
            app = WizardApp(store=store)
            app.current_session = session
            async with app.run_test(size=(140, 45)) as pilot:
                await pilot.pause()
                app.switch_screen(ConfigScreen(session))
                await _wait(
                    lambda: isinstance(app.screen, ConfigScreen)
                    and app.screen.query("#cfg-remote-alias")
                    and session.options.remote_alias == "backup"
                    and app.screen.query_one(
                        "#cfg-remote-alias", Select
                    ).value
                    == "backup",
                    pilot,
                )
                await pilot.click("#cfg-next")
                await _wait(
                    lambda: isinstance(app.screen, PreviewScreen)
                    and _visible(app, "#preview-start"), pilot
                )
                # Destination changes after the preview was prepared.
                (env.dst / "late.txt").write_bytes(b"late")
                from qfs.exclude import ExcludeRules
                from qfs.net.uri import parse_remote_target

                target = parse_remote_target(env.uri)
                with RemoteSession(
                    target,
                    client_state_dir_path=env.client_state,
                ) as remote:
                    remote_hash(
                        remote,
                        target,
                        Role.DST,
                        ExcludeRules(()),
                    )
                await pilot.click("#preview-start")
                await _wait(lambda: isinstance(app.screen, ConfirmModal)
                    and _visible(app, "#modal-yes"), pilot)
                await pilot.click("#modal-yes")
                await _wait(lambda: isinstance(app.screen, ErrorScreen)
                    and _visible(app, "#error-log"), pilot)
                assert "规划后发生变化" in app.screen._message
                assert session.status == STATUS_FAILED
                assert (env.dst / "a.txt").read_bytes() == b"old"
                assert (env.dst / "late.txt").read_bytes() == b"late"

        try:
            asyncio.run(scenario())
        finally:
            set_language(Language.ZH_CN)


def test_wizard_remote_resume_from_saved_session(tmp_path, monkeypatch) -> None:
    set_language(Language.ZH_CN)
    with WizardRemoteEnv(tmp_path, monkeypatch, "full") as env:
        env.pair()
        (env.src / "resume.txt").write_bytes(b"resumed content")
        store = _store(tmp_path)
        session = _remote_session(store, env, name="resume-remote")
        session.phase = PHASE_PREVIEW
        store.save(session)

        async def scenario() -> None:
            app = WizardApp(store=store)
            app.current_session = session
            async with app.run_test(size=(140, 45)) as pilot:
                await pilot.pause()
                app.switch_screen(SessionListScreen())
                await _wait(
                    lambda: _visible(app, "#session-table"), pilot
                )
                row_text = " ".join(
                    str(cell)
                    for cell in app.screen.query_one(
                        "#session-table"
                    ).get_row_at(0)
                )
                assert "qfs://" in row_text
                app.open_session(session)
                await _wait(
                    lambda: isinstance(app.screen, PreviewScreen)
                    and _visible(app, "#preview-start"), pilot
                )
                assert "qfs://" in str(app.screen._prepared.dst)
                await pilot.click("#preview-start")
                await _wait(lambda: isinstance(app.screen, ConfirmModal)
                    and _visible(app, "#modal-yes"), pilot)
                await pilot.click("#modal-yes")
                await _wait(
                    lambda: isinstance(app.screen, ResultScreen)
                    and _visible(app, "#result-log"), pilot,
                    tries=400,
                )
                assert app.screen._result.exit_code == 0
                assert (env.dst / "resume.txt").read_bytes() == b"resumed content"
                assert unfinished_records(env.dst) == 0

        try:
            asyncio.run(scenario())
        finally:
            set_language(Language.ZH_CN)


def test_wizard_remote_temp_exit_during_transfer_keeps_checkpoints(
    tmp_path, monkeypatch
) -> None:
    set_language(Language.ZH_CN)
    with WizardRemoteEnv(tmp_path, monkeypatch, "full") as env:
        env.pair()
        (env.src / "a.txt").write_bytes(b"aaaaAAAA")
        (env.src / "b.txt").write_bytes(b"bbbbBBBB")
        store = _store(tmp_path)
        session = _remote_session(store, env, name="temp-exit")

        original_upload = RemoteExecution.upload

        def slow_upload(self, item, **kwargs):
            if item.entry.rel_path == "b.txt":
                control = kwargs.get("control")
                while True:
                    time.sleep(0.02)
                    if control is not None:
                        control.checkpoint()
            return original_upload(self, item, **kwargs)

        monkeypatch.setattr(RemoteExecution, "upload", slow_upload)

        async def scenario() -> None:
            app = WizardApp(store=store)
            app.current_session = session
            finished: list[str | None] = []

            def fake_finish_temp_exit(target=None) -> None:
                chosen = target or app.current_session
                if chosen is not None:
                    app.save_session(chosen)
                    finished.append(chosen.id)
                else:
                    finished.append(None)

            app.finish_temp_exit = fake_finish_temp_exit  # type: ignore[method-assign]
            async with app.run_test(size=(140, 45)) as pilot:
                await pilot.pause()
                app.switch_screen(ConfigScreen(session))
                await _wait(
                    lambda: isinstance(app.screen, ConfigScreen)
                    and app.screen.query("#cfg-remote-alias")
                    and session.options.remote_alias == "backup"
                    and app.screen.query_one(
                        "#cfg-remote-alias", Select
                    ).value
                    == "backup",
                    pilot,
                )
                await pilot.click("#cfg-next")
                await _wait(
                    lambda: isinstance(app.screen, PreviewScreen)
                    and _visible(app, "#preview-start"), pilot
                )
                await pilot.click("#preview-start")
                await _wait(lambda: isinstance(app.screen, ConfirmModal)
                    and _visible(app, "#modal-yes"), pilot)
                await pilot.click("#modal-yes")
                await _wait(
                    lambda: isinstance(app.screen, ExecutionScreen)
                    and _visible(app, "#transfer-view")
                    and getattr(app.screen, "_control", None) is not None,
                    pilot,
                )
                app.screen.request_temp_exit()
                await _wait(lambda: bool(finished), pilot, tries=400)
                assert session.status == STATUS_IN_PROGRESS
                assert session.phase == PHASE_PREVIEW
                loaded = store.get(session.id)
                assert loaded is not None
                assert loaded.phase == PHASE_PREVIEW
                assert loaded.status == STATUS_IN_PROGRESS
                assert unfinished_records(env.dst) == 1
                assert not (env.dst / "b.txt").exists()

        try:
            asyncio.run(scenario())
        finally:
            set_language(Language.ZH_CN)


def test_wizard_tracker_renders_dual_hash_progress() -> None:
    from rich.console import Console as RichConsole

    from qfs.wizard import _HashTracker, _TuiHashProgress

    set_language(Language.ZH_CN)

    def _plain(renderable, width: int = 100) -> str:
        buffer = io.StringIO()
        RichConsole(
            file=buffer,
            width=width,
            color_system=None,
            force_terminal=False,
            record=False,
        ).print(renderable)
        return buffer.getvalue()

    tracker = _HashTracker()
    src = _TuiHashProgress(tracker, "哈希表·src", Role.SRC)
    dst = _TuiHashProgress(tracker, "哈希表·dst", Role.DST)
    src.start(10, 1000)
    src.add_file(100)
    dst.apply_remote_progress(
        {
            "type": "hash_progress",
            "phase": "hashing",
            "files_done": 2,
            "files_total": 4,
            "bytes_done": 500,
            "bytes_total": 1000,
        }
    )
    text = _plain(tracker.render(100))
    assert "哈希表·src" in text and "10%" in text
    assert "哈希表·dst" in text and "50%" in text

    dst.apply_remote_progress(
        {
            "type": "hash_progress",
            "phase": "done",
            "files_done": 4,
            "files_total": 4,
            "bytes_done": 1000,
            "bytes_total": 1000,
        }
    )
    src.stop()
    text = _plain(tracker.render(100))
    assert text.count("100%") == 2
    set_language(Language.ZH_CN)


def test_wizard_remote_browser_pagination_load_more(tmp_path, monkeypatch) -> None:
    import qfs.wizard as wizard_module

    monkeypatch.setattr(wizard_module, "DIR_LIST_PAGE_LIMIT", 2)
    set_language(Language.ZH_CN)
    try:
        with WizardRemoteEnv(tmp_path, monkeypatch, "ro") as env:
            env.pair()
            for index in range(5):
                (env.dst / f"dir{index}").mkdir()
            store = _store(tmp_path)

            async def scenario() -> None:
                app = WizardApp(store=store)
                async with app.run_test(size=(120, 40)) as pilot:
                    screen = RemoteBrowserScreen(
                        host="127.0.0.1",
                        port=env.port,
                        alias="backup",
                    )
                    app.push_screen(screen)
                    await _wait(
                        lambda: isinstance(app.screen, RemoteBrowserScreen)
                        and len(app.screen._entries) == 2
                        and app.screen.query("#rb-entry-1")
                        and app.screen.query("#rbrowse-more"),
                        pilot,
                    )
                    assert app.screen._next_cursor == "dir1"
                    await pilot.click("#rbrowse-more")
                    await _wait(
                        lambda: len(app.screen._entries) == 4
                        and not app.screen._busy
                        and app.screen.query("#rb-entry-3")
                        and app.screen.query("#rbrowse-more"),
                        pilot,
                    )
                    assert app.screen._next_cursor == "dir3"
                    await pilot.click("#rbrowse-more")
                    await _wait(
                        lambda: len(app.screen._entries) == 5
                        and not app.screen._busy
                        and app.screen._next_cursor is None
                        and app.screen.query("#rb-entry-4")
                        and not app.screen.query("#rbrowse-more"),
                        pilot,
                    )
                    assert {entry["name"] for entry in app.screen._entries} == {
                        f"dir{index}" for index in range(5)
                    }

            asyncio.run(scenario())
    finally:
        set_language(Language.ZH_CN)
