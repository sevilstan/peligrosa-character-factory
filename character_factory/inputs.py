"""Reading the three input files (telegram.yaml, xavira.json, website.json)."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

import yaml

from .errors import ValidationError

PASTE_END = "EOF"


@dataclass(frozen=True)
class RawInputs:
    telegram_text: str
    xavira_text: str
    website_text: str


def read_pasted(label: str, stream: TextIO | None = None, out: TextIO | None = None) -> str:
    """Read pasted text until a line that says EOF (or the stream ends)."""
    stream = stream or sys.stdin
    out = out or sys.stdout
    print(f"\n{label} içeriğini yapıştır; bitince tek başına bir satıra {PASTE_END} yaz ve Enter'a bas:", file=out)
    lines = []
    for line in stream:
        if line.strip() == PASTE_END:
            break
        lines.append(line)
    text = "".join(lines)
    if not text.strip():
        raise ValidationError([f"{label}: boş içerik."])
    return text


def read_file(path: str | Path, label: str) -> str:
    p = Path(path)
    if not p.is_file():
        raise ValidationError([f"{label}: dosya bulunamadı: {p}"])
    return p.read_text(encoding="utf-8")


def parse_yaml(text: str, label: str) -> dict:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValidationError([f"{label}: geçersiz YAML: {exc}"]) from exc
    if not isinstance(data, dict):
        raise ValidationError([f"{label}: kök değer bir eşleme (mapping) olmalı."])
    return data


def parse_json(text: str, label: str) -> dict:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValidationError([f"{label}: geçersiz JSON: {exc}"]) from exc
    if not isinstance(data, dict):
        raise ValidationError([f"{label}: kök değer bir nesne olmalı."])
    return data


@dataclass
class ParsedInputs:
    telegram_text: str
    telegram: dict
    xavira: dict
    website_character: dict
    new_tags: list[dict] = field(default_factory=list)
    new_groups: list[dict] = field(default_factory=list)
    xavira_text: str = ""
    website_text: str = ""


def parse_inputs(raw: RawInputs) -> ParsedInputs:
    telegram = parse_yaml(raw.telegram_text, "telegram.yaml")
    xavira = parse_json(raw.xavira_text, "xavira.json")
    website = parse_json(raw.website_text, "website.json")
    if "character" in website:
        character = website["character"]
        extra = set(website) - {"character", "new_tags", "new_groups"}
        if extra:
            raise ValidationError([f"website.json: bilinmeyen üst düzey anahtar(lar): {', '.join(sorted(extra))}"])
    else:  # a bare CharacterBase object is accepted too
        character = website
    if not isinstance(character, dict):
        raise ValidationError(["website.json: 'character' bir nesne olmalı."])
    new_tags = website.get("new_tags", []) if "character" in website else []
    new_groups = website.get("new_groups", []) if "character" in website else []
    if not isinstance(new_tags, list) or not all(isinstance(t, dict) for t in new_tags):
        raise ValidationError(["website.json: 'new_tags' nesne listesi olmalı."])
    if not isinstance(new_groups, list) or not all(isinstance(t, dict) for t in new_groups):
        raise ValidationError(["website.json: 'new_groups' nesne listesi olmalı."])
    return ParsedInputs(raw.telegram_text, telegram, xavira, character, new_tags, new_groups, raw.xavira_text, raw.website_text)
