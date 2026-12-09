"""The create / resume flow. Every step that costs money or touches production is
preceded by a plan and an explicit yes."""

from __future__ import annotations

import json
import logging
from pathlib import Path

from . import web_catalog as wc
from .core import Env, PlannedWrite, apply_writes, canonical_hash, plan_web_changes, render_plan, restore_written, run_typecheck
from .errors import FactoryError, ValidationError
from .fsutil import atomic_write, atomic_write_text, sha256_bytes
from .image import MAX_BYTES, inspect_image
from .inputs import RawInputs, parse_inputs
from .state import State
from .telegram_side import insert_image_character_id
from .validate import Validated, check_with_bot_loader, load_web_context, validate_all
from .xavira import GenerationFailed, XaviraError, build_request, idempotency_key

log = logging.getLogger("character_factory")


def create_character(env: Env, raw: RawInputs, retry_failed: bool = False) -> State:
    cfg = env.cfg
    parsed = parse_inputs(raw)
    slug = str(parsed.telegram.get("slug") or "").strip()
    if not slug:
        raise ValidationError(["telegram.yaml: slug zorunlu."])
    xhash = canonical_hash(parsed.xavira)

    state = env.store.load(slug)
    if state is not None:
        if state.done("completed"):
            raise FactoryError(f"'{slug}' zaten tamamlanmış. Durumu görmek için: status {slug}")
        if state.xavira.get("character_id") and state.data.get("xavira_hash") != xhash:
            raise FactoryError(
                f"'{slug}' için Xavira karakteri zaten oluşturulmuş; xavira.json bundan sonra değiştirilemez "
                "(ikinci kredi harcanır). Aynı xavira.json ile devam et."
            )
    ctx = load_web_context(cfg)
    owned = state.owned_paths() if state else frozenset()
    validated = validate_all(parsed, cfg, ctx, owned)
    _show_validation(env, validated)

    if state is None:
        state = env.store.create(slug, xavira_hash=xhash)
    state.data["xavira_hash"] = xhash
    _archive_inputs(env, state, raw)
    state.mark("validated")

    _xavira_step(env, state, validated, retry_failed)
    info = _image_step(env, state)
    _write_step(env, state, validated, ctx, info)
    _sync_step(env, state, validated, info)
    state.mark("completed")
    _final_report(env, state, validated, info)
    return state


def resume_character(env: Env, slug: str, retry_failed: bool = False) -> State:
    state = env.store.load(slug)
    if state is None:
        raise FactoryError(f"'{slug}' için kayıtlı durum yok.")
    folder = env.cfg.archive_dir / slug
    try:
        raw = RawInputs(
            (folder / "telegram.yaml").read_text(encoding="utf-8"),
            (folder / "xavira.json").read_text(encoding="utf-8"),
            (folder / "website.json").read_text(encoding="utf-8"),
        )
    except OSError as exc:
        raise FactoryError(f"Arşivdeki girdiler okunamadı ({folder}): {exc}") from exc
    return create_character(env, raw, retry_failed)


# ---------------------------------------------------------------- steps

def _show_validation(env: Env, v: Validated) -> None:
    env.say(f"Girdiler geçerli: '{v.slug}' ({v.parsed.telegram.get('name')}).")
    for w in v.warnings:
        env.say(f"  UYARI: {w}")


def _archive_inputs(env: Env, state: State, raw: RawInputs) -> None:
    folder = env.cfg.archive_dir / state.slug
    for name, text in (("telegram.yaml", raw.telegram_text), ("xavira.json", raw.xavira_text), ("website.json", raw.website_text)):
        target = folder / name
        if target.exists() and target.read_text(encoding="utf-8") != text:
            if name == "xavira.json" and state.xavira.get("character_id"):
                raise FactoryError("Arşivdeki xavira.json farklı; Xavira karakteri oluşturulduktan sonra değiştirilemez.")
        atomic_write_text(target, text)


