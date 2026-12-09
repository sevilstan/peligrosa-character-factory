"""Validation: everything is checked BEFORE any credit is spent or file written."""

from __future__ import annotations

import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import web_catalog as wc
from .config import Config
from .errors import ValidationError
from .inputs import ParsedInputs
from .xavira import validate_request

SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
TAG_PATTERN = SLUG_PATTERN
IMAGE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
LANG_PATTERN = re.compile(r"^[a-z]{2}$")
SLUG_MAX = 40

# These mirror app/services/character_definition_loader.py of the bot.
MIN_AGE, MAX_AGE = 18, 120
SHORT_LIMIT, BIO_LIMIT, HIGHLIGHT_LIMIT, APPEARANCE_LIMIT, OPENING_LIMIT, MAX_HIGHLIGHTS = 60, 600, 40, 500, 500, 5
KNOWN_TELEGRAM_KEYS = {
    "name", "slug", "description", "profile", "personality", "system_prompt",
    "appearance", "image_character_id", "opening_messages", "example_replies",
}


# ---------------------------------------------------------------- web context

@dataclass
class WebContext:
    """What the website currently has: catalog, tag lists, labels, locales."""

    catalog_text: str
    catalog_groups: dict[str, list[str]] | None  # TAG_GROUPS inside the catalog file (typed tags)
    filter_text: str | None  # filter config file (UI filters), if present
    filter_groups: dict[str, list[str]] | None
    type_fields: dict[str, wc.TypeField] | None
    messages: dict[str, dict]  # locale -> parsed json (only files that exist)
    message_texts: dict[str, str]
    enabled_locales: list[str]
    existing_ids: set[str]
    existing_slugs: set[str]

    def all_known_tags(self) -> set[str]:
        tags: set[str] = set()
        for groups in (self.catalog_groups, self.filter_groups):
            for items in (groups or {}).values():
                tags.update(items)
        return tags


_LOCALE_RE = re.compile(r"\b([a-z]{2})\s*:\s*\{[^{}]*?enabled\s*:\s*(true|false)", re.S)


def parse_enabled_locales(text: str) -> list[str]:
    return [m.group(1) for m in _LOCALE_RE.finditer(text) if m.group(2) == "true"]


def load_web_context(cfg: Config) -> WebContext:
    catalog_path = cfg.web_catalog_path
    if not catalog_path.is_file():
        raise ValidationError([f"Web kataloğu bulunamadı: {catalog_path}"])
    catalog_text = catalog_path.read_text(encoding="utf-8")
    entries = wc.list_entries(catalog_text)
    catalog_groups = wc.parse_tag_groups(catalog_text) if wc.has_tag_groups(catalog_text) else None

    filter_path = cfg.web_dir / cfg.web.filter_config_file
    filter_text = filter_path.read_text(encoding="utf-8") if filter_path.is_file() else None
    filter_groups = wc.parse_tag_groups(filter_text) if filter_text and wc.has_tag_groups(filter_text) else None

    locales_path = cfg.web_dir / cfg.web.locales_file
    enabled = parse_enabled_locales(locales_path.read_text(encoding="utf-8")) if locales_path.is_file() else []
    for loc in cfg.web.required_locales:
        if loc not in enabled:
            enabled.append(loc)

    messages: dict[str, dict] = {}
    texts: dict[str, str] = {}
    messages_dir = cfg.web_dir / cfg.web.messages_dir
    if messages_dir.is_dir():
        for path in sorted(messages_dir.glob("*.json")):
            text = path.read_text(encoding="utf-8")
            try:
                data = wc.load_messages(text)
            except ValueError as exc:
                raise ValidationError([f"{path}: geçersiz JSON: {exc}"]) from exc
            messages[path.stem] = data
            texts[path.stem] = text

    return WebContext(
        catalog_text=catalog_text,
        catalog_groups=catalog_groups,
        filter_text=filter_text,
        filter_groups=filter_groups,
        type_fields=wc.parse_type_fields(catalog_text),
        messages=messages,
        message_texts=texts,
        enabled_locales=enabled,
        existing_ids={e.id for e in entries},
        existing_slugs={e.slug for e in entries},
    )


# ------------------------------------------------------------ telegram checks

def _text_limit(value, key: str, limit: int, problems: list[str], where: str = "profile") -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        problems.append(f"telegram.yaml: {where}.{key} metin olmalı.")
        return ""
    value = " ".join(value.split())
    if len(value) > limit:
        problems.append(f"telegram.yaml: {where}.{key} {limit} karakterden uzun ({len(value)}).")
    return value


