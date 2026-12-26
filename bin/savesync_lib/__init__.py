"""SaveSync backend library for Omarchy + Windows dual-boot save synchronization."""

from __future__ import annotations

__version__ = "1.0.0"

# Canonical CLI exit codes (PLAN.md §4.2)
EXIT_OK = 0
EXIT_USAGE = 2
EXIT_LOCK_BUSY = 3
EXIT_CONFLICT = 4
EXIT_RUNNING = 5
EXIT_DRIVE_BLOCKED = 6
EXIT_UNSUPPORTED = 7
EXIT_IO_ERROR = 8

SCHEMA_VERSION = 1


class SaveSyncError(Exception):
    """Structured error mapped directly to CLI JSON error envelopes and exit codes."""

    def __init__(
        self,
        exit_code: int,
        error_code: str,
        message: str,
        details: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.error_code = error_code
        self.message = message
        self.details = details or {}
