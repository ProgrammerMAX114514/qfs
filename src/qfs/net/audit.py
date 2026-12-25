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

"""Agent JSONL audit log for remote operations."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from qfs.i18n import tr
from qfs.net.identity import ensure_private_dir, iso_now, restrict_private

_MAX_AUDIT_BYTES = 10 * 1024 * 1024


class AuditLog:
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = ensure_private_dir(state_dir)
        self.path = self.state_dir / "audit.jsonl"
        self._lock = threading.Lock()

    def _rotate_if_needed(self) -> None:
        try:
            if self.path.exists() and self.path.stat().st_size >= _MAX_AUDIT_BYTES:
                rotated = self.path.with_name("audit.jsonl.1")
                if rotated.exists():
                    rotated.unlink()
                os.replace(self.path, rotated)
                restrict_private(rotated, directory=False)
        except OSError:
            pass

    def write(
        self,
        *,
        operation: str,
        result: str,
        device: str | None = None,
        alias: str | None = None,
        subpath: str = "",
        error_code: str | None = None,
        bytes_transferred: int = 0,
        plan_digest: str | None = None,
        quarantine_id: str | None = None,
    ) -> None:
        record = {
            "time": iso_now(),
            "device": device,
            "root": alias,
            "subpath": subpath,
            "operation": operation,
            "result": result,
            "error_code": error_code,
            "bytes": int(bytes_transferred),
            "plan_digest": plan_digest,
            "quarantine_id": quarantine_id,
        }
        line = (
            json.dumps(record, ensure_ascii=False, separators=(",", ":"))
            + "\n"
        ).encode("utf-8")
        with self._lock:
            self._rotate_if_needed()
            fd = os.open(
                self.path,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                0o600,
            )
            try:
                os.write(fd, line)
                os.fsync(fd)
            except OSError as exc:
                raise OSError(
                    tr("写入审计日志失败：{error}").format(error=exc)
                ) from exc
            finally:
                os.close(fd)
            restrict_private(self.path, directory=False)
