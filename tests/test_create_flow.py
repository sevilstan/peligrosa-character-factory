"""End to end create flow in temp directories with a fake Xavira API and a fake docker/psql."""

import json
from pathlib import Path

import pytest

from character_factory import web_catalog as wc
from character_factory.core import Env
from character_factory.create import create_character, resume_character
from character_factory.errors import Declined, FactoryError, NeedsRebuild, ValidationError
from character_factory.inputs import RawInputs
from character_factory.runner import CommandResult
from character_factory.xavira import XaviraError

from .conftest import FakeXavira, ScriptedPrompter, make_image, snapshot


def paths(cfg):
    return {
        "yaml": cfg.bot_characters_dir / "mira.yaml",
        "tg_avatar": cfg.bot_avatars_dir / "mira.png",
        "web_image": cfg.web_images_dir / "mira.png",
        "catalog": cfg.web_catalog_path,
        "en": cfg.web_dir / "src/messages/en.json",
        "tr": cfg.web_dir / "src/messages/tr.json",
        "filter": cfg.web_dir / "src/lib/characterConfig.ts",
    }


def test_happy_path_creates_everything(env, cfg, api, runner, raw):
    state = create_character(env, raw)
    p = paths(cfg)

    # Xavira: one call, async mode, our idempotency key, the key itself never in the body
    assert len(api.posts) == 1 and api.posts[0]["wait"] is False and api.posts[0]["model_id"] == "realistic-sharp-v1"
    assert api.idem_keys == ["pcf-mira"]

    # Telegram YAML: original text kept, id inserted, still loadable by the bot's own loader
    text = p["yaml"].read_text(encoding="utf-8")
    assert "image_character_id: char-1-aaaaaaaa" in text
    assert text.replace("image_character_id: char-1-aaaaaaaa\n", "") == raw.telegram_text
    # the same image goes to Telegram and the web, with the real format's extension
    assert p["tg_avatar"].read_bytes() == p["web_image"].read_bytes() == api.image
    assert not (cfg.bot_avatars_dir / "mira.jpg").exists()

    # Web catalog: id == slug, isNew supported (type patched), tag registered, entry added once
    cat = p["catalog"].read_text(encoding="utf-8")
    assert [e.id for e in wc.list_entries(cat)].count("mira") == 1
    assert "isNew?: boolean;" in cat and "isNew: true," in cat
    assert "bookworm" in wc.parse_tag_groups(cat)["personality"]
    # filter config got the tag too, and translations were added in every enabled language
    assert "bookworm" in wc.parse_tag_groups(p["filter"].read_text(encoding="utf-8"))["personality"]
    assert wc.label_map(json.loads(p["en"].read_text()))["bookworm"] == "Bookworm"
    assert wc.label_map(json.loads(p["tr"].read_text()))["bookworm"] == "Kitapkurdu"

    # Telegram database row exists and is active; sync ran once
    assert runner.rows["mira"]["is_active"] is True and runner.sync_runs == 1
    assert state.done("completed")
    # archive holds the three originals and the avatar
    archive = cfg.archive_dir / "mira"
    assert {f.name for f in archive.iterdir()} == {"telegram.yaml", "xavira.json", "website.json", "avatar.png"}


def test_does_not_touch_other_characters_or_commit(env, cfg, runner, raw):
    before_yaml = {p.name: p.read_bytes() for p in cfg.bot_characters_dir.glob("*.yaml")}
    cat_before = cfg.web_catalog_path.read_text(encoding="utf-8")
    create_character(env, raw)
    for name, data in before_yaml.items():
        assert (cfg.bot_characters_dir / name).read_bytes() == data
    cat_after = cfg.web_catalog_path.read_text(encoding="utf-8")
    for e in wc.list_entries(cat_before):  # every existing entry is byte-identical
        assert cat_before[e.start:e.end] in cat_after
    forbidden = ("git", "docker build", "restart", "up", "push")
    for cmd in runner.commands:
        assert not any(w in cmd for w in ("commit", "push", "restart", "build", "up"))
    assert not (cfg.bot_dir / ".git").exists() and not (cfg.web_dir / ".git").exists()


def test_confirmations_asked_in_order(env, prompter, raw):
    create_character(env, raw)
    kinds = [("Xavira" if "gönder" in q.lower() else "dosya" if "dosya" in q.lower() else "senkron") for q in prompter.asked]
    assert kinds == ["Xavira", "dosya", "senkron"]
    out = prompter.output
    assert '"model_id": "realistic-sharp-v1"' in out and "Tahmini maliyet: 1" in out and "Mevcut bakiye" in out
    assert "KREDİ HARCAR" in out and "pcf-mira" in out


