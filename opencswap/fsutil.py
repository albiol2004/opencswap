"""Atomic file writes and advisory file locking."""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

from opencswap.exceptions import LockError

try:
    import fcntl
except ImportError:  # pragma: no cover - POSIX target
    fcntl = None  # type: ignore[assignment]


def ensure_private_dir(path: Path) -> None:
    """Create directory if missing with 0o700 permissions."""
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    """Atomically write text to ``path`` with restrictive permissions."""
    ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, payload: object, mode: int = 0o600) -> None:
    """Atomically write JSON to ``path``."""
    atomic_write_text(
        path,
        json.dumps(payload, indent=2) + "\n",
        mode=mode,
    )


class FileLock:
    """Advisory non-blocking-retry flock guard."""

    def __init__(self, lock_path: Path, timeout_s: float = 10.0) -> None:
        self.lock_path = lock_path
        self.timeout_s = timeout_s
        self._fd: int | None = None

    def acquire(self) -> None:
        ensure_private_dir(self.lock_path.parent)
        self._fd = os.open(
            str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600
        )
        if fcntl is None:  # pragma: no cover
            return
        deadline = time.monotonic() + self.timeout_s
        while True:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(self._fd)
                    self._fd = None
                    raise LockError(f"Timed out waiting for lock {self.lock_path}")
                time.sleep(0.05)

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> FileLock:
        self.acquire()
        return self

    def __exit__(self, *_args: object) -> None:
        self.release()
