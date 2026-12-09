"""The Telegram bot side: the YAML text, container checks, the DB sync and the
database queries for status, activation and safe deletion.

Database access goes through the operator's own psql command (config), so this
tool needs no database driver and no connection string of its own.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .errors import FactoryError, NeedsRebuild
from .runner import CommandResult, Runner

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")
_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def insert_image_character_id(yaml_text: str, character_id: str) -> str:
    """Put image_character_id into the YAML WITHOUT rewriting the rest of the text."""
    line = f"image_character_id: {character_id}"
    if re.search(r"(?m)^image_character_id\s*:.*$", yaml_text):
        return re.sub(r"(?m)^image_character_id\s*:.*$", line, yaml_text, count=1)
    match = re.search(r"(?m)^slug\s*:.*$", yaml_text)
    if not match:
        raise FactoryError("telegram.yaml içinde üst düzey 'slug:' satırı bulunamadı.")
    return yaml_text[: match.end()] + "\n" + line + yaml_text[match.end() :]


@dataclass
class SyncOutcome:
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)
    raw: str = ""


@dataclass
class DbRow:
    id: str
    is_active: bool
    sort_order: int | None


@dataclass
class Usage:
    """Rows in other tables that point at this character."""

    counts: dict[str, int]  # "table.column" -> rows

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    @property
    def blocking(self) -> dict[str, int]:
        return {k: v for k, v in self.counts.items() if v}


class TelegramSide:
    def __init__(self, cfg: Config, runner: Runner):
        self.cfg, self.runner = cfg, runner
        self.t = cfg.telegram

    # ------------------------------------------------------------ container
    @property
    def in_container(self) -> bool:
        return bool(self.t.container_exec)

    def _exec(self, args: list[str]) -> CommandResult:
        cmd = [*self.t.container_exec, *args] if self.in_container else args
        cwd = None if self.in_container else self.cfg.bot_dir
        return self.runner.run(cmd, cwd=cwd, timeout=self.t.command_timeout_seconds)

    def container_sees(self, container_path: str) -> bool | None:
        """True/False when we can tell whether the bot container sees this file;
        None when no container directory is configured (check skipped)."""
        if not self.in_container or not self.t.container_characters_dir:
            return None
        return self._exec(["test", "-f", container_path]).ok

    def require_container_files(self, slug: str, avatar_name: str) -> None:
        base = self.t.container_characters_dir.rstrip("/")
        avatars = (self.t.container_avatars_dir or f"{base}/avatars").rstrip("/")
        for label, path in ((f"{slug}.yaml", f"{base}/{slug}.yaml"), (f"avatars/{avatar_name}", f"{avatars}/{avatar_name}")):
            if self.container_sees(path) is False:
                raise NeedsRebuild(
                    f"Bot container'ı {label} dosyasını görmüyor. 'characters/' klasörü bot image'ına COPY edilmiş "
                    "(volume mount yok) ya da mount farklı bir yerde. Dosyalar sunucuda yazıldı ama bot onları ancak "
                    "image yeniden oluşturulup bot yeniden başlatılınca görür. Sync ÇALIŞTIRILMADI.\n"
                    "  1) Bot image'ını sen rebuild et ve botu restart et (bu araç yapmaz).\n"
                    f"  2) Sonra: python3 create_character.py resume {slug}   (Xavira'ya tekrar gidilmez, kredi harcanmaz)."
                )

    def mount_status(self) -> str | None:
        """'mounted' when characters/ is a volume/bind mount inside the bot container, 'baked' when it
        is part of the image, None when it cannot be told. Reads /proc/self/mountinfo (read only)."""
        if not self.in_container or not self.t.container_characters_dir:
            return None
        res = self._exec(["cat", "/proc/self/mountinfo"])
        if not res.ok or not res.stdout.strip():
            return None
        target = self.t.container_characters_dir.rstrip("/")
        for line in res.stdout.splitlines():
            parts = line.split()
            if len(parts) < 5:
                continue
            point = parts[4].rstrip("/")
            if point and (target == point or target.startswith(point + "/")):
                return "mounted"
        return "baked"

    def container_listing_differs(self) -> list[str] | None:
        """Host characters/*.yaml names that the container does not list (None = cannot check)."""
        if not self.in_container or not self.t.container_characters_dir:
            return None
        res = self._exec(["ls", "-1", self.t.container_characters_dir])
        if not res.ok:
            raise FactoryError(f"Container içinde {self.t.container_characters_dir} listelenemedi: {res.stderr.strip()[:200]}")
        seen = set(res.stdout.split())
        host = {p.name for p in self.cfg.bot_characters_dir.glob("*.yaml")}
        return sorted(host - seen)

    # ----------------------------------------------------------------- sync
    def sync(self) -> SyncOutcome:
        res = self._exec([self.t.python, "-m", "scripts.sync_characters"])
        text = res.stdout + ("\n" + res.stderr if res.stderr else "")
        if not res.ok and "created:" not in res.stdout:
            raise FactoryError(f"Senkron komutu başarısız (kod {res.returncode}): {text.strip()[:500]}")
        out = SyncOutcome(raw=text)
        for key, target in (("created", out.created), ("updated", out.updated), ("unchanged", out.unchanged)):
            m = re.search(rf"(?m)^{key}:\s*(.*)$", res.stdout)
            if m and m.group(1).strip() not in ("", "-"):
                target.extend(s.strip() for s in m.group(1).split(",") if s.strip())
        for m in re.finditer(r"(?m)^FAILED\s+([^:\s]+):\s*(.*)$", text):
            out.failed[m.group(1)] = m.group(2)
        return out

    # ------------------------------------------------------------------ db
    @property
    def has_db(self) -> bool:
        return bool(self.t.psql_command)

    def _psql(self, slug: str, sql: str) -> list[str]:
        if not self.has_db:
            raise FactoryError(
                "Veritabanı komutu ayarlı değil ([telegram] psql_command). Bu işlem için DB erişimi gerekir; config.toml'u doldur."
            )
        if not _SLUG.fullmatch(slug):
            raise FactoryError(f"Geçersiz slug: {slug!r}")
        cmd = [*self.t.psql_command, "-X", "-q", "-A", "-t", "-F", "|", "-v", "ON_ERROR_STOP=1", "-v", f"slug={slug}"]
        res = self.runner.run(cmd, input=sql, timeout=self.t.command_timeout_seconds)
        if not res.ok:
            raise FactoryError(f"Veritabanı sorgusu başarısız (kod {res.returncode}): {res.stderr.strip()[:300]}")
        return [line for line in res.stdout.splitlines() if line.strip()]

    def ping_db(self) -> None:
        self._psql("probe", "SELECT 1;")

    def get_row(self, slug: str) -> DbRow | None:
        lines = self._psql(slug, "SELECT id::text, is_active::text, coalesce(sort_order::text,'') FROM characters WHERE slug = :'slug';")
        if not lines:
            return None
        parts = lines[0].split("|")
        if len(parts) != 3 or parts[1] not in ("true", "false"):
            raise FactoryError(f"Beklenmeyen veritabanı cevabı: {lines[0][:100]!r}")
        return DbRow(parts[0], parts[1] == "true", int(parts[2]) if parts[2] else None)

    def set_active(self, slug: str, active: bool) -> bool:
        flag = "true" if active else "false"
        lines = self._psql(slug, f"UPDATE characters SET is_active = {flag} WHERE slug = :'slug' RETURNING is_active::text;")
        return bool(lines) and lines[0] == flag

    def usage(self, slug: str) -> Usage:
        """Count rows in EVERY table that references characters(id), discovered from the schema,
        so a table added later is covered automatically."""
        fks = self._psql(
            slug,
            "SELECT con.conrelid::regclass::text, a.attname FROM pg_constraint con "
            "JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = ANY (con.conkey) "
            "WHERE con.contype = 'f' AND con.confrelid = 'characters'::regclass ORDER BY 1, 2;",
        )
        pairs = []
        for line in fks:
            table, _, column = line.partition("|")
            if not _IDENT.fullmatch(table) or not _IDENT.fullmatch(column):
                raise FactoryError(f"Desteklenmeyen tablo/sütun adı: {line!r}; güvenli silme doğrulanamadı.")
            pairs.append((table, column))
        if not pairs:
            raise FactoryError("characters tablosuna bağlı yabancı anahtar bulunamadı; şema beklenmedik, silme doğrulanamadı.")
        union = " UNION ALL ".join(
            f"SELECT '{t}.{c}' || '|' || count(*) FROM {t} WHERE {c} = (SELECT id FROM characters WHERE slug = :'slug')"
            for t, c in pairs
        )
        counts = {}
        for line in self._psql(slug, union + ";"):
            key, _, n = line.rpartition("|")
            counts[key] = int(n)
        return Usage(counts)

    def row_json(self, slug: str) -> str | None:
        lines = self._psql(slug, "SELECT row_to_json(c)::text FROM characters c WHERE slug = :'slug';")
        return lines[0] if lines else None

    def delete_row(self, slug: str) -> bool:
        lines = self._psql(slug, "DELETE FROM characters WHERE slug = :'slug' RETURNING id::text;")
        return bool(lines)

    @staticmethod
    def pretty_row(raw: str) -> str:
        return json.dumps(json.loads(raw), indent=2, ensure_ascii=False)

    # --------------------------------------------------------------- files
    def avatar_files(self, slug: str) -> list[Path]:
        return [p for ext in ("jpg", "jpeg", "png", "webp") if (p := self.cfg.bot_avatars_dir / f"{slug}.{ext}").exists()]
