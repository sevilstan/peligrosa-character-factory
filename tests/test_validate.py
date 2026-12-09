import copy
import json
from pathlib import Path

import pytest
import yaml

from character_factory.errors import ValidationError
from character_factory.inputs import RawInputs, parse_inputs
from character_factory.validate import check_with_bot_loader, load_web_context, parse_enabled_locales, validate_all, validate_telegram
from character_factory.xavira import validate_request

from .conftest import FIX

BOT_YAMLS = sorted((FIX / "bot" / "characters").glob("*.yaml"))


@pytest.mark.parametrize("path", BOT_YAMLS, ids=lambda p: p.stem)
def test_real_bot_yamls_pass_our_rules_and_the_bots_own_loader(path, cfg):
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data = {k: v for k, v in data.items() if k != "image_character_id"}  # real ones have it; new input must not
    warnings: list[str] = []
    problems = validate_telegram(data, warnings)
    if not (data.get("profile") or {}).get("age"):  # older characters without an age cannot get pictures: that is the only complaint
        assert len(problems) == 1 and "profile.age zorunlu" in problems[0]
    else:
        assert problems == []
    assert check_with_bot_loader(cfg.bot_dir, path.read_text(encoding="utf-8"), path.stem) is None


def mutate(raw: RawInputs, tg=None, xv=None, web=None) -> RawInputs:
    t = yaml.safe_load(raw.telegram_text)
    x = json.loads(raw.xavira_text)
    w = json.loads(raw.website_text)
    for fn, obj in ((tg, t), (xv, x), (web, w)):
        if fn:
            fn(obj)
    return RawInputs(yaml.safe_dump(t, allow_unicode=True), json.dumps(x), json.dumps(w))


def problems_for(raw, cfg) -> str:
    ctx = load_web_context(cfg)
    with pytest.raises(ValidationError) as err:
        validate_all(parse_inputs(raw), cfg, ctx)
    return str(err.value)


def test_examples_are_valid(raw, cfg):
    v = validate_all(parse_inputs(raw), cfg, load_web_context(cfg))
    assert v.slug == "mira"


@pytest.mark.parametrize("name,fn,expected", [
    ("under 18 telegram", lambda t: t["profile"].update(age=17), "18"),
    ("no age", lambda t: t["profile"].pop("age"), "profile.age zorunlu"),
    ("bad slug", lambda t: t.update(slug="Mira Hanim"), "slug yalnızca"),
    ("image id preset", lambda t: t.update(image_character_id="abcdefgh1234"), "boş bırakılmalı"),
    ("opening too long", lambda t: t["opening_messages"].update(tr="x" * 501), "500"),
    ("opening bad lang", lambda t: t["opening_messages"].update(turkish="x"), "iki harfli"),
    ("bio too long", lambda t: t["profile"].update(bio="x" * 601), "bio"),
    ("too many highlights", lambda t: t["profile"].update(highlights=list("abcdef")), "highlights"),
    ("personality wrong type", lambda t: t["personality"].update(core_traits="x"), "liste olmalı"),
])
def test_telegram_rules(raw, cfg, name, fn, expected):
    msg = problems_for(mutate(raw, tg=fn), cfg)
    assert expected in msg


def test_bot_loader_rejection_is_reported(cfg):
    text = (FIX / "bot/characters/defne.yaml").read_text(encoding="utf-8").replace("age: 24", "age: 17")
    assert "bot yükleyicisi reddetti" in check_with_bot_loader(cfg.bot_dir, text, "defne")


def test_bot_loader_check_leaves_no_files_in_bot_folder(cfg):
    check_with_bot_loader(cfg.bot_dir, (FIX / "bot/characters/defne.yaml").read_text(encoding="utf-8"), "defne")
    assert not list(cfg.bot_dir.rglob("__pycache__"))