def validate_telegram(data: dict, warnings: list[str]) -> list[str]:
    problems: list[str] = []
    for key in ("name", "slug"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            problems.append(f"telegram.yaml: '{key}' zorunlu ve boş olmamalı.")
    slug = data.get("slug")
    if isinstance(slug, str):
        if not SLUG_PATTERN.fullmatch(slug.strip()):
            problems.append("telegram.yaml: slug yalnızca küçük harf, rakam ve tire içermeli (ör. 'ayse-nur').")
        if len(slug.strip()) > SLUG_MAX:
            problems.append(f"telegram.yaml: slug {SLUG_MAX} karakterden uzun olmamalı.")
    for key in ("description", "system_prompt"):
        if data.get(key) is not None and not isinstance(data[key], str):
            problems.append(f"telegram.yaml: '{key}' metin olmalı.")
    if not str(data.get("system_prompt") or "").strip():
        warnings.append("telegram.yaml: system_prompt boş; karakter genel davranışla konuşur.")

    personality = data.get("personality", {})
    if not isinstance(personality, dict):
        problems.append("telegram.yaml: 'personality' bir eşleme olmalı.")
    else:
        if not personality:
            warnings.append("telegram.yaml: personality boş.")
        for section, items in personality.items():
            if not isinstance(section, str) or not section.strip():
                problems.append("telegram.yaml: personality bölüm adı geçersiz.")
            elif not isinstance(items, list) or not all(isinstance(i, str) and i.strip() for i in items):
                problems.append(f"telegram.yaml: personality.{section} boş olmayan metinlerden oluşan liste olmalı.")

    profile = data.get("profile")
    age = None
    if profile is not None:
        if not isinstance(profile, dict):
            problems.append("telegram.yaml: 'profile' bir eşleme olmalı.")
        else:
            age = profile.get("age")
            if age is not None and (isinstance(age, bool) or not isinstance(age, int) or not MIN_AGE <= age <= MAX_AGE):
                problems.append(f"telegram.yaml: profile.age {MIN_AGE}-{MAX_AGE} arasında bir tam sayı olmalı.")
                age = None
            _text_limit(profile.get("city"), "city", SHORT_LIMIT, problems)
            _text_limit(profile.get("occupation"), "occupation", SHORT_LIMIT, problems)
            _text_limit(profile.get("bio"), "bio", BIO_LIMIT, problems)
            hl = profile.get("highlights") or []
            if not isinstance(hl, list) or len(hl) > MAX_HIGHLIGHTS or not all(isinstance(h, str) and h.strip() for h in hl):
                problems.append(f"telegram.yaml: profile.highlights en fazla {MAX_HIGHLIGHTS} boş olmayan metin olmalı.")
            else:
                for h in hl:
                    _text_limit(h, "highlights", HIGHLIGHT_LIMIT, problems)

    if age is None:
        problems.append("telegram.yaml: profile.age zorunlu (görseller yalnızca belirtilmiş yetişkin yaşı için çizilir).")

    _text_limit(data.get("appearance"), "appearance", APPEARANCE_LIMIT, problems, "")

    image_id = data.get("image_character_id")
    if image_id not in (None, ""):
        problems.append(
            "telegram.yaml: image_character_id boş bırakılmalı; Xavira karakteri oluşturulunca araç kendisi ekler."
        )

    opening = data.get("opening_messages")
    if opening is not None:
        if not isinstance(opening, dict):
            problems.append("telegram.yaml: opening_messages bir eşleme olmalı.")
        else:
            for lang, text in opening.items():
                if not isinstance(lang, str) or not LANG_PATTERN.fullmatch(lang.strip().lower()):
                    problems.append(f"telegram.yaml: opening_messages anahtarı iki harfli dil kodu olmalı: {lang!r}")
                elif not isinstance(text, str) or not text.strip():
                    problems.append(f"telegram.yaml: opening_messages.{lang} boş olmayan metin olmalı.")
                elif len(text.strip()) > OPENING_LIMIT:
                    problems.append(f"telegram.yaml: opening_messages.{lang} {OPENING_LIMIT} karakterden uzun.")
    else:
        warnings.append("telegram.yaml: opening_messages yok; karşılama mesajı gönderilmez.")

    unknown = set(data) - KNOWN_TELEGRAM_KEYS
    if unknown:
        warnings.append(f"telegram.yaml: bot tanımıyor, yok sayılır: {', '.join(sorted(map(str, unknown)))}")
    return problems


def check_with_bot_loader(bot_dir: Path, yaml_text: str, slug: str) -> str | None:
    """Run the bot's REAL loader on the text (if the bot code is present).

    Returns an error message, or None when it passes or the loader is not available.
    """
    loader_file = bot_dir / "app" / "services" / "character_definition_loader.py"
    if not loader_file.is_file():
        return None
    import sys
    import types

    module = types.ModuleType("_bot_character_loader")
    module.__file__ = str(loader_file)
    try:
        # compile + exec instead of import: importing would write a __pycache__ into the bot's folder
        code = compile(loader_file.read_text(encoding="utf-8"), str(loader_file), "exec")
        sys.modules[module.__name__] = module  # dataclasses need the module registered
        try:
            exec(code, module.__dict__)  # noqa: S102 (the operator's own bot code, read-only)
        finally:
            sys.modules.pop(module.__name__, None)
    except Exception:  # the bot's code needs something we do not have: skip, own rules still ran
        return None
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / f"{slug}.yaml").write_text(yaml_text, encoding="utf-8")
        try:
            module.CharacterDefinitionLoader(tmp).load(slug)
        except ValueError as exc:
            return f"bot yükleyicisi reddetti: {exc}"
    return None


