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

"""Persistent wizard sessions and session-list queries."""

from __future__ import annotations

import json
import os
import sys
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from qfs.net.uri import DEFAULT_PORT, format_endpoint
from qfs.sync import SyncOptions

DST_LOCAL = "local"
DST_REMOTE = "remote"

STATUS_IN_PROGRESS = "in_progress"
STATUS_FAILED = "failed"
STATUS_COMPLETED = "completed"

PHASE_CONFIG = "config"
PHASE_PREVIEW = "preview"
PHASE_TRANSFER = "transfer"
PHASE_DONE = "done"

MODE_SIMPLE = "simple"
MODE_ADVANCED = "advanced"

NAME_MAX_LENGTH = 80
_STATE_DIR_ENV = "QFS_WIZARD_STATE_DIR"


def default_state_base() -> Path:
    override = os.environ.get(_STATE_DIR_ENV)
    if override and override.strip():
        return Path(os.path.expanduser(override.strip()))
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if base:
            return Path(base) / "qfs" / "wizard"
        return Path.home() / "AppData" / "Local" / "qfs" / "wizard"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "qfs" / "wizard"
    base = os.environ.get("XDG_STATE_HOME")
    if base:
        return Path(base) / "qfs" / "wizard"
    return Path.home() / ".local" / "state" / "qfs" / "wizard"


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def default_session_name(now: datetime | None = None) -> str:
    moment = now or datetime.now()
    return moment.strftime("session-%Y%m%d-%H%M%S")


def format_timestamp(value: str) -> str:
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return value
    return moment.strftime("%Y-%m-%d %H:%M:%S")