def _xavira_step(env: Env, state: State, v: Validated, retry_failed: bool) -> None:
    cfg = env.cfg
    x = state.xavira
    if retry_failed and x.get("failed"):
        for key in ("character_id", "generation_id", "failed", "avatar_url"):
            x.pop(key, None)
        x["attempt"] = int(x.get("attempt", 1)) + 1
        state.unmark("xavira_requested", "xavira_completed", "image_saved")
    elif x.get("failed") and not retry_failed:
        raise FactoryError(
            "Önceki avatar üretimi başarısız oldu (Xavira krediyi iade eder). Yeniden denemek için: resume --retry "
            f"{state.slug}"
        )
    x.setdefault("attempt", 1)

    if not x.get("character_id"):
        body = v.parsed.xavira
        key = idempotency_key(state.slug, int(x["attempt"]))
        client = env.client()
        balance = client.credits_remaining()
        estimate = cfg.xavira.estimated_cost_credits.get(str(body.get("model_id")))
        env.say("\n=== XAVIRA KARAKTER OLUŞTURMA (KREDİ HARCAR) ===")
        env.say(f"Adres   : POST {cfg.xavira.base_url}/v1/characters")
        env.say(f"Model   : {body.get('model_id')}")
        env.say(f"Tahmini maliyet: {estimate if estimate is not None else 'bilinmiyor (config [xavira.estimated_cost_credits] ile ekleyebilirsin)'} kredi; gerçek maliyet cevaptan okunur")
        env.say(f"Mevcut bakiye   : {balance if balance is not None else 'okunamadı'} kredi")
        env.say(f"Idempotency-Key : {key}")
        env.say("Not: aynı anahtarla tekrar çağrının ikinci kredi harcamadığı gerçek API'de henüz DOĞRULANMADI.")
        if state.done("xavira_requested"):
            before = x.get("credits_before")
            env.say("UYARI: bu karakter için daha önce istek gönderilmiş ama cevap kaydedilemedi; aynı anahtarla tekrar soruluyor.")
            if balance is not None and before is not None and balance < before:
                env.say(f"  Bakiye {before} → {balance}: önceki istek için ücret ALINMIŞ görünüyor. Aynı anahtar işe yaramazsa ikinci ücret çıkabilir; "
                        "emin değilsen önce Xavira panelinden son üretimlere bak.")
            else:
                env.say(f"  Bakiye değişmemiş ({balance}); önceki istek muhtemelen işlenmedi.")
        env.say("Gönderilecek JSON:")
        env.say(json.dumps(build_request(body), indent=2, ensure_ascii=False))
        if balance is not None and estimate is not None and balance < estimate:
            raise FactoryError(f"Bakiye ({balance}) tahmini maliyetten ({estimate}) az; istek gönderilmedi.")
        env.require("Bu isteği göndereyim mi? (kredi harcanır)", "Xavira isteği")
        x["credits_before"] = balance  # set first: mark() saves the file, and a crash must not lose it
        state.mark("xavira_requested", key=key, attempt=x["attempt"], credits_before=balance)
        try:
            result = client.create_character(body, key)
        except XaviraError as exc:
            if exc.code == "moderation_blocked" or exc.status in (400, 402, 422):
                state.unmark("xavira_requested")  # nothing was charged or created
            raise
        x.update(character_id=result.character_id, generation_id=result.generation_id, cost_credits=result.cost_credits,
                 credits_after=result.credits_remaining, avatar_url=result.avatar_url, status=result.status)
        state.save()  # the id is safe on disk from this moment
        env.say(f"Xavira karakteri oluşturuldu: {result.character_id} (maliyet: {result.cost_credits} kredi, kalan: {result.credits_remaining}).")

    if not state.done("xavira_completed"):
        client = env.client()
        if not x.get("avatar_url") or x.get("status") != "completed":
            env.say("Avatar bekleniyor...")
            try:
                url, data = client.wait_for_avatar(x["generation_id"], cfg.xavira.poll_interval_seconds, cfg.xavira.timeout_seconds)
            except GenerationFailed:
                x["failed"] = True
                state.save()
                raise
            x.update(avatar_url=url, status="completed")
            if isinstance(data.get("credits_remaining"), (int, float)):
                x["credits_after"] = data["credits_remaining"]
        state.mark("xavira_completed", character_id=x["character_id"])