# ------------------------------------------------------------------ web checks

def _required_fields(ctx: WebContext) -> tuple[set[str], set[str] | None]:
    """(required, allowed) field names from the catalog's CharacterBase type."""
    if ctx.type_fields:
        required = {n for n, f in ctx.type_fields.items() if not f.optional}
        return required, set(ctx.type_fields)
    return {"id", "slug", "name", "description", "personality", "tags", "isActive"}, None


def _localized(value, field_name: str, required: list[str], problems: list[str], allowed_extra: bool = True) -> None:
    if not isinstance(value, dict):
        problems.append(f"website.json: {field_name} {{{', '.join(required)}}} dillerini içeren bir nesne olmalı.")
        return
    for loc in required:
        if not isinstance(value.get(loc), str) or not value[loc].strip():
            problems.append(f"website.json: {field_name}.{loc} boş olmayan metin olmalı.")
    for loc, text in value.items():
        if loc not in required and not LANG_PATTERN.fullmatch(str(loc)):
            problems.append(f"website.json: {field_name} anahtarı dil kodu olmalı: {loc!r}")
        elif loc not in required and (not isinstance(text, str) or not text.strip()):
            problems.append(f"website.json: {field_name}.{loc} boş olmamalı.")


def validate_website(parsed: ParsedInputs, ctx: WebContext, cfg: Config, warnings: list[str], owned: frozenset[str] = frozenset()) -> list[str]:
    problems: list[str] = []
    ch = parsed.website_character
    required, allowed = _required_fields(ctx)
    wanted_is_new = ch.get("isNew")

    for name in sorted(required - set(ch) - {"isActive"}):  # isActive is set by the tool (new characters are active)
        problems.append(f"website.json: zorunlu alan eksik: {name}")
    if allowed is not None:
        for name in sorted(set(ch) - allowed - {"isNew"}):
            problems.append(f"website.json: web tipinde (CharacterBase) olmayan alan: {name}")

    for key in ("id", "slug", "name"):
        if key in ch and (not isinstance(ch[key], str) or not ch[key].strip()):
            problems.append(f"website.json: {key} boş olmayan metin olmalı.")
    if ch.get("id") != ch.get("slug"):
        problems.append("website.json: id ve slug aynı olmalı (Telegram bağlantısı 'char_<id>' kullanır, bot bunu slug olarak okur).")
    if isinstance(ch.get("id"), str) and not SLUG_PATTERN.fullmatch(ch["id"]):
        problems.append("website.json: id yalnızca küçük harf, rakam ve tire içermeli.")

    req_loc = list(cfg.web.required_locales)
    for key in ("description", "personality"):
        if key in ch:
            _localized(ch[key], key, req_loc, problems)
    for key in ("openingMessage", "role"):
        if key in ch:
            _localized(ch[key], key, req_loc, problems)

    if "age" in ch:
        age = ch["age"]
        if isinstance(age, bool) or not isinstance(age, int) or not MIN_AGE <= age <= MAX_AGE:
            problems.append(f"website.json: age {MIN_AGE}-{MAX_AGE} arasında tam sayı olmalı.")
    if "isNew" in ch and not isinstance(ch["isNew"], bool):
        problems.append("website.json: isNew true/false olmalı.")
    if ch.get("isActive") is False:
        problems.append("website.json: yeni karakter aktif oluşturulur; isActive false olamaz (sonra 'set-active' ile pasife alırsın).")

    tags = ch.get("tags")
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        problems.append("website.json: tags metin listesi olmalı.")
        tags = []
    for t in tags:
        if not TAG_PATTERN.fullmatch(t):
            problems.append(f"website.json: etiket '{t}' geçersiz (küçük harf, rakam, tire).")
    if len(set(tags)) != len(tags):
        problems.append("website.json: tekrarlanan etiket var.")

    problems += _validate_new_tags(parsed, ctx, tags, warnings, owned)
    return problems