@pytest.mark.parametrize("declined,expect_calls", [("gönder", 0), ("dosya", 1), ("senkron", 1)])
def test_declining_each_approval_stops_safely(env, cfg, api, runner, raw, tree, declined, expect_calls):
    env.prompter.decline = (declined,)
    before = snapshot(tree)
    with pytest.raises(Declined):
        create_character(env, raw)
    assert len(api.posts) == expect_calls
    if declined == "gönder":
        assert snapshot(tree) == before
    if declined == "dosya":
        assert snapshot(tree) == before  # nothing written to production
    if declined == "senkron":
        assert runner.sync_runs == 0 and "mira" not in runner.rows


def test_invalid_input_spends_nothing(env, api, raw, tree):
    bad = RawInputs(raw.telegram_text.replace("slug: mira", "slug: Mira Hanim"), raw.xavira_text, raw.website_text)
    before = snapshot(tree)
    with pytest.raises(ValidationError):
        create_character(env, bad)
    assert api.calls == [] and snapshot(tree) == before


def test_api_key_never_written_anywhere(env, cfg, api, raw, tree):
    from .conftest import API_KEY
    env.redactor.add(API_KEY)
    create_character(env, raw)
    for root in (tree,):
        for f in root.rglob("*"):
            if f.is_file():
                assert API_KEY.encode() not in f.read_bytes(), f
    assert API_KEY not in env.prompter.output
    assert api.auth_headers and all(h == f"Bearer {API_KEY}" for h in api.auth_headers)


# --------------------------------------------------------------- recovery
class Boom(Exception):
    pass


def test_crash_after_xavira_response_then_resume_spends_no_second_credit(env, cfg, api, runner, raw, monkeypatch):
    import character_factory.create as create_mod
    original = create_mod._image_step
    monkeypatch.setattr(create_mod, "_image_step", lambda *a, **k: (_ for _ in ()).throw(Boom("power cut")))
    with pytest.raises(Boom):
        create_character(env, raw)
    assert len(api.posts) == 1
    state = env.store.load("mira")
    assert state.xavira["character_id"] == "char-1-aaaaaaaa" and not state.done("files_written")

    monkeypatch.setattr(create_mod, "_image_step", original)
    env.prompter.asked.clear()
    resume_character(env, "mira")
    assert len(api.posts) == 1  # still one charge
    assert not any("gönder" in q.lower() for q in env.prompter.asked)  # not even asked again
    assert env.store.load("mira").done("completed") and runner.rows["mira"]["is_active"]


def test_crash_before_response_is_saved_replays_same_idempotency_key(env, cfg, api, raw, monkeypatch):
    client_cls = type(env.client())
    original = client_cls.create_character

    def lose_response(self, body, idem):
        original(self, body, idem)  # the server charged and answered, but we "crash" before saving it
        raise Boom("connection dropped")

    monkeypatch.setattr(client_cls, "create_character", lose_response)
    with pytest.raises(Boom):
        create_character(env, raw)
    state = env.store.load("mira")
    assert state.done("xavira_requested") and not state.xavira.get("character_id")

    monkeypatch.setattr(client_cls, "create_character", original)
    create_character(env, raw)  # same command again
    assert len(api.posts) == 1 and api.idem_keys == ["pcf-mira", "pcf-mira"]  # replay, same key, one charge
    assert env.store.load("mira").done("completed")


def test_changed_xavira_json_after_charge_is_refused(env, api, raw):
    env.prompter.decline = ("dosya",)
    with pytest.raises(Declined):
        create_character(env, raw)
    changed = RawInputs(raw.telegram_text, raw.xavira_text.replace("realistic-sharp-v1", "realistic-v2"), raw.website_text)
    with pytest.raises(FactoryError, match="değiştirilemez"):
        create_character(env, changed)
    assert len(api.posts) == 1


def test_rerun_after_completion_is_refused_not_repeated(env, api, raw):
    create_character(env, raw)
    with pytest.raises(FactoryError, match="zaten tamamlanmış"):
        create_character(env, raw)
    assert len(api.posts) == 1