def _image_step(env: Env, state: State):
    folder = env.cfg.archive_dir / state.slug
    img = state.image
    if state.done("image_saved"):
        path = folder / f"avatar.{img['ext']}"
        data = path.read_bytes()
        if sha256_bytes(data) != img["sha256"]:
            raise FactoryError(f"Arşivdeki avatar değişmiş: {path}")
        return inspect_image(data), data
    data = env.client().download(state.xavira["avatar_url"], MAX_BYTES)
    info = inspect_image(data)
    atomic_write(folder / f"avatar.{info.ext}", data)
    img.update(ext=info.ext, sha256=sha256_bytes(data), width=info.width, height=info.height, size=info.size)
    state.mark("image_saved", ext=info.ext)
    env.say(f"Avatar indirildi: {info.format} {info.width}x{info.height} → .{info.ext}")
    for w in info.warnings:
        env.say(f"  UYARI: {w}")
    return info, data


def _write_step(env: Env, state: State, v: Validated, ctx, image) -> None:
    if state.done("files_written"):
        return
    cfg = env.cfg
    info, data = image
    cid = state.xavira["character_id"]
    yaml_text = insert_image_character_id(v.parsed.telegram_text, cid)
    problem = check_with_bot_loader(cfg.bot_dir, yaml_text, state.slug)
    if problem:
        raise FactoryError(f"Son YAML geçersiz: {problem}")

    side = env.telegram
    existing = side.get_row(state.slug) if side.has_db else None
    active = existing.is_active if existing is not None else True
    if existing is not None and not existing.is_active:
        env.say(f"NOT: '{state.slug}' Telegram veritabanında zaten var ve PASİF. Web kaydı da pasif yazılacak (tutarlılık); "
                f"aktifleştirmek için sonra: set-active {state.slug} --on")
    elif existing is not None:
        env.say(f"NOT: '{state.slug}' Telegram veritabanında zaten var (aktif); metin alanları YAML'dan yenilenecek.")
    state.data["db_row_existed"] = existing is not None

    writes: list[PlannedWrite] = [
        PlannedWrite(cfg.bot_characters_dir / f"{state.slug}.yaml", "telegram_yaml", yaml_text.encode("utf-8"), "image_character_id eklendi"),
        PlannedWrite(cfg.bot_avatars_dir / f"{state.slug}.{info.ext}", "telegram_avatar", data, "Telegram avatarı"),
    ]
    writes += plan_web_changes(cfg, ctx, v.parsed.website_character, v.parsed.new_tags, v.parsed.new_groups, info.ext, data, active)

    env.say("\n=== ÜRETİM DOSYALARINA YAZMA PLANI ===")
    env.say(render_plan(writes))
    tc = cfg.web.typecheck_command
    env.say(f"\nYazdıktan sonra tip kontrolü: {' '.join(tc) if tc else '(yok)'}  (build/deploy değildir; hata olursa her şey geri alınır)")
    env.say("Mevcut dosyaların yedeği: " + str(cfg.backup_dir / state.slug))
    env.require("Bu dosyaları yazayım mı?", "Dosya yazma planı")

    written = apply_writes(env, state, writes)
    status, detail = run_typecheck(env)
    if status == "failed":
        env.say("Tip kontrolü BAŞARISIZ:\n" + detail)
        restore_manifest_after_failure(env, state, writes)
        raise FactoryError("TypeScript tip kontrolü başarısız; yazılan tüm dosyalar geri alındı.")
    if status == "skipped":
        env.say(f"UYARI: tip kontrolü atlandı: {detail}")
    else:
        env.say("Tip kontrolü başarılı.")
    state.mark("files_written", files=[str(p) for p in written], typecheck=status)


def restore_manifest_after_failure(env: Env, state: State, writes: list[PlannedWrite]) -> None:
    from .core import restore_from_manifest
    for line in restore_from_manifest(state):
        env.say("  " + line)
    paths = {str(w.path) for w in writes}
    state.written[:] = [i for i in state.written if i["path"] not in paths]
    state.save()


