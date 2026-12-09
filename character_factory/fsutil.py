"""Small, careful file helpers: atomic writes, hashes, backups."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import time
from pathlib import Path


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def atomic_write(path: Path, data: bytes) -> None:
    """Write next to the target and rename, so a crash never leaves half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write(path, text.encode("utf-8"))


def timestamp() -> str:
    return time.strftime("%Y%m%dT%H%M%S")


def backup_file(path: Path, backup_dir: Path, label: str) -> Path | None:
    """Copy an existing file into backup_dir; returns the copy (None if absent)."""
    if not path.exists():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"{label}.{timestamp()}.bak"
    counter = 1
    while target.exists():
        target = backup_dir / f"{label}.{timestamp()}-{counter}.bak"
        counter += 1
    shutil.copy2(path, target)
    return target
