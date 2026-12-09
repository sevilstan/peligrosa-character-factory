"""Everything after creation: status, activate/deactivate, safe delete, rollback, doctor."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from . import web_catalog as wc
from .core import Env, PlannedWrite, apply_writes, restore_from_manifest
from .errors import Declined, FactoryError
from .fsutil import atomic_write, atomic_write_text, timestamp
from .ui import read_dotenv
from .validate import SLUG_PATTERN, load_web_context

IMAGE_EXTS = ("jpg", "jpeg", "png", "webp")


def _check_slug(slug: str) -> None:
    if not SLUG_PATTERN.fullmatch(slug or ""):
        raise FactoryError(f"Geçersiz slug: {slug!r}")


def _web_images(env: Env, slug: str) -> list[Path]:
    return [p for ext in IMAGE_EXTS if (p := env.cfg.web_images_dir / f"{slug}.{ext}").exists()]


# --------------------------------------------------------------------- status

def status(env: Env, slug: str) -> dict:
    _check_slug(slug)
    cfg, say = env.cfg, env.say
    state = env.store.load(slug)
    report: dict = {"slug": slug}
    say(f"=== {slug} ===")
    if state is None:
        say("Araç durumu: bu karakter için kayıt yok (araçla oluşturulmamış).")
    else:
        from .state import STEPS
        for step in STEPS:
            say(f"  [{'x' if state.done(step) else ' '}] {step}")
        x = state.xavira
        if x.get("character_id"):
            say(f"  Xavira: {x['character_id']}  durum={x.get('status')}  maliyet={x.get('cost_credits')}")
        if x.get("failed"):
            say("  ! Avatar üretimi başarısız (iade edilir). Yeniden: resume --retry " + slug)
        for item in state.written:
            p = Path(item["path"])
            if not p.exists():
                say(f"  ! yazılan dosya yok: {p}")
            elif item.get("sha256") and p.is_file() and _sha(p) != item["sha256"]:
                say(f"  ~ dosya sonradan değişmiş: {p}")
    yaml_path = cfg.bot_characters_dir / f"{slug}.yaml"
    say(f"Telegram YAML: {'var' if yaml_path.exists() else 'YOK'}   avatar: {[p.name for p in env.telegram.avatar_files(slug)] or 'YOK'}")
    try:
        text = cfg.web_catalog_path.read_text(encoding="utf-8")
        entry = wc.find_entry(text, slug)
        web_active = wc.entry_flag(text, slug, "isActive") if entry else None
        say(f"Web katalog: {'var' if entry else 'YOK'}" + (f", isActive={web_active}" if entry else "") + f"   görsel: {[p.name for p in _web_images(env, slug)] or 'YOK'}")
    except OSError as exc:
        web_active = None
        say(f"Web katalog okunamadı: {exc}")
    tg_active = None
    if env.telegram.has_db:
        row = env.telegram.get_row(slug)
        tg_active = row.is_active if row else None
        say(f"Telegram veritabanı: {'satır yok' if row is None else f'aktif={row.is_active}, sıra={row.sort_order}'}")
    else:
        say("Telegram veritabanı: kontrol edilmedi ([telegram] psql_command ayarlı değil)")
    if tg_active is not None and web_active is not None and tg_active != web_active:
        say(f"  ! TUTARSIZ: Telegram aktif={tg_active}, web aktif={web_active}. 'set-active' ile eşitle.")
    report.update(telegram_active=tg_active, web_active=web_active)
    return report


def _sha(path: Path) -> str:
    from .fsutil import sha256_file
    return sha256_file(path)


# ----------------------------------------------------------------- set-active

def set_active(env: Env, slug: str, active: bool, only: str | None = None) -> None:
    _check_slug(slug)
    cfg, say, side = env.cfg, env.say, env.telegram
    verb = "AKTİF" if active else "PASİF"
    do_web, do_tg = only in (None, "web"), only in (None, "telegram")
    say(f"'{slug}' {verb} yapılacak ({'Telegram + web' if only is None else only}).")
    if not active:
        say("Pasife alınca: Telegram galerisinde ve /start bağlantısında görünmez, mevcut sohbetler listeden düşer; web'de liste, detay sayfası ve sitemap'ten çıkar. Hiçbir veri silinmez.")

    web_write = None
    if do_web:
        text = cfg.web_catalog_path.read_text(encoding="utf-8")
        current = wc.entry_flag(text, slug, "isActive")
        if wc.find_entry(text, slug) is None:
            raise FactoryError(f"'{slug}' web katalogunda yok.")
        if current == active:
            say(f"Web zaten {verb.lower()}.")
        else:
            new = wc.set_bool_field(text, slug, "isActive", active)
            web_write = PlannedWrite(cfg.web_catalog_path, "web_catalog", new.encode("utf-8"), f"isActive={str(active).lower()}")
    tg_change = False
    if do_tg:
        row = side.get_row(slug)
        if row is None:
            raise FactoryError(f"'{slug}' Telegram veritabanında yok (senkron yapılmamış).")
        if row.is_active == active:
            say(f"Telegram zaten {verb.lower()}.")
        else:
            tg_change = True

    if web_write is not None:
        from .core import render_plan
        say(render_plan([web_write]))
        env.require(f"Web katalogunda '{slug}' için isActive={str(active).lower()} yazayım mı?", "Web değişikliği")
        state = env.store.load(slug) or env.store.create(slug)
        apply_writes(env, state, [web_write])
        say("Web güncellendi (build/deploy sende).")
    if tg_change:
        env.require(f"Telegram veritabanında '{slug}' is_active={'true' if active else 'false'} yapayım mı?", "Telegram DB değişikliği")
        if not side.set_active(slug, active):
            raise FactoryError("Veritabanı güncellemesi doğrulanamadı.")
        say("Telegram güncellendi (bot yeniden başlatmaya gerek yok; her istekte veritabanından okur).")


# --------------------------------------------------------------------- delete

def delete(env: Env, slug: str) -> None:
    """Delete only when nothing references the character; otherwise offer to deactivate."""
    _check_slug(slug)
    cfg, say, side = env.cfg, env.say, env.telegram
    if not side.has_db:
        raise FactoryError(
            "Silmeden önce veritabanı ilişkileri doğrulanmalı ama [telegram] psql_command ayarlı değil. "
            "Güvenli silme yapılamaz; pasife alabilirsin: set-active --off " + slug
        )
    row = side.get_row(slug)
    if row is not None:
        usage = side.usage(slug)
        if usage.total:
            say("SİLİNEMEZ: karakter şu kayıtlarla ilişkili:")
            for key, n in usage.blocking.items():
                say(f"  - {key}: {n} kayıt")
            say("Silmek sohbet geçmişi/hafıza kaybettirir ya da veritabanı tarafından engellenir.")
            if env.prompter.confirm("Bunun yerine pasife alayım mı? (Telegram + web)"):
                set_active(env, slug, False)
            else:
                say("Hiçbir şey değiştirilmedi.")
            return
        say("Veritabanında bu karaktere bağlı hiçbir kayıt yok (sohbet, mesaj, hafıza, ilişki, görsel...).")
    else:
        say("Veritabanında satır yok; yalnızca dosyalar/katalog temizlenecek.")

    text = cfg.web_catalog_path.read_text(encoding="utf-8")
    entry = wc.find_entry(text, slug)
    targets = [p for p in [cfg.bot_characters_dir / f"{slug}.yaml", *side.avatar_files(slug), *_web_images(env, slug)] if p.exists()]
    say("Silinecekler:")
    for p in targets:
        say(f"  - {p}")
    say(f"  - web katalog kaydı: {'var' if entry else 'yok'}")
    say(f"  - veritabanı satırı: {'var' if row else 'yok'}")
    say("Xavira tarafındaki karakter silinmez (API'de silme yok); etiketler de kalır.")
    if not env.prompter.confirm_typed(f"'{slug}' KALICI olarak silinecek (yedeği alınır).", slug):
        raise Declined("Silme onaylanmadı; hiçbir şey değiştirilmedi.")

    vault = cfg.work_dir / "deleted" / f"{slug}-{timestamp()}"
    vault.mkdir(parents=True, exist_ok=True)
    for p in targets:
        shutil.copy2(p, vault / p.name)
    if entry:
        atomic_write_text(vault / "web_entry.ts", text[entry.start : entry.end] + "\n")
    if row:
        raw = side.row_json(slug)
        if raw:
            atomic_write_text(vault / "db_row.json", side.pretty_row(raw) + "\n")
    say(f"Yedek: {vault}")

    if row and not side.delete_row(slug):  # database first: if it refuses, nothing else changed
        raise FactoryError("Veritabanı satırı silinemedi; hiçbir dosya silinmedi.")
    for p in targets:
        p.unlink()
    if entry:
        atomic_write_text(cfg.web_catalog_path, wc.remove_entry(text, slug))
    state = env.store.load(slug)
    if state is not None:
        shutil.copy2(state.path, vault / "state.json")
        state.path.unlink()
    say("Silindi. Git ve web build/deploy işlemleri sende.")


# ------------------------------------------------------------------- rollback

def rollback(env: Env, slug: str) -> None:
    _check_slug(slug)
    state = env.store.load(slug)
    if state is None or not state.written:
        raise FactoryError(f"'{slug}' için geri alınacak yazma kaydı yok.")
    if state.done("db_synced") and env.telegram.has_db:
        say = env.say
        say("UYARI: veritabanı senkronu yapılmış; rollback veritabanı satırına dokunmaz. Sonrasında: delete " + slug)
    env.say("Geri alınacak:")
    for item in state.written:
        env.say(f"  - {item['path']} ({'yedekten geri yüklenir' if item.get('existed') else 'araç oluşturmuştu, silinir'})")
    env.require("Geri alayım mı?", "Rollback")
    for line in restore_from_manifest(state):
        env.say("  " + line)
    state.written.clear()
    state.unmark("files_written", "db_synced", "completed")
    env.say("Geri alındı. Xavira karakteri ve arşiv duruyor; 'resume' ile tekrar yazılabilir (yeni kredi harcanmaz).")


# --------------------------------------------------------------------- doctor

def doctor(env: Env) -> int:
    """Checks the setup and says what is missing. Exit code 1 if something blocks the tool."""
    cfg = env.cfg
    fails = 0

    def ok(msg): env.say(f"  [OK]   {msg}")
    def warn(msg): env.say(f"  [UYARI] {msg}")
    def fail(msg):
        nonlocal fails
        fails += 1
        env.say(f"  [HATA] {msg}")

    env.say("Yollar:")
    for label, path in (("bot_dir", cfg.bot_dir), ("bot characters/", cfg.bot_characters_dir), ("bot avatars/", cfg.bot_avatars_dir),
                        ("web_dir", cfg.web_dir), ("web görsel klasörü", cfg.web_images_dir)):
        if not path.is_dir():
            fail(f"{label} yok: {path}")
        elif not _writable(path):
            fail(f"{label} yazılabilir değil: {path}")
        else:
            ok(f"{label}: {path}")
    try:
        cfg.work_dir.mkdir(parents=True, exist_ok=True)
        ok(f"çalışma klasörü: {cfg.work_dir}") if _writable(cfg.work_dir) else fail(f"çalışma klasörü yazılabilir değil: {cfg.work_dir}")
    except OSError as exc:
        fail(f"çalışma klasörü oluşturulamadı: {exc}")

    env.say("Web:")
    try:
        ctx = load_web_context(cfg)
        ok(f"katalog okundu: {len(ctx.existing_ids)} karakter; tip alanları: {sorted(ctx.type_fields) if ctx.type_fields else 'tanımsız'}")
        ok(f"aktif diller: {', '.join(ctx.enabled_locales)}")
        if ctx.catalog_groups is None:
            warn("katalogda TAG_GROUPS yok; etiketler serbest metin sayılır.")
        for loc in ctx.enabled_locales:
            data = ctx.messages.get(loc)
            if data is None:
                fail(f"{loc}.json bulunamadı")
            elif not wc.has_character_labels(data):
                warn(f"{loc}.json içinde characters.list.tags yok; etiket çevirisi eklenmez")
            elif not wc.messages_are_canonical(ctx.message_texts[loc]):
                fail(f"{loc}.json biçimi aracın yeniden yazabileceği standartta değil")
            else:
                ok(f"{loc}.json yazılabilir biçimde")
    except FactoryError as exc:
        fail(f"web: {exc}")
    if (cfg.web_dir / "node_modules").is_dir():
        ok("node_modules var (tip kontrolü çalışır)")
    else:
        warn("web klasöründe node_modules yok; tip kontrolü atlanır (npm ci çalıştırılabilir).")

    env.say("Telegram:")
    side = env.telegram
    if side.in_container:
        res = env.runner.run([*cfg.telegram.container_exec, "true"], timeout=30)
        ok("bot container'ına erişildi") if res.ok else fail(f"bot container'ına erişilemedi: {res.stderr.strip()[:150]}")
        try:
            mount = side.mount_status()
            missing = side.container_listing_differs()
            if mount is None and missing is None:
                warn("container_characters_dir ayarlı değil; mount durumu bilinmiyor. Image'a COPY ediliyorsa yeni karakter için rebuild + restart gerekir.")
            elif mount == "baked":
                warn("characters/ klasörü bot image'ına COPY edilmiş (volume mount YOK). Yeni karakter için: araç dosyaları yazar, "
                     "sen bot image'ını REBUILD + RESTART edersin, sonra 'resume <slug>' DB senkronunu tamamlar. Araç rebuild/restart yapmaz.")
                if missing:
                    warn(f"Şu an container'daki image bu YAML'ları içermiyor: {', '.join(missing)}")
            elif mount == "mounted":
                ok("characters/ klasörü container'a volume olarak bağlı (rebuild gerekmez, dosyalar anında görünür)")
            elif missing:
                warn(f"Container şu YAML'ları görmüyor: {', '.join(missing)}. Klasör image'a gömülü olabilir; yeni karakter için rebuild + restart gerekir.")
            else:
                ok("characters/ içeriği container'da görünüyor (mount tipi belirlenemedi)")
        except FactoryError as exc:
            fail(str(exc))
    else:
        warn("container_exec boş: senkron doğrudan bu makinede, bot klasöründe çalışır.")
    if side.has_db:
        try:
            side.ping_db()
            ok("veritabanına psql ile bağlanıldı")
        except FactoryError as exc:
            fail(str(exc))
    else:
        warn("psql_command yok: aktif/pasif ve güvenli silme çalışmaz.")

    env.say("Xavira:")
    key = (env.environ if env.environ is not None else os.environ).get(cfg.xavira.api_key_env)
    if not key and env.dotenv:
        key = read_dotenv(env.dotenv).get(cfg.xavira.api_key_env)
    ok("API anahtarı bulundu (değeri gösterilmez)") if key else warn(f"{cfg.xavira.api_key_env} ayarlı değil; çalışırken gizli olarak sorulur.")
    if not cfg.xavira.estimated_cost_credits:
        warn("[xavira.estimated_cost_credits] boş; kredi onayında tahmini maliyet 'bilinmiyor' görünür.")
    env.say(f"\nSonuç: {'SORUN VAR' if fails else 'kullanıma hazır'}")
    return 1 if fails else 0


def _writable(path: Path) -> bool:
    return os.access(path, os.W_OK)
