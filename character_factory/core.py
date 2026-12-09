"""Shared machinery: the environment object, planned writes, applying and rolling back."""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import web_catalog as wc
from .config import Config
from .errors import Declined, FactoryError
from .fsutil import atomic_write, backup_file, sha256_bytes
from .runner import Runner
from .state import State, StateStore
from .telegram_side import TelegramSide
from .ui import Prompter, Redactor, get_api_key
from .validate import WebContext
from .xavira import XaviraClient

log = logging.getLogger("character_factory")


def canonical_hash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


@dataclass
class Env:
    cfg: Config
    prompter: Prompter
    runner: Runner
    redactor: Redactor
    client_factory: Callable[[str], XaviraClient]
    dotenv: Path | None = None
    environ: dict | None = None
    _client: XaviraClient | None = field(default=None, repr=False)

    @property
    def store(self) -> StateStore:
        return StateStore(self.cfg)

    @property
    def telegram(self) -> TelegramSide:
        return TelegramSide(self.cfg, self.runner)

    def client(self) -> XaviraClient:
        if self._client is None:
            key = get_api_key(self.cfg.xavira.api_key_env, self.prompter, self.redactor, self.dotenv, self.environ)
            self._client = self.client_factory(key)
        return self._client

    def say(self, text: str = "") -> None:
        self.prompter.say(text)
        log.info(self.redactor(text))

    def require(self, question: str, what: str) -> None:
        """Ask a yes/no question; 'no' stops the whole operation."""
        if not self.prompter.confirm(question):
            raise Declined(f"{what} onaylanmadı; işlem durduruldu. Hiçbir ek değişiklik yapılmadı.")


# ------------------------------------------------------------------- writes

@dataclass
class PlannedWrite:
    path: Path
    kind: str  # telegram_yaml | telegram_avatar | web_image | web_catalog | web_filter | web_messages
    data: bytes
    note: str = ""

    @property
    def existed(self) -> bool:
        return self.path.exists()

    @property
    def unchanged(self) -> bool:
        return self.path.exists() and self.path.read_bytes() == self.data

    @property
    def is_text(self) -> bool:
        return self.kind not in ("telegram_avatar", "web_image")


def render_plan(writes: list[PlannedWrite], max_diff_lines: int = 60) -> str:
    out = []
    for w in writes:
        if w.unchanged:
            out.append(f"= {w.path}  (zaten güncel, atlanır)")
            continue
        action = "DEĞİŞTİR" if w.existed else "OLUŞTUR"
        out.append(f"* {action}: {w.path}" + (f"  [{w.note}]" if w.note else ""))
        if w.is_text:
            old = w.path.read_text(encoding="utf-8").splitlines() if w.existed else []
            diff = list(difflib.unified_diff(old, w.data.decode("utf-8").splitlines(), lineterm="", n=1))[2:]
            shown = diff[:max_diff_lines]
            out.extend("    " + line for line in shown)
            if len(diff) > len(shown):
                out.append(f"    ... (+{len(diff) - len(shown)} satır daha)")
        else:
            out.append(f"    ikili dosya, {len(w.data)} bayt, sha256 {sha256_bytes(w.data)[:12]}")
    return "\n".join(out)


def apply_writes(env: Env, state: State, writes: list[PlannedWrite]) -> list[Path]:
    """Write all changed files, backing up what exists. All or nothing: if one write fails,
    everything written in this call is put back."""
    done: list[tuple[PlannedWrite, Path | None, bool]] = []
    backup_dir = env.cfg.backup_dir / state.slug
    try:
        for w in writes:
            if w.unchanged:
                continue
            existed = w.existed
            backup = backup_file(w.path, backup_dir, w.path.name) if existed else None
            state.record_file(w.path, None, backup, existed, w.kind)  # intent first: a crash leaves a manifest
            done.append((w, backup, existed))
            atomic_write(w.path, w.data)
            state.record_file(w.path, sha256_bytes(w.data), backup, existed, w.kind)
    except BaseException as exc:
        restore_written(done)
        for w, _b, _e in done:
            state.written[:] = [i for i in state.written if i["path"] != str(w.path)]
        state.save()
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        raise FactoryError(f"Yazma sırasında hata: {exc}. Yazılan dosyalar geri alındı.") from exc
    return [w.path for w, _b, _e in done]


def restore_written(done: list[tuple[PlannedWrite, Path | None, bool]]) -> None:
    for w, backup, existed in reversed(done):
        try:
            if existed and backup is not None:
                shutil.copy2(backup, w.path)
            elif not existed and w.path.exists():
                w.path.unlink()
        except OSError as exc:  # keep going: restore as much as possible
            log.error("geri alma başarısız: %s: %s", w.path, exc)


