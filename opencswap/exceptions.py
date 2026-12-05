"""Custom exceptions for opencswap."""

from __future__ import annotations


class OpenCSwapError(Exception):
    """Base exception for all handled opencswap errors."""


class AccountNotFoundError(OpenCSwapError):
    """Raised when an account identifier cannot be resolved."""


class ConfigError(OpenCSwapError):
    """Raised when settings or configuration values are invalid."""


class CredentialError(OpenCSwapError):
    """Raised when OpenCode credentials cannot be read, refreshed, or written."""


class SwitchError(OpenCSwapError):
    """Raised when switching the active OpenCode account fails."""


class LoginError(OpenCSwapError):
    """Raised when OAuth device login or API-key connection fails."""


class LockError(OpenCSwapError):
    """Raised when acquiring a file lock times out."""


class ValidationError(OpenCSwapError):
    """Raised when user-supplied input fails validation."""
