"""Characters that already have a database row, and the 'bot image must be rebuilt' flow."""

import pytest

from character_factory import web_catalog as wc
from character_factory.config import parse_config
from character_factory.create import create_character, resume_character
from character_factory.errors import Declined, FactoryError, NeedsRebuild
from character_factory.manage import status

from .conftest import FakeXavira, make_config, make_image


def web_flag(cfg):
    return wc.entry_flag(cfg.web_catalog_path.read_text(encoding="utf-8"), "mira", "isActive")


def seed_row(runner, active=True, digest=None):
    runner.rows["mira"] = {"id": "uuid-mira", "is_active": active, "sort_order": 7, "hash": digest}


# ------------------------------------------------- row already in the database
def test_inactive_row_stays_inactive_and_web_matches(env, cfg, runner, raw):
    seed_row(runner, active=False)
    create_character(env, raw)
    assert runner.rows["mira"]["is_active"] is False  # sync did not wake it up
    assert web_flag(cfg) is False  # the website mirrors Telegram: no inconsistency
    assert runner.updates == []  # the tool never issued an activation either
    assert runner.sync_runs == 1
    out = env.prompter.output
    assert "PASİF" in out and "set-active mira --on" in out
    report = status(env, "mira")
    assert report["telegram_active"] is False and report["web_active"] is False
    assert "TUTARSIZ" not in env.prompter.output


def test_inactive_row_can_then_be_activated_on_both_sides(env, cfg, runner, raw):
    from character_factory.manage import set_active
    seed_row(runner, active=False)
    create_character(env, raw)
    set_active(env, "mira", True)
    assert runner.rows["mira"]["is_active"] is True and web_flag(cfg) is True


def test_existing_active_row_with_changed_content_is_refreshed_by_sync(env, cfg, runner, raw):
    seed_row(runner, active=True, digest=-1)  # DB holds older text than the new YAML
    create_character(env, raw)
    assert runner.sync_runs == 1  # the sync ran (it is what refreshes the text fields)
    assert runner.rows["mira"]["hash"] != -1  # content brought up to date
    assert runner.rows["mira"]["is_active"] is True and runner.rows["mira"]["sort_order"] == 7  # kept
    assert web_flag(cfg) is True
    assert "metin alanlarını YAML'dan yeniler" in env.prompter.output


def test_existing_row_still_needs_sync_approval(env, cfg, runner, raw):
    seed_row(runner, active=True, digest=-1)
    env.prompter.decline = ("senkron",)
    with pytest.raises(Declined):
        create_character(env, raw)
    assert runner.sync_runs == 0 and runner.rows["mira"]["hash"] == -1  # nothing refreshed, nothing flipped
    assert not env.store.load("mira").done("db_synced")


def test_unchanged_existing_row_is_not_silently_skipped(env, runner, raw):
    create_character(env, raw)  # first run creates row and everything
    state = env.store.load("mira")
    state.unmark("completed", "db_synced")  # pretend the last step never finished
    runner.sync_runs = 0
    resume_character(env, "mira")
    assert runner.sync_runs == 1  # existing row -> sync ran again instead of just marking done


def test_sync_that_flips_is_active_is_caught(env, runner, raw):
    seed_row(runner, active=False, digest=-1)
    runner.sync_flips_active = True  # hypothetical backend bug / behaviour change
    with pytest.raises(FactoryError, match="is_active değerini değiştirdi"):
        create_character(env, raw)


def test_web_and_telegram_mismatch_is_warned_when_database_unreadable_then_fixed_by_status(env, cfg, runner, raw):
    create_character(env, raw)
    runner.rows["mira"]["is_active"] = False  # someone deactivated it in the DB by hand
    report = status(env, "mira")
    assert report["telegram_active"] is False and report["web_active"] is True
    assert "TUTARSIZ" in env.prompter.output