def restore_from_manifest(state: State) -> list[str]:
    """Undo what an interrupted/finished run wrote, using the manifest. Returns what was done."""
    actions = []
    for item in reversed(list(state.written)):
        path = Path(item["path"])
        backup = Path(item["backup"]) if item.get("backup") else None
        if item.get("existed") and backup and backup.exists():
            shutil.copy2(backup, path)
            actions.append(f"geri yüklendi: {path}")
        elif not item.get("existed"):
            if path.exists():
                path.unlink()
                actions.append(f"silindi (araç oluşturmuştu): {path}")
        else:
            actions.append(f"YEDEK YOK, elle kontrol et: {path}")
    return actions


# ----------------------------------------------------------------- web plan

def plan_web_changes(
    cfg: Config, ctx: WebContext, character: dict, new_tags: list[dict], new_groups: list[dict], image_ext: str, image: bytes,
    active: bool = True,
) -> list[PlannedWrite]:
    """All website files that must change for one new character."""
    writes: list[PlannedWrite] = []
    ch = dict(character)
    ch["isActive"] = active  # True for a brand-new character; mirrors the database row when one already exists
    ident = ch["id"]

    catalog = ctx.catalog_text
    type_patched = False
    if ch.get("isNew"):
        patched = wc.ensure_is_new_in_type(catalog)
        type_patched = patched != catalog
        catalog = patched
    group_tags: dict[str, list[str]] = {}
    for t in new_tags:
        group_tags.setdefault(t.get("group", ""), []).append(t["id"])
    if ctx.catalog_groups is not None:
        for g in new_groups:
            catalog = wc.add_group(catalog, g["id"], [])
        for t in new_tags:
            catalog = wc.add_tag(catalog, t["group"], t["id"])
    existing = wc.find_entry(catalog, ident)
    rendered = wc.render_entry(ch)
    if existing is None:
        catalog = wc.insert_entry(catalog, rendered)
    elif catalog[existing.start : existing.end].strip() != rendered.strip().rstrip(","):
        raise FactoryError(f"Katalogda '{ident}' zaten var ve farklı; üzerine yazılmadı.")
    note = "yeni karakter" + (", etiketler" if new_tags else "") + (", CharacterBase tipine isNew eklenir" if type_patched else "")
    writes.append(PlannedWrite(cfg.web_catalog_path, "web_catalog", catalog.encode("utf-8"), note))

    filter_tags = [t for t in new_tags if t.get("filter")]
    if filter_tags and ctx.filter_text is not None:
        filter_text = ctx.filter_text
        have = wc.parse_tag_groups(filter_text)
        for t in filter_tags:
            if t["group"] not in have:
                filter_text = wc.add_group(filter_text, t["group"], [])
                have[t["group"]] = []
            filter_text = wc.add_tag(filter_text, t["group"], t["id"])
        writes.append(PlannedWrite(cfg.web_dir / cfg.web.filter_config_file, "web_filter", filter_text.encode("utf-8"), "filtre etiketleri"))

    if new_tags or new_groups:
        for loc in ctx.enabled_locales:
            data = ctx.messages.get(loc)
            if data is None or not wc.has_character_labels(data):
                continue
            text = ctx.message_texts[loc]
            if not wc.messages_are_canonical(text):
                raise FactoryError(
                    f"{loc}.json biçimi aracın yeniden yazabileceği standartta değil (2 boşluk girinti); dosya değiştirilmedi."
                )
            labels = {t["id"]: t["labels"][loc] for t in new_tags}
            glabels = {g["id"]: g["labels"][loc] for g in new_groups}
            new = wc.add_labels(data, labels, glabels)
            writes.append(
                PlannedWrite(cfg.web_dir / cfg.web.messages_dir / f"{loc}.json", "web_messages", wc.dump_messages(text, new).encode("utf-8"), f"{loc} etiket çevirileri")
            )

    writes.append(PlannedWrite(cfg.web_images_dir / f"{ident}.{image_ext}", "web_image", image, "karakter görseli"))
    return writes


def run_typecheck(env: Env) -> tuple[str, str]:
    """('ok'|'failed'|'skipped', detail). Type check only; this never builds or deploys."""
    cfg = env.cfg
    if not cfg.web.typecheck_command:
        return "skipped", "typecheck_command ayarlı değil"
    if not (cfg.web_dir / "node_modules").is_dir():
        return "skipped", "web klasöründe node_modules yok (npm ci çalıştırılmamış)"
    res = env.runner.run(cfg.web.typecheck_command, cwd=cfg.web_dir, timeout=cfg.web.typecheck_timeout_seconds)
    if res.returncode in (124, 127):
        return "skipped", res.stderr.strip()[:200]
    if res.ok:
        return "ok", ""
    return "failed", (res.stdout + res.stderr).strip()[-1500:]