def _sync_step(env: Env, state: State, v: Validated, image) -> None:
    if state.done("db_synced"):
        return
    info, _ = image
    side = env.telegram
    side.require_container_files(state.slug, f"{state.slug}.{info.ext}")
    before = side.get_row(state.slug) if side.has_db else None
    t = env.cfg.telegram
    cmd = [*t.container_exec, t.python, "-m", "scripts.sync_characters"]
    env.say("\n=== TELEGRAM VERİTABANI SENKRONU ===")
    env.say("Komut: " + " ".join(cmd))
    if before is None:
        env.say("Eksik karakter için aktif satır oluşturur; mevcut karakterlere dokunmaz, hiçbir şey silmez.")
    else:
        env.say(f"Veritabanında '{state.slug}' zaten var (aktif={before.is_active}, sıra={before.sort_order}). Senkron yalnızca metin alanlarını "
                "YAML'dan yeniler; is_active, sort_order ve avatar_url değerlerine dokunmaz.")
        if not before.is_active:
            env.say("  Karakter PASİF kalacak. Senkron onu aktifleştirmez; aktifleştirmek için: set-active " + state.slug + " --on")
    env.require("Senkronu çalıştırayım mı?", "Telegram DB senkronu")
    out = side.sync()
    env.say(out.raw.strip())
    if state.slug in out.failed:
        raise FactoryError(f"Senkron '{state.slug}' için hata verdi: {out.failed[state.slug]}")
    if state.slug not in out.created and state.slug not in out.unchanged and state.slug not in out.updated:
        raise FactoryError(f"Senkron çıktısında '{state.slug}' görünmüyor; botun characters klasörünü kontrol et.")
    after = side.get_row(state.slug) if side.has_db else None
    if side.has_db:
        if after is None:
            raise FactoryError("Senkron sonrası veritabanında satır doğrulanamadı.")
        if before is None and not after.is_active:
            raise FactoryError("Yeni karakter senkron sonrası aktif değil; veritabanını kontrol et.")
        if before is not None and after.is_active != before.is_active:
            raise FactoryError(
                f"Senkron beklenmedik şekilde is_active değerini değiştirdi ({before.is_active} → {after.is_active}); "
                f"durumu kontrol et: status {state.slug}"
            )
        web_flag = _web_flag(env, state.slug)
        if web_flag is not None and web_flag != after.is_active:
            env.say(f"UYARI: Telegram aktif={after.is_active}, web aktif={web_flag}. Eşitlemek için: set-active {state.slug} --on/--off")
    state.mark("db_synced", existing=before is not None, active=after.is_active if after else None)


def _web_flag(env: Env, slug: str):
    try:
        return wc.entry_flag(env.cfg.web_catalog_path.read_text(encoding="utf-8"), slug, "isActive")
    except OSError:
        return None


def _final_report(env: Env, state: State, v: Validated, image) -> None:
    cfg = env.cfg
    info, _ = image
    slug = state.slug
    env.say("\n=== TAMAMLANDI ===")
    env.say(f"Karakter: {v.parsed.telegram.get('name')} ({slug}), Xavira id: {state.xavira['character_id']}")
    env.say(f"Xavira maliyeti: {state.xavira.get('cost_credits')} kredi (öncesi {state.xavira.get('credits_before')}, sonrası {state.xavira.get('credits_after')})")
    env.say("\nAraç commit, push, build, deploy veya bot yeniden başlatma YAPMADI. Senin yapacakların:")
    env.say(f"  1) Bot: cd {cfg.bot_dir} && git status && git add characters/{slug}.yaml characters/avatars/{slug}.{info.ext} && git commit")
    web_root = str(cfg.web_dir)
    web_files = sorted(
        str(Path(i["path"]).relative_to(cfg.web_dir)) for i in state.written if i["path"].startswith(web_root)
    )
    env.say(f"  2) Web: cd {cfg.web_dir} && git status && git add {' '.join(web_files)} && git commit")
    env.say("  3) Web'i build edip yayınla.")
    mount = env.telegram.mount_status()
    if mount == "baked":
        env.say("  4) Bot'un characters/ klasörü image'a COPY edilmiş: yeni YAML/avatar için bot image rebuild + restart gerekir.")
    elif mount is None:
        env.say("  4) Bot'un characters/ klasörü container'a mount değilse (image'a COPY) bot image rebuild + restart gerekir.")
    env.say(f"  Telegram'da avatar, galeri kartında ve sohbet açılışında characters/avatars/{slug}.{info.ext} dosyasından gösterilir.")
    env.say(f"  Telegram: /start char_{slug}   Web: /characters/{slug}")