@dataclass(slots=True)
class SessionOptions:
    src: str = ""
    dst: str = ""
    excludes: list[str] = field(default_factory=list)
    delete: bool = False
    force: bool = False
    no_quarantine: bool = False
    rehash: bool = False
    no_resume: bool = False
    jobs: int | None = None
    retries: int = 3
    dry_run: bool = False
    yes: bool = False
    dst_type: str = DST_LOCAL
    remote_peer_id: str = ""
    remote_peer_name: str = ""
    remote_host: str = ""
    remote_port: int = DEFAULT_PORT
    remote_alias: str = ""
    remote_subpath: str = ""
    remote_mode: str = ""

    @property
    def is_remote(self) -> bool:
        return self.dst_type == DST_REMOTE

    def remote_uri(self) -> str:
        host = self.remote_host or "?"
        endpoint = format_endpoint(host, int(self.remote_port or DEFAULT_PORT))
        alias = self.remote_alias or "?"
        suffix = f"/{self.remote_subpath}" if self.remote_subpath else ""
        return f"qfs://{endpoint}/{alias}{suffix}"

    def destination_text(self) -> str:
        return self.remote_uri() if self.is_remote else self.dst

    def to_dict(self) -> dict[str, Any]:
        return {
            "src": self.src,
            "dst": self.dst,
            "excludes": list(self.excludes),
            "delete": self.delete,
            "force": self.force,
            "no_quarantine": self.no_quarantine,
            "rehash": self.rehash,
            "no_resume": self.no_resume,
            "jobs": self.jobs,
            "retries": self.retries,
            "dry_run": self.dry_run,
            "yes": self.yes,
            "dst_type": self.dst_type,
            "remote_peer_id": self.remote_peer_id,
            "remote_peer_name": self.remote_peer_name,
            "remote_host": self.remote_host,
            "remote_port": self.remote_port,
            "remote_alias": self.remote_alias,
            "remote_subpath": self.remote_subpath,
            "remote_mode": self.remote_mode,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "SessionOptions":
        if not isinstance(data, dict):
            return cls()
        excludes = data.get("excludes")
        jobs = data.get("jobs")
        if not isinstance(jobs, int) or isinstance(jobs, bool):
            jobs = None
        retries = data.get("retries")
        if not isinstance(retries, int) or isinstance(retries, bool):
            retries = 3
        dst_type = data.get("dst_type")
        if dst_type not in (DST_LOCAL, DST_REMOTE):
            dst_type = DST_LOCAL
        port = data.get("remote_port", DEFAULT_PORT)
        if (
            not isinstance(port, int)
            or isinstance(port, bool)
            or not (1 <= port <= 65535)
        ):
            port = DEFAULT_PORT
        remote_mode = data.get("remote_mode")
        if not isinstance(remote_mode, str):
            remote_mode = ""
        return cls(
            src=str(data.get("src") or ""),
            dst=str(data.get("dst") or ""),
            excludes=[str(item) for item in excludes]
            if isinstance(excludes, list)
            else [],
            delete=bool(data.get("delete", False)),
            force=bool(data.get("force", False)),
            no_quarantine=bool(data.get("no_quarantine", False)),
            rehash=bool(data.get("rehash", False)),
            no_resume=bool(data.get("no_resume", False)),
            jobs=jobs if jobs and jobs > 0 else None,
            retries=max(0, retries),
            dry_run=bool(data.get("dry_run", False)),
            yes=bool(data.get("yes", False)),
            dst_type=dst_type,
            remote_peer_id=str(data.get("remote_peer_id") or ""),
            remote_peer_name=str(data.get("remote_peer_name") or ""),
            remote_host=str(data.get("remote_host") or ""),
            remote_port=port,
            remote_alias=str(data.get("remote_alias") or ""),
            remote_subpath=str(data.get("remote_subpath") or ""),
            remote_mode=remote_mode,
        )

    def _with_target(self, other: "SessionOptions") -> "SessionOptions":
        other.dst_type = self.dst_type
        other.remote_peer_id = self.remote_peer_id
        other.remote_peer_name = self.remote_peer_name
        other.remote_host = self.remote_host
        other.remote_port = self.remote_port
        other.remote_alias = self.remote_alias
        other.remote_subpath = self.remote_subpath
        other.remote_mode = self.remote_mode
        return other

    def effective(self, mode: str) -> "SessionOptions":
        """Simple mode uses only paths; advanced options apply only in advanced."""
        if mode == MODE_ADVANCED:
            return SessionOptions(
                src=self.src,
                dst=self.dst,
                excludes=list(self.excludes),
                delete=self.delete,
                force=self.force,
                no_quarantine=self.no_quarantine,
                rehash=self.rehash,
                no_resume=self.no_resume,
                jobs=self.jobs,
                retries=self.retries,
                dry_run=self.dry_run,
                yes=self.yes,
                dst_type=self.dst_type,
                remote_peer_id=self.remote_peer_id,
                remote_peer_name=self.remote_peer_name,
                remote_host=self.remote_host,
                remote_port=self.remote_port,
                remote_alias=self.remote_alias,
                remote_subpath=self.remote_subpath,
                remote_mode=self.remote_mode,
            )
        return self._with_target(
            SessionOptions(src=self.src, dst=self.dst)
        )

    def to_sync_options(self, mode: str) -> SyncOptions:
        opts = self.effective(mode)
        return SyncOptions(
            delete=opts.delete,
            force=opts.force,
            no_quarantine=opts.no_quarantine,
            dry_run=opts.dry_run,
            yes=opts.yes,
            rehash=opts.rehash,
            resume=not opts.no_resume,
            jobs=opts.jobs,
            retries=opts.retries,
        )


@dataclass(slots=True)
class Session:
    id: str
    name: str
    mode: str = MODE_SIMPLE
    status: str = STATUS_IN_PROGRESS
    phase: str = PHASE_CONFIG
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)
    options: SessionOptions = field(default_factory=SessionOptions)
    summary: dict[str, Any] | None = None
    last_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "mode": self.mode,
            "status": self.status,
            "phase": self.phase,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "options": self.options.to_dict(),
            "summary": self.summary,
            "last_error": self.last_error,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Session":
        session_id = str(data.get("id") or uuid.uuid4().hex[:12])
        name = str(data.get("name") or session_id)
        mode = data.get("mode")
        if mode not in (MODE_SIMPLE, MODE_ADVANCED):
            mode = MODE_SIMPLE
        status = data.get("status")
        if status not in (STATUS_IN_PROGRESS, STATUS_FAILED, STATUS_COMPLETED):
            status = STATUS_IN_PROGRESS
        phase = data.get("phase")
        if phase not in (PHASE_CONFIG, PHASE_PREVIEW, PHASE_TRANSFER, PHASE_DONE):
            phase = PHASE_CONFIG
        summary = data.get("summary")
        if not isinstance(summary, dict):
            summary = None
        last_error = data.get("last_error")
        if not isinstance(last_error, str) or not last_error:
            last_error = None
        created = str(data.get("created_at") or now_iso())
        updated = str(data.get("updated_at") or created)
        return cls(
            id=session_id,
            name=name,
            mode=mode,
            status=status,
            phase=phase,
            created_at=created,
            updated_at=updated,
            options=SessionOptions.from_dict(data.get("options")),
            summary=summary,
            last_error=last_error,
        )


def status_category(session: Session) -> str:
    if session.status == STATUS_COMPLETED:
        return "completed"
    if session.status == STATUS_FAILED:
        return "failed"
    return "unfinished"