def _validate_new_tags(parsed: ParsedInputs, ctx: WebContext, tags: list[str], warnings: list[str], owned: frozenset[str] = frozenset()) -> list[str]:
    problems: list[str] = []
    resuming = "catalog" in owned  # an earlier run of this tool already added them
    label_locales = [l for l in ctx.enabled_locales if l in ctx.messages and wc.has_character_labels(ctx.messages[l])]
    type_groups = ctx.catalog_groups
    declared_groups = {}
    for g in parsed.new_groups:
        gid = g.get("id")
        if not isinstance(gid, str) or not TAG_PATTERN.fullmatch(gid):
            problems.append(f"website.json: new_groups id geçersiz: {gid!r}")
            continue
        if not resuming and ((type_groups and gid in type_groups) or (ctx.filter_groups and gid in ctx.filter_groups)):
            problems.append(f"website.json: grup '{gid}' zaten var; new_groups içinden çıkar.")
        labels = g.get("labels")
        for loc in label_locales:
            if not isinstance(labels, dict) or not isinstance(labels.get(loc), str) or not labels[loc].strip():
                problems.append(f"website.json: new_groups '{gid}' için '{loc}' çevirisi (labels.{loc}) eksik.")
        declared_groups[gid] = labels

    declared: dict[str, dict] = {}
    for t in parsed.new_tags:
        tid = t.get("id")
        if not isinstance(tid, str) or not TAG_PATTERN.fullmatch(tid):
            problems.append(f"website.json: new_tags id geçersiz: {tid!r}")
            continue
        if tid in declared:
            problems.append(f"website.json: new_tags içinde '{tid}' iki kez var.")
        declared[tid] = t
        if tid in ctx.all_known_tags() and not resuming:
            problems.append(f"website.json: etiket '{tid}' zaten var; new_tags içinden çıkar.")
        group = t.get("group")
        if type_groups is not None and (not isinstance(group, str)):
            problems.append(f"website.json: new_tags '{tid}' için 'group' gerekli (web tipi etiketleri gruplara bağlı).")
        elif isinstance(group, str) and type_groups is not None and group not in type_groups and group not in declared_groups:
            problems.append(f"website.json: new_tags '{tid}' grubu '{group}' yok; new_groups ile tanımla ya da var olan bir grup seç.")
        flt = t.get("filter", False)
        if not isinstance(flt, bool):
            problems.append(f"website.json: new_tags '{tid}' filter true/false olmalı.")
        elif flt:
            if not isinstance(group, str):
                problems.append(f"website.json: '{tid}' filter:true için 'group' gerekli.")
            elif ctx.filter_groups is None:
                problems.append(f"website.json: '{tid}' için filter:true ama filtre yapılandırma dosyası bulunamadı.")
            elif isinstance(group, str) and group not in ctx.filter_groups and group not in declared_groups and group not in (type_groups or {}):
                problems.append(f"website.json: '{tid}' filtre grubu '{group}' geçersiz.")
        labels = t.get("labels")
        for loc in label_locales:
            if not isinstance(labels, dict) or not isinstance(labels.get(loc), str) or not labels[loc].strip():
                problems.append(f"website.json: new_tags '{tid}' için '{loc}' çevirisi (labels.{loc}) eksik.")
        if isinstance(labels, dict):
            for loc in labels:
                if loc not in label_locales:
                    warnings.append(f"website.json: '{tid}' için '{loc}' çevirisi yok sayılır (o dilin çeviri dosyasında etiket bölümü yok).")

    known = ctx.all_known_tags() | set(declared)
    for t in tags:
        if t not in known:
            if type_groups is None:
                warnings.append(f"website.json: etiket '{t}' çevirisi yok; sitede id'den üretilen ad görünür.")
            else:
                problems.append(f"website.json: etiket '{t}' web'de tanımlı değil; new_tags içinde tanımla (grup + çeviriler).")
    unused = set(declared) - set(tags)
    for t in sorted(unused):
        warnings.append(f"website.json: new_tags '{t}' bu karakterde kullanılmıyor ama sitede tanımlanacak.")

    for t in tags:
        if t in ctx.all_known_tags() and t not in declared:
            for loc in label_locales:
                if t not in wc.label_map(ctx.messages[loc]):
                    warnings.append(f"Etiket '{t}' için '{loc}' çevirisi yok; sitede id'den üretilen ad görünür.")
    return problems


