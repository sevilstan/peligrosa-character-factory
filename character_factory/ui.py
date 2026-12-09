"""Asking the operator, and handling the API key safely."""

from __future__ import annotations

import getpass
import logging
import os
import re
import stat
import sys
from pathlib import Path
from typing import Callable, Protocol

from .errors import FactoryError

YES = {"e", "evet", "y", "yes"}


class Prompter(Protocol):
    def say(self, text: str = "") -> None: ...
    def confirm(self, question: str) -> bool: ...
    def confirm_typed(self, question: str, expected: str) -> bool: ...
    def secret(self, prompt: str) -> str: ...


class Redactor:
    """Replaces known secrets (and bearer tokens) in anything we print or log."""

    def __init__(self) -> None:
        self._secrets: set[str] = set()

    def add(self, secret: str) -> None:
        if secret and len(secret) >= 6:
            self._secrets.add(secret)

    def __call__(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}", r"\1***", text)


class RedactingFilter(logging.Filter):
    def __init__(self, redactor: Redactor):
        super().__init__()
        self._redact = redactor

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self._redact(record.getMessage())
        record.args = ()
        return True


class ConsolePrompter:
    def __init__(self, redactor: Redactor, stdin=None, stdout=None, input_fn: Callable[[str], str] | None = None):
        self._redact = redactor
        self._out = stdout or sys.stdout
        self._input = input_fn or input

    def say(self, text: str = "") -> None:
        print(self._redact(text), file=self._out)

    def confirm(self, question: str) -> bool:
        return self._input(f"\n{question} [evet/hayır]: ").strip().lower() in YES

    def confirm_typed(self, question: str, expected: str) -> bool:
        return self._input(f"\n{question}\nOnaylamak için '{expected}' yaz: ").strip() == expected

    def secret(self, prompt: str) -> str:
        return getpass.getpass(prompt)


def read_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip().strip("'\"")
        values[key.strip().removeprefix("export ").strip()] = value
    return values


def dotenv_permission_warning(path: Path) -> str | None:
    try:
        mode = path.stat().st_mode
    except OSError:
        return None
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        return f"{path} başkaları tarafından okunabilir; 'chmod 600 {path}' çalıştır."
    return None


def get_api_key(env_name: str, prompter: Prompter, redactor: Redactor, dotenv: Path | None = None, environ=None) -> str:
    """Environment variable, then the .env file next to the tool, then a hidden prompt.
    The key is kept in memory only; it is never written anywhere by this tool."""
    environ = os.environ if environ is None else environ
    key = environ.get(env_name, "").strip()
    if not key and dotenv is not None:
        key = read_dotenv(dotenv).get(env_name, "").strip()
        warn = dotenv_permission_warning(dotenv) if key else None
        if warn:
            prompter.say(f"UYARI: {warn}")
    if not key:
        key = prompter.secret(f"{env_name} (yazarken görünmez): ").strip()
    if not key:
        raise FactoryError("Xavira API anahtarı verilmedi.")
    redactor.add(key)
    return key