def test_other_rows_are_never_touched(env, runner, raw):
    seed_row(runner, active=False)
    # another character is deliberately inactive and its text in the DB differs from its YAML
    runner.rows["defne"] = {"id": "uuid-defne", "is_active": False, "sort_order": 1, "hash": 1}
    create_character(env, raw)
    assert runner.rows["defne"]["is_active"] is False and runner.rows["defne"]["sort_order"] == 1
    assert runner.updates == []


# -------------------------------------------------------- image rebuild flow
def test_baked_image_stops_before_sync_with_exact_instructions(env, cfg, runner, raw):
    runner.mounted = False
    with pytest.raises(NeedsRebuild) as err:
        create_character(env, raw)
    msg = str(err.value)
    assert "COPY edilmiş" in msg and "rebuild" in msg and "restart" in msg and "resume mira" in msg
    assert runner.sync_runs == 0 and "mira" not in runner.rows
    state = env.store.load("mira")
    assert state.done("files_written") and not state.done("db_synced") and not state.done("completed")
    assert (cfg.bot_characters_dir / "mira.yaml").exists()  # files are in place, waiting for the image


def test_resume_without_rebuilding_still_refuses_and_changes_nothing(env, cfg, runner, api, raw):
    runner.mounted = False
    with pytest.raises(NeedsRebuild):
        create_character(env, raw)
    before = (cfg.bot_characters_dir / "mira.yaml").read_bytes()
    with pytest.raises(NeedsRebuild):
        resume_character(env, "mira")
    assert (cfg.bot_characters_dir / "mira.yaml").read_bytes() == before
    assert len(api.posts) == 1 and runner.sync_runs == 0


def test_resume_after_rebuild_completes_sync_without_paying_or_rewriting(env, cfg, runner, api, raw, monkeypatch):
    runner.mounted = False
    with pytest.raises(NeedsRebuild):
        create_character(env, raw)
    files = {p: p.read_bytes() for p in (cfg.bot_characters_dir / "mira.yaml", cfg.bot_avatars_dir / "mira.png", cfg.web_images_dir / "mira.png", cfg.web_catalog_path)}
    mtimes = {p: p.stat().st_mtime_ns for p in files}
    writes = []
    import character_factory.core as core
    real = core.atomic_write
    monkeypatch.setattr(core, "atomic_write", lambda path, data: (writes.append(path), real(path, data)))

    runner.rebuild()  # the operator rebuilds the bot image (the tool never does)
    env.prompter.asked.clear()
    resume_character(env, "mira")

    assert len(api.posts) == 1  # no second credit
    assert not any("gönder" in q.lower() for q in env.prompter.asked)  # not even asked
    assert all(p.read_bytes() == b and p.stat().st_mtime_ns == mtimes[p] for p, b in files.items())  # nothing rewritten
    assert writes == []
    assert runner.sync_runs == 1 and runner.rows["mira"]["is_active"] is True
    assert env.store.load("mira").done("completed")
    assert web_flag(cfg) is True


def test_resume_after_rebuild_when_bot_restart_already_created_the_row(env, cfg, runner, api, raw):
    """After the rebuild the bot restarts and its own startup sync creates the row first."""
    runner.mounted = False
    with pytest.raises(NeedsRebuild):
        create_character(env, raw)
    runner.rebuild()
    runner.restart_bot()
    assert runner.rows["mira"]["is_active"] is True
    resume_character(env, "mira")
    assert env.store.load("mira").done("completed") and len(api.posts) == 1
    assert runner.rows["mira"]["is_active"] is True and web_flag(cfg) is True
    assert "zaten var" in env.prompter.output


def test_rebuild_with_inactive_row_created_meanwhile_keeps_both_sides_consistent(env, cfg, runner, raw):
    """Operator deactivated the DB row between rebuild and resume: files were written active, resume must not flip it."""
    runner.mounted = False
    with pytest.raises(NeedsRebuild):
        create_character(env, raw)
    runner.rebuild()
    runner.restart_bot()
    runner.rows["mira"]["is_active"] = False
    resume_character(env, "mira")
    assert runner.rows["mira"]["is_active"] is False
    assert "UYARI: Telegram aktif=False, web aktif=True" in env.prompter.output  # reported, not silently fixed
    assert runner.updates == []


