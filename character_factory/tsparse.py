"""A tiny scanner for the TypeScript we edit (arrays and object literals).

It only understands what a catalog file needs: brackets, strings, template
literals and comments. That is enough to find the end of an array or an object
without being fooled by a bracket inside a description text.
"""

from __future__ import annotations

from dataclasses import dataclass

OPENERS = {"[": "]", "{": "}", "(": ")"}
CLOSERS = set(OPENERS.values())


def skip_literal(text: str, i: int) -> int:
    """If a string or comment starts at i, return the index after it, else i."""
    ch = text[i]
    if ch in "\"'`":
        j = i + 1
        while j < len(text):
            if text[j] == "\\":
                j += 2
                continue
            if text[j] == ch:
                return j + 1
            j += 1
        raise ValueError("unterminated string")
    if text.startswith("//", i):
        j = text.find("\n", i)
        return len(text) if j < 0 else j
    if text.startswith("/*", i):
        j = text.find("*/", i + 2)
        if j < 0:
            raise ValueError("unterminated comment")
        return j + 2
    return i


def find_matching(text: str, open_idx: int) -> int:
    """Index of the bracket that closes the one at open_idx."""
    stack = [OPENERS[text[open_idx]]]
    i = open_idx + 1
    while i < len(text):
        j = skip_literal(text, i)
        if j != i:
            i = j
            continue
        ch = text[i]
        if ch in OPENERS:
            stack.append(OPENERS[ch])
        elif ch in CLOSERS:
            if ch != stack[-1]:
                raise ValueError(f"mismatched bracket at {i}")
            stack.pop()
            if not stack:
                return i
        i += 1
    raise ValueError("unbalanced brackets")


def split_top_level(text: str, open_idx: int, close_idx: int) -> list[tuple[int, int]]:
    """Spans (start, end) of the comma separated items directly inside a bracket pair.

    Whitespace around an item is trimmed; empty items (trailing comma) are skipped.
    """
    spans: list[tuple[int, int]] = []
    depth = 0
    start = open_idx + 1
    i = open_idx + 1
    while i < close_idx:
        j = skip_literal(text, i)
        if j != i:
            i = j
            continue
        ch = text[i]
        if ch in OPENERS:
            depth += 1
        elif ch in CLOSERS:
            depth -= 1
        elif ch == "," and depth == 0:
            spans.append((start, i))
            start = i + 1
        i += 1
    spans.append((start, close_idx))
    trimmed = []
    for a, b in spans:
        while a < b:  # leading whitespace and comments belong to no item
            if text[a].isspace():
                a += 1
            elif text.startswith("//", a):
                nl = text.find("\n", a)
                a = b if nl < 0 else nl
            elif text.startswith("/*", a):
                end = text.find("*/", a + 2)
                a = b if end < 0 else end + 2
            else:
                break
        while b > a and text[b - 1].isspace():
            b -= 1
        if a < b:
            trimmed.append((a, b))
    return trimmed


@dataclass(frozen=True)
class Field:
    key: str
    key_start: int
    value_start: int
    value_end: int

    def value(self, text: str) -> str:
        return text[self.value_start : self.value_end]


def object_fields(text: str, open_idx: int, close_idx: int) -> list[Field]:
    """The `key: value` pairs directly inside an object literal."""
    fields = []
    for a, b in split_top_level(text, open_idx, close_idx):
        # key is an identifier or a quoted string, then a colon
        i = a
        if text[i] in "\"'":
            j = skip_literal(text, i)
            key = text[i + 1 : j - 1]
        else:
            j = i
            while j < b and (text[j].isalnum() or text[j] in "_$"):
                j += 1
            key = text[i:j]
        while j < b and text[j].isspace():
            j += 1
        if not key or j >= b or text[j] != ":":
            continue  # shorthand or spread: not something we read
        j += 1
        while j < b and text[j].isspace():
            j += 1
        fields.append(Field(key, i, j, b))
    return fields