# --------------------------------------------------------------- cross checks

@dataclass
class Validated:
    slug: str
    parsed: ParsedInputs
    warnings: list[str] = field(default_factory=list)


def check_conflicts(cfg: Config, ctx: WebContext, slug: str, owned: frozenset[str] = frozenset()) -> list[str]:
    """Anything already using this slug. `owned` lists paths (and "catalog") that an earlier,
    interrupted run of this tool wrote itself; those are not conflicts when resuming."""
    problems = []
    yaml_path = cfg.bot_characters_dir / f"{slug}.yaml"
    if yaml_path.exists() and str(yaml_path) not in owned:
        problems.append(f"Telegram: {yaml_path} zaten var.")
    for ext in ("jpg", "jpeg", "png", "webp"):
        p = cfg.bot_avatars_dir / f"{slug}.{ext}"
        if p.exists() and str(p) not in owned:
            problems.append(f"Telegram: avatar zaten var: {p}")
        w = cfg.web_images_dir / f"{slug}.{ext}"
        if w.exists() and str(w) not in owned:
            problems.append(f"Web: görsel zaten var: {w}")
    if (slug in ctx.existing_ids or slug in ctx.existing_slugs) and "catalog" not in owned:
        problems.append(f"Web: '{slug}' katalogda zaten var.")
    return problems


def validate_all(parsed: ParsedInputs, cfg: Config, ctx: WebContext, owned: frozenset[str] = frozenset()) -> Validated:
    warnings: list[str] = []
    problems = validate_telegram(parsed.telegram, warnings)
    slug = parsed.telegram.get("slug") if isinstance(parsed.telegram.get("slug"), str) else ""
    slug = slug.strip()

    problems += validate_website(parsed, ctx, cfg, warnings, owned)

    problems += validate_request(
        parsed.xavira, strict=cfg.xavira.strict_enums, warnings=warnings,
        profile_age=(parsed.telegram.get("profile") or {}).get("age") if isinstance(parsed.telegram.get("profile"), dict) else None,
    )

    ch = parsed.website_character
    if slug and ch.get("slug") != slug:
        problems.append(f"slug uyuşmuyor: telegram.yaml '{slug}', website.json '{ch.get('slug')}'.")
    tg_name = parsed.telegram.get("name")
    if isinstance(tg_name, str) and isinstance(ch.get("name"), str) and tg_name.strip() != ch["name"].strip():
        problems.append(f"isim uyuşmuyor: telegram.yaml '{tg_name}', website.json '{ch['name']}'.")
    profile = parsed.telegram.get("profile")
    if isinstance(profile, dict) and isinstance(profile.get("age"), int) and isinstance(ch.get("age"), int) and profile["age"] != ch["age"]:
        problems.append(f"yaş uyuşmuyor: telegram.yaml {profile['age']}, website.json {ch['age']}.")

    if slug and not problems:
        problems += check_conflicts(cfg, ctx, slug, owned)
        loader_problem = check_with_bot_loader(cfg.bot_dir, parsed.telegram_text, slug)
        if loader_problem:
            problems.append(loader_problem)
        if (cfg.bot_dir / "app" / "services" / "character_definition_loader.py").is_file() is False:
            warnings.append("Bot yükleyicisi bulunamadı; yalnızca aracın kendi kuralları uygulandı.")
    if problems:
        raise ValidationError(problems)
    return Validated(slug, parsed, warnings)
