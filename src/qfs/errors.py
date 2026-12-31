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

"""Error types shared by qfs modules."""

from __future__ import annotations


class QfsError(Exception):
    """Base error carrying the intended process exit code."""

    exit_code = 2


class UsageError(QfsError):
    """Invalid command line arguments or incompatible options."""


class RootError(QfsError):
    """Invalid, overlapping, or unsafe root path."""


class LockError(QfsError):
    """A root is already locked by another qfs process."""


class TableError(QfsError):
    """Hash table is missing, corrupt, or incompatible."""


class TableVersionError(TableError):
    """Hash table uses an older schema and must be rebuilt."""

    def __init__(
        self, message: str, *, found: int, current: int
    ) -> None:
        super().__init__(message)
        self.found = found
        self.current = current


class PortableError(QfsError):
    """Portable snapshot encoding, decoding, or conversion failed."""


class RemoteError(QfsError):
    """A remote agent operation failed or could not be authenticated."""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        args: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.args_data = args or {}


class ProtocolError(RemoteError):
    """A framed protocol message was malformed or unsupported."""


class SnapshotError(QfsError):
    """Offline snapshot signing, verification, or storage failed."""


class ScanError(QfsError):
    """A scan or hash pass could not produce a complete snapshot."""

    def __init__(self, message: str, errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.errors = errors or []


class PlanError(QfsError):
    """Planning could not proceed because of conflicts or stale state."""


class TransferError(QfsError):
    """Single-file transfer failed."""


class SourceChangedError(TransferError):
    """Source content no longer matches the planned digest."""


class CancelledError(QfsError):
    """Operation was cancelled by the user."""

    exit_code = 130
