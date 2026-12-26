"""Structured exit codes and exceptions for Score2Audio v2."""
from __future__ import annotations


class ExitCode:
    OK = 0
    INPUT_ERROR = 2
    MISSING_DEPENDENCY = 3
    AUDIT_OR_OMR_BLOCKED = 4
    RENDER_FAILED = 5
    IO_ERROR = 6
    CANCELLED = 130


class Score2AudioError(Exception):
    """Domain error mapped to a deterministic CLI exit code."""

    def __init__(self, code: int, message: str, *, details: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
