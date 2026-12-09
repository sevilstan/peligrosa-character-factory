"""Reads and edits the website's character catalog, tag lists and translations.

Everything here works on text and keeps the file's own formatting, so a review
diff shows only what was added. Nothing is written here: functions take text and
return new text; the pipeline decides when to write (and backs files up first).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .errors import FactoryError
from .tsparse import Field, find_matching, object_fields, split_top_level

INDENT = "  "
_IDENT = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")


# --------------------------------------------------------------------- catalog

@dataclass(frozen=True)
class Entry:
    start: int  # index of "{"
    end: int  # index after "}"
    id: str
    slug: str
    is_active: bool | None


def _array_bounds(text: str, name: str) -> tuple[int, int]:
    """Indexes of "[" and its matching "]" for `export const <name>...= [`."""
    match = re.search(rf"export\s+const\s+{re.escape(name)}\b[^=]*=\s*\[", text)
    if not match:
        raise FactoryError(f"'export const {name}' array not found in the catalog file.")
    open_idx = match.end() - 1
    return open_idx, find_matching(text, open_idx)


def _string_value(raw: str) -> str | None:
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        if raw[0] == '"':
            try:
                return json.loads(raw)
            except ValueError:
                pass
        return raw[1:-1]
    return None


def list_entries(text: str, name: str = "CHARACTERS") -> list[Entry]:
    open_idx, close_idx = _array_bounds(text, name)
    entries = []
    for a, b in split_top_level(text, open_idx, close_idx):
        if text[a] != "{":
            continue
        end = find_matching(text, a)
        fields = {f.key: f for f in object_fields(text, a, end)}
        ident = _string_value(fields["id"].value(text)) if "id" in fields else None
        slug = _string_value(fields["slug"].value(text)) if "slug" in fields else None
        active = None
        if "isActive" in fields:
            raw = fields["isActive"].value(text)
            active = True if raw == "true" else False if raw == "false" else None
        entries.append(Entry(a, end + 1, ident or "", slug or "", active))
    return entries


def find_entry(text: str, ident: str, name: str = "CHARACTERS") -> Entry | None:
    for entry in list_entries(text, name):
        if entry.id == ident or entry.slug == ident:
            return entry
    return None


def ts_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _localized(key: str, values: dict[str, str], pad: str) -> str:
    inner = "".join(f"{pad}{INDENT}{_prop(lang)}: {ts_string(values[lang])},\n" for lang in values)
    return f"{pad}{key}: {{\n{inner}{pad}}},\n"


def _prop(name: str) -> str:
    return name if _IDENT.match(name) else ts_string(name)


def render_entry(ch: dict, field_order: list[str] | None = None) -> str:
    """TypeScript text for one catalog entry, in the file's usual two-space style."""
    pad = INDENT * 2
    order = field_order or ["id", "slug", "name", "description", "personality", "age", "tags", "role", "openingMessage", "isActive", "isNew"]
    extra = [k for k in ch if k not in order]
    lines = [f"{INDENT}{{\n"]
    for key in [k for k in order if k in ch] + extra:
        value = ch[key]
        if isinstance(value, dict):
            lines.append(_localized(_prop(key), value, pad))
        elif isinstance(value, list):
            items = "".join(f"{pad}{INDENT}{ts_string(v)},\n" for v in value)
            lines.append(f"{pad}{_prop(key)}: [\n{items}{pad}],\n")
        elif isinstance(value, bool):
            lines.append(f"{pad}{_prop(key)}: {'true' if value else 'false'},\n")
        elif isinstance(value, (int, float)):
            lines.append(f"{pad}{_prop(key)}: {value},\n")
        else:
            lines.append(f"{pad}{_prop(key)}: {ts_string(str(value))},\n")
    lines.append(f"{INDENT}}},\n")
    return "".join(lines)


