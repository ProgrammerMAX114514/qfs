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