def validate_session_name(
    name: str,
    *,
    existing: Iterable[Session] = (),
    exclude_id: str | None = None,
) -> str | None:
    """Return a localized error message, or None if the name is valid."""
    from qfs.i18n import tr

    cleaned = name.strip()
    if not cleaned:
        return tr("会话名称不能为空。")
    if len(cleaned) > NAME_MAX_LENGTH:
        return tr("会话名称不能超过 {max} 个字符。").format(max=NAME_MAX_LENGTH)
    if any(
        ord(char) < 32 or char in '\\/:*?"<>|'
        for char in cleaned
    ):
        return tr("会话名称包含不允许的字符（不能含 \\ / : * ? \" < > | 或控制字符）。")
    folded = cleaned.casefold()
    for session in existing:
        if session.id == exclude_id:
            continue
        if session.name.strip().casefold() == folded:
            return tr("已存在同名会话：{name}").format(name=cleaned)
    return None


class SessionStore:
    def __init__(self, base_dir: Path | None = None) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else default_state_base()
        self.sessions_dir = self.base_dir / "sessions"

    def _path(self, session_id: str) -> Path:
        safe = "".join(
            char for char in session_id if char.isalnum() or char in "_-"
        )
        return self.sessions_dir / f"{safe}.json"

    def list_sessions(self) -> list[Session]:
        if not self.sessions_dir.exists():
            return []
        sessions: list[Session] = []
        for path in sorted(self.sessions_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeError):
                continue
            if not isinstance(data, dict):
                continue
            try:
                sessions.append(Session.from_dict(data))
            except Exception:
                continue
        return sessions

    def get(self, session_id: str) -> Session | None:
        path = self._path(session_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError):
            return None
        if not isinstance(data, dict):
            return None
        session = Session.from_dict(data)
        return session if session.id == session_id else None

    def find_by_name(self, name: str) -> Session | None:
        folded = name.strip().casefold()
        for session in self.list_sessions():
            if session.name.strip().casefold() == folded:
                return session
        return None

    def find(self, id_or_name: str) -> Session | None:
        by_id = self.get(id_or_name)
        if by_id is not None:
            return by_id
        return self.find_by_name(id_or_name)

    def latest_unfinished(self) -> Session | None:
        unfinished = [
            session
            for session in self.list_sessions()
            if status_category(session) == "unfinished"
        ]
        if not unfinished:
            return None
        unfinished.sort(key=lambda item: item.updated_at, reverse=True)
        return unfinished[0]

    def create(self, name: str | None = None, mode: str = MODE_SIMPLE) -> Session:
        existing = self.list_sessions()
        if name is None or not name.strip():
            base_name = default_session_name()
            taken = {item.name.casefold() for item in existing}
            candidate = base_name
            suffix = 2
            while candidate.casefold() in taken:
                candidate = f"{base_name}-{suffix}"
                suffix += 1
            name = candidate
        session_id = uuid.uuid4().hex[:12]
        while self._path(session_id).exists():
            session_id = uuid.uuid4().hex[:12]
        stamp = now_iso()
        session = Session(
            id=session_id,
            name=name.strip(),
            mode=mode if mode in (MODE_SIMPLE, MODE_ADVANCED) else MODE_SIMPLE,
            status=STATUS_IN_PROGRESS,
            phase=PHASE_CONFIG,
            created_at=stamp,
            updated_at=stamp,
        )
        self.save(session)
        return session

    def save(self, session: Session, *, touch: bool = True) -> None:
        if touch:
            session.updated_at = now_iso()
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        target = self._path(session.id)
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:6]}.tmp")
        payload = json.dumps(
            session.to_dict(), ensure_ascii=False, indent=2
        ) + "\n"
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
        except OSError:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def delete(self, session_id: str) -> None:
        try:
            self._path(session_id).unlink()
        except FileNotFoundError:
            pass


def filter_and_sort_sessions(
    sessions: Iterable[Session],
    *,
    query: str = "",
    status_filter: str = "all",
    sort_by: str = "updated",
    reverse: bool = True,
) -> list[Session]:
    """Search, filter and sort sessions for the management screen."""
    needle = query.strip().casefold()
    result: list[Session] = []
    for session in sessions:
        if status_filter != "all":
            if status_filter == "unfinished":
                if status_category(session) != "unfinished":
                    continue
            elif status_category(session) != status_filter:
                continue
        if needle:
            haystack = " ".join(
                (
                    session.name,
                    session.options.src,
                    session.options.dst,
                    session.options.destination_text(),
                    session.options.remote_peer_name,
                    session.options.remote_peer_id,
                    session.last_error or "",
                )
            ).casefold()
            if needle not in haystack:
                continue
        result.append(session)

    def key(item: Session) -> Any:
        if sort_by == "name":
            return item.name.casefold()
        if sort_by == "created":
            return item.created_at
        if sort_by == "status":
            return (status_category(item), item.name.casefold())
        if sort_by == "phase":
            return (item.phase, item.name.casefold())
        return item.updated_at

    result.sort(key=key, reverse=reverse)
    return result