def insert_entry(text: str, entry_text: str, name: str = "CHARACTERS") -> str:
    """Append an entry at the end of the array (before the closing bracket line)."""
    open_idx, close_idx = _array_bounds(text, name)
    items = split_top_level(text, open_idx, close_idx)
    insert_at = text.rfind("\n", 0, close_idx) + 1  # start of the line that holds "]"
    if text[insert_at:close_idx].strip():  # "]" shares its line with something
        insert_at = close_idx
        entry_text = "\n" + entry_text
    new = text[:insert_at] + entry_text + text[insert_at:]
    if items:  # the previous last item needs a comma
        last_end = items[-1][1]
        probe = new[last_end : last_end + 1]
        if probe != ",":
            new = new[:last_end] + "," + new[last_end:]
    return new


def remove_entry(text: str, ident: str, name: str = "CHARACTERS") -> str:
    entry = find_entry(text, ident, name)
    if entry is None:
        raise FactoryError(f"'{ident}' is not in the website catalog.")
    start = text.rfind("\n", 0, entry.start) + 1
    end = entry.end
    if text[end : end + 1] == ",":
        end += 1
    while end < len(text) and text[end] in " \t":
        end += 1
    if text[end : end + 1] == "\n":
        end += 1
    return text[:start] + text[end:]


def set_bool_field(text: str, ident: str, key: str, value: bool, name: str = "CHARACTERS") -> str:
    entry = find_entry(text, ident, name)
    if entry is None:
        raise FactoryError(f"'{ident}' is not in the website catalog.")
    fields = {f.key: f for f in object_fields(text, entry.start, entry.end - 1)}
    literal = "true" if value else "false"
    if key in fields:
        f = fields[key]
        return text[: f.value_start] + literal + text[f.value_end :]
    close = entry.end - 1
    line_start = text.rfind("\n", 0, close) + 1
    return text[:line_start] + f"{INDENT * 2}{key}: {literal},\n" + text[line_start:]


def entry_flag(text: str, ident: str, key: str) -> bool | None:
    entry = find_entry(text, ident)
    if entry is None:
        return None
    for f in object_fields(text, entry.start, entry.end - 1):
        if f.key == key:
            raw = f.value(text)
            return True if raw == "true" else False if raw == "false" else None
    return None


# ----------------------------------------------------------------- type shape

@dataclass(frozen=True)
class TypeField:
    name: str
    optional: bool


def parse_type_fields(text: str, type_name: str = "CharacterBase") -> dict[str, TypeField] | None:
    """Fields of `export type CharacterBase = { ... }` in this file (None if absent)."""
    match = re.search(rf"export\s+type\s+{re.escape(type_name)}\s*=\s*\{{", text)
    if not match:
        return None
    open_idx = match.end() - 1
    close_idx = find_matching(text, open_idx)
    body = text[open_idx + 1 : close_idx]
    body = re.sub(r"//[^\n]*", "", body)
    out: dict[str, TypeField] = {}
    for part in re.split(r"[;\n]", body):
        m = re.match(r"\s*([A-Za-z_$][A-Za-z0-9_$]*)(\?)?\s*:", part)
        if m:
            out[m.group(1)] = TypeField(m.group(1), bool(m.group(2)))
    return out


def ensure_is_new_in_type(text: str, type_name: str = "CharacterBase") -> str:
    """Add `isNew?: boolean;` to the catalog's own CharacterBase when it lacks it."""
    fields = parse_type_fields(text, type_name)
    if fields is None or "isNew" in fields:
        return text
    match = re.search(rf"export\s+type\s+{re.escape(type_name)}\s*=\s*\{{", text)
    close_idx = find_matching(text, match.end() - 1)
    line_start = text.rfind("\n", 0, close_idx) + 1
    return text[:line_start] + f"{INDENT}isNew?: boolean;\n" + text[line_start:]


# ------------------------------------------------------------------ tag groups

def _tag_groups_span(text: str) -> tuple[int, int]:
    match = re.search(r"export\s+const\s+TAG_GROUPS\s*=\s*\{", text)
    if not match:
        raise FactoryError("'export const TAG_GROUPS' not found.")
    open_idx = match.end() - 1
    return open_idx, find_matching(text, open_idx)