def test_rebuild_missing_only_the_avatar_is_detected(env, cfg, runner, raw):
    runner.mounted = False
    with pytest.raises(NeedsRebuild):
        create_character(env, raw)
    runner.rebuild()
    del runner.image_files["avatars/mira.png"]  # image built before the avatar was copied
    with pytest.raises(NeedsRebuild, match="avatars/mira.png"):
        resume_character(env, "mira")


def test_mount_status_detection(env, runner):
    assert env.telegram.mount_status() == "mounted"
    runner.mounted = False
    assert env.telegram.mount_status() == "baked"


# -------------------------------------------------- idempotency not verified
def test_approval_screen_says_idempotency_is_unverified(env, raw):
    create_character(env, raw)
    assert "DOĞRULANMADI" in env.prompter.output


def test_ambiguous_previous_request_warns_when_balance_dropped(env, api, raw, monkeypatch):
    client_cls = type(env.client())
    original = client_cls.create_character

    def lose(self, body, idem):
        original(self, body, idem)
        raise ConnectionError("dropped")

    monkeypatch.setattr(client_cls, "create_character", lose)
    with pytest.raises(ConnectionError):
        create_character(env, raw)
    monkeypatch.setattr(client_cls, "create_character", original)
    env.prompter.said.clear()
    create_character(env, raw)
    out = env.prompter.output
    assert "cevap kaydedilemedi" in out and "ücret ALINMIŞ görünüyor" in out
    assert len(api.posts) == 1


def test_ambiguous_previous_request_without_charge(env, api, raw, monkeypatch):
    client_cls = type(env.client())
    original = client_cls.create_character

    def lose(self, body, idem):
        raise ConnectionError("dropped before reaching the server")

    monkeypatch.setattr(client_cls, "create_character", lose)
    with pytest.raises(ConnectionError):
        create_character(env, raw)
    monkeypatch.setattr(client_cls, "create_character", original)
    env.prompter.said.clear()
    create_character(env, raw)
    assert "muhtemelen işlenmedi" in env.prompter.output


# ------------------------------------------------ configurable telegram paths
def test_avatar_and_yaml_directories_are_configurable(tree, api, runner, prompter, raw):
    from dataclasses import replace
    from character_factory.core import Env
    from character_factory.ui import Redactor
    from character_factory.xavira import XaviraClient
    base = make_config(tree)
    custom = tree / "bot" / "custom_avatars"
    cfg = replace(base, telegram=replace(base.telegram, avatars_dir="custom_avatars", container_characters_dir=""))
    assert cfg.bot_avatars_dir == custom and cfg.bot_characters_dir == tree / "bot" / "characters"
    runner2 = type(runner)(cfg)
    e = Env(cfg, prompter, runner2, Redactor(), lambda k: XaviraClient(cfg.xavira.base_url, k, transport=api, sleep=lambda s: None), environ={})
    create_character(e, raw)
    assert (custom / "mira.png").exists() and not (tree / "bot/characters/avatars/mira.png").exists()


def test_config_parses_directory_overrides():
    cfg = parse_config({"paths": {"bot_dir": "/b", "web_dir": "/w", "work_dir": "/k"},
                        "telegram": {"characters_dir": "chars", "avatars_dir": "/abs/avatars"}})
    assert str(cfg.bot_characters_dir) == "/b/chars" and str(cfg.bot_avatars_dir) == "/abs/avatars"
    default = parse_config({"paths": {"bot_dir": "/b", "web_dir": "/w", "work_dir": "/k"}})
    assert str(default.bot_avatars_dir) == "/b/characters/avatars"