@pytest.mark.parametrize("name,fn,expected", [
    ("id != slug", lambda w: w["character"].update(id="other"), "id ve slug aynı"),
    ("name mismatch", lambda w: w["character"].update(name="Mirra"), "isim uyuşmuyor"),
    ("age mismatch", lambda w: w["character"].update(age=30), "yaş uyuşmuyor"),
    ("under 18", lambda w: w["character"].update(age=16), "18"),
    ("missing locale", lambda w: w["character"]["description"].pop("tr"), "description.tr"),
    ("unknown field", lambda w: w["character"].update(secret="x"), "olmayan alan"),
    ("inactive on create", lambda w: w["character"].update(isActive=False), "aktif oluşturulur"),
    ("isNew not bool", lambda w: w["character"].update(isNew="yes"), "isNew"),
    ("missing required", lambda w: w["character"].pop("openingMessage"), "zorunlu alan eksik: openingMessage"),
    ("bad tag chars", lambda w: w["character"]["tags"].append("Kitap Kurdu"), "geçersiz"),
    ("duplicate tag", lambda w: w["character"]["tags"].append("slim"), "tekrarlanan"),
    ("unknown tag undeclared", lambda w: (w.update(new_tags=[]),), "tanımlı değil"),
    ("new tag no tr label", lambda w: w["new_tags"][0]["labels"].pop("tr"), "'tr' çevirisi"),
    ("new tag unknown group", lambda w: w["new_tags"][0].update(group="nope"), "grubu 'nope' yok"),
    ("new tag already exists", lambda w: w["new_tags"].append({"id": "slim", "group": "appearance", "labels": {"en": "x", "tr": "y"}}), "zaten var"),
    ("filter without group", lambda w: w["new_tags"][0].pop("group"), "group"),
])
def test_website_rules(raw, cfg, name, fn, expected):
    assert expected in problems_for(mutate(raw, web=fn), cfg)


def test_new_group_needs_labels_and_unlocks_new_tags(raw, cfg):
    def newgroup(w):
        w["new_groups"] = [{"id": "vibe", "labels": {"en": "Vibe"}}]
        w["new_tags"][0]["group"] = "vibe"
    assert "new_groups 'vibe' için 'tr'" in problems_for(mutate(raw, web=newgroup), cfg)

    def good(w):
        w["new_groups"] = [{"id": "vibe", "labels": {"en": "Vibe", "tr": "Hava"}}]
        w["new_tags"][0]["group"] = "vibe"
    ctx = load_web_context(cfg)
    validate_all(parse_inputs(mutate(raw, web=good)), cfg, ctx)  # no error


@pytest.mark.parametrize("name,fn,expected", [
    ("unknown model", lambda x: x.update(model_id="made-up"), "bilinmeyen model_id"),
    ("bad enum", lambda x: x["traits"].update(hairColor="purple"), "hairColor"),
    ("missing gender", lambda x: x["traits"].pop("gender"), "traits.gender"),
    ("scene too long", lambda x: x.update(scene="a" * 1001), "scene"),
    ("appearance too long", lambda x: x.update(appearance="a" * 301), "appearance"),
    ("callback url", lambda x: x.update(callback_url="https://evil"), "izin verilmeyen"),
])
def test_xavira_rules(raw, cfg, name, fn, expected):
    assert expected in problems_for(mutate(raw, xv=fn), cfg)


def test_xavira_relaxed_enums_only_warn():
    warnings: list[str] = []
    body = {"model_id": "brand-new-v9", "traits": {"gender": "female", "ageRange": "23-29", "hairColor": "teal"}}
    assert validate_request(body, strict=False, warnings=warnings) == []
    assert len(warnings) == 2


def test_xavira_non_english_scene_warns():
    w: list[str] = []
    validate_request({"model_id": "realistic-v2", "traits": {"gender": "female", "ageRange": "23-29"}, "scene": "sıcak ışık"}, True, w)
    assert any("İngilizce" in x for x in w)


def test_age_range_mismatch_warns():
    w: list[str] = []
    validate_request({"model_id": "realistic-v2", "traits": {"gender": "female", "ageRange": "18-22"}}, True, w, profile_age=35)
    assert any("uyumsuz" in x for x in w)


def test_enabled_locales_parsed_from_real_locales_file():
    text = (FIX / "web_head/src/lib/locales.ts").read_text(encoding="utf-8")
    assert parse_enabled_locales(text) == ["en", "tr"]
