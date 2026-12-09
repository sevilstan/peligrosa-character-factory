"""Running external commands (docker, psql, tsc). One small interface so tests can fake it."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0


class Runner(Protocol):
    def run(self, cmd: list[str], input: str | None = None, cwd: Path | None = None, timeout: float = 120.0) -> CommandResult: ...


class SubprocessRunner:
    def run(self, cmd: list[str], input: str | None = None, cwd: Path | None = None, timeout: float = 120.0) -> CommandResult:
        try:
            done = subprocess.run(  # noqa: S603 (argument list, no shell)
                cmd, input=input, cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=timeout, check=False
            )
        except FileNotFoundError:
            return CommandResult(127, "", f"command not found: {cmd[0]}")
        except subprocess.TimeoutExpired:
            return CommandResult(124, "", f"timed out after {timeout:.0f}s: {' '.join(cmd[:3])} ...")
        return CommandResult(done.returncode, done.stdout, done.stderr)