def test_failed_generation_is_refunded_and_retry_is_explicit(env, api, raw):
    api.fail_generation = True
    with pytest.raises(FactoryError, match="iade"):
        create_character(env, raw)
    assert env.store.load("mira").xavira["failed"] is True
    with pytest.raises(FactoryError, match="--retry"):
        create_character(env, raw)  # plain re-run does not silently pay again
    assert len(api.posts) == 1
    api.fail_generation = False
    api._polls = 0
    create_character(env, raw, retry_failed=True)
    assert len(api.posts) == 2 and api.idem_keys[-1] == "pcf-mira-r2"
    assert env.store.load("mira").done("completed")


@pytest.mark.parametrize("status,code", [(402, "insufficient_credits"), (422, "moderation_blocked"), (400, "invalid_traits")])
def test_api_rejections_leave_nothing_behind(env, cfg, api, raw, tree, status, code):
    api.post_error = (status, code)
    before = snapshot(tree)
    with pytest.raises(XaviraError) as err:
        create_character(env, raw)
    assert err.value.code == code
    assert snapshot(tree) == before
    assert not env.store.load("mira").xavira.get("character_id")


def test_low_balance_stops_before_sending(env, api, raw):
    api.balance = 0.0
    with pytest.raises(FactoryError, match="Bakiye"):
        create_character(env, raw)
    assert api.posts == []


# ----------------------------------------------------- production safety
def test_typecheck_failure_rolls_every_file_back(env, cfg, runner, raw, tree):
    runner.typecheck_result = CommandResult(2, "src/data/characters.ts(10,3): error TS2322", "")
    before = snapshot(tree)
    with pytest.raises(FactoryError, match="geri alındı"):
        create_character(env, raw)
    assert snapshot(tree) == before
    assert runner.sync_runs == 0
    assert not env.store.load("mira").done("files_written")


def test_typecheck_skipped_without_node_modules(env, cfg, runner, raw):
    (cfg.web_dir / "node_modules").rmdir()
    create_character(env, raw)
    assert cfg.web.typecheck_command not in runner.commands
    assert "tip kontrolü atlandı" in env.prompter.output


def test_unmounted_container_stops_before_sync(env, cfg, runner, raw):
    runner.mounted = False
    with pytest.raises(NeedsRebuild, match="mount"):
        create_character(env, raw)
    assert runner.sync_runs == 0
    # files are in place and the run can be resumed once the mount is fixed
    runner.mounted = True
    resume_character(env, "mira")
    assert runner.rows["mira"]["is_active"]


def test_sync_failure_is_reported(env, runner, raw):
    runner.sync_fail["mira"] = "bad yaml"
    with pytest.raises(FactoryError, match="bad yaml"):
        create_character(env, raw)


def test_write_failure_midway_restores_files(env, cfg, raw, tree, monkeypatch):
    import character_factory.core as core
    real = core.atomic_write
    calls = {"n": 0}

    def flaky(path, data):
        calls["n"] += 1
        if calls["n"] == 4:
            raise OSError("disk full")
        real(path, data)

    monkeypatch.setattr(core, "atomic_write", flaky)
    before = snapshot(tree)
    with pytest.raises(FactoryError, match="geri alındı"):
        create_character(env, raw)
    assert snapshot(tree) == before


def test_existing_slug_everywhere_is_refused(env, cfg, api, raw):
    (cfg.bot_characters_dir / "mira.yaml").write_text("name: x\nslug: mira\n")
    with pytest.raises(ValidationError, match="zaten var"):
        create_character(env, raw)
    assert api.calls == []


def test_existing_other_extension_image_blocks(env, cfg, api, raw):
    (cfg.web_images_dir / "mira.jpg").write_bytes(b"old")  # would shadow the new png on the site
    with pytest.raises(ValidationError, match="görsel zaten var"):
        create_character(env, raw)


def test_jpeg_avatar_gets_jpg_extension(env, cfg, api, raw):
    api.image = make_image("JPEG")
    create_character(env, raw)
    assert (cfg.bot_avatars_dir / "mira.jpg").exists() and (cfg.web_images_dir / "mira.jpg").exists()
    assert not (cfg.web_images_dir / "mira.png").exists()


def test_bad_image_stops_before_any_write(env, cfg, api, raw, tree):
    api.image = b"<html>not an image</html>"
    before = snapshot(tree)
    with pytest.raises(FactoryError, match="geçerli bir görsel"):
        create_character(env, raw)
    assert snapshot(tree) == before