def has_tag_groups(text: str) -> bool:
    return re.search(r"export\s+const\s+TAG_GROUPS\s*=\s*\{", text) is not None


def parse_tag_groups(text: str) -> dict[str, list[str]]:
    open_idx, close_idx = _tag_groups_span(text)
    groups: dict[str, list[str]] = {}
    for f in object_fields(text, open_idx, close_idx):
        raw = f.value(text)
        if raw.startswith("["):
            inner = raw[1:-1]
            groups[f.key] = [a or b for a, b in re.findall(r"\"([^\"]*)\"|'([^']*)'", inner)]
    return groups


def add_tag(text: str, group: str, tag: str) -> str:
    """Add a tag id to an existing group of TAG_GROUPS (no-op when already there)."""
    open_idx, close_idx = _tag_groups_span(text)
    fields = {f.key: f for f in object_fields(text, open_idx, close_idx)}
    if group not in fields:
        raise FactoryError(f"Tag group '{group}' does not exist in TAG_GROUPS.")
    f = fields[group]
    raw = f.value(text)
    existing = [a or b for a, b in re.findall(r"\"([^\"]*)\"|'([^']*)'", raw)]
    if tag in existing:
        return text
    arr_open = f.value_start
    arr_close = find_matching(text, arr_open)
    if "\n" in text[arr_open:arr_close]:
        line_start = text.rfind("\n", 0, arr_close) + 1
        return text[:line_start] + f"{INDENT * 2}{ts_string(tag)},\n" + text[line_start:]
    before = text[arr_open + 1 : arr_close].rstrip()
    sep = "" if (not before or before.endswith(",")) else ","
    return text[: arr_open + 1] + before + sep + (" " if before else "") + ts_string(tag) + text[arr_close:]


def add_group(text: str, group: str, tags: list[str]) -> str:
    open_idx, close_idx = _tag_groups_span(text)
    if group in {f.key for f in object_fields(text, open_idx, close_idx)}:
        raise FactoryError(f"Tag group '{group}' already exists.")
    line_start = text.rfind("\n", 0, close_idx) + 1
    items = "".join(f"{INDENT * 2}{ts_string(t)},\n" for t in tags)
    block = f"{INDENT}{_prop(group)}: [\n{items}{INDENT}],\n"
    return text[:line_start] + block + text[line_start:]


def tag_group_of(groups: dict[str, list[str]], tag: str) -> str | None:
    for name, tags in groups.items():
        if tag in tags:
            return name
    return None


# --------------------------------------------------------------- translations

def load_messages(text: str) -> dict:
    return json.loads(text) if text.strip() else {}


def dump_messages(original_text: str, data: dict) -> str:
    """Same layout the file already uses (2-space JSON, same trailing newline)."""
    out = json.dumps(data, indent=2, ensure_ascii=False)
    return out + ("\n" if original_text.endswith("\n") else "")


def messages_are_canonical(text: str) -> bool:
    """True when re-dumping the file reproduces it byte for byte (safe to rewrite)."""
    try:
        return dump_messages(text, load_messages(text)) == text
    except ValueError:
        return False


def has_character_labels(data: dict) -> bool:
    return isinstance(data.get("characters", {}).get("list", {}).get("tags"), dict)


def label_map(data: dict) -> dict[str, str]:
    return dict(data.get("characters", {}).get("list", {}).get("tags", {}))


def group_labels(data: dict) -> dict[str, str]:
    return dict(data.get("characters", {}).get("list", {}).get("groups", {}))


def add_labels(data: dict, tag_labels: dict[str, str], new_group_labels: dict[str, str] | None = None) -> dict:
    """Return a copy with labels added. Existing labels are never changed."""
    new = json.loads(json.dumps(data))
    lst = new["characters"]["list"]
    for tag, label in tag_labels.items():
        lst["tags"].setdefault(tag, label)
    for group, label in (new_group_labels or {}).items():
        lst.setdefault("groups", {}).setdefault(group, label)
    return new
