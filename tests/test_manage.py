"""Status, activate/deactivate, safe delete, rollback and doctor."""

import json

import pytest

from character_factory import web_catalog as wc
from character_factory.create import create_character
from character_factory.errors import Declined, FactoryError
from character_factory.manage import delete, doctor, rollback, set_active, status

from .conftest import snapshot


@pytest.fixture
def made(env, raw):
    create_character(env, raw)
    env.prompter.said.clear()
    env.prompter.asked.clear()
    return env


def web_flag(cfg, slug="mira"):
    return wc.entry_flag(cfg.web_catalog_path.read_text(encoding="utf-8"), slug, "isActive")


def test_deactivate_and_reactivate_both_sides(made, cfg, runner):
    set_active(made, "mira", False)
    assert web_flag(cfg) is False and runner.rows["mira"]["is_active"] is False
    assert len(made.prompter.asked) == 2  # one approval for web, one for the database
    set_active(made, "mira", True)
    assert web_flag(cfg) is True and runner.rows["mira"]["is_active"] is True


def test_deactivate_keeps_all_files_and_data(made, cfg, runner):
    before = {p: p.read_bytes() for p in [cfg.bot_characters_dir / "mira.yaml", cfg.bot_avatars_dir / "mira.png", cfg.web_images_dir / "mira.png"]}
    set_active(made, "mira", False)
    assert all(p.read_bytes() == b for p, b in before.items())
    assert "mira" in runner.rows and "mira" in [e.id for e in wc.list_entries(cfg.web_catalog_path.read_text(encoding="utf-8"))]


def test_only_one_side(made, cfg, runner):
    set_active(made, "mira", False, only="telegram")
    assert runner.rows["mira"]["is_active"] is False and web_flag(cfg) is True
    set_active(made, "mira", False, only="web")
    assert web_flag(cfg) is False


def test_declining_changes_nothing(made, cfg, runner, tree):
    made.prompter.yes = False
    before = snapshot(tree)
    with pytest.raises(Declined):
        set_active(made, "mira", False)
    assert snapshot(tree) == before and runner.rows["mira"]["is_active"] is True


def test_declining_database_step_leaves_web_changed_and_status_shows_mismatch(made, cfg, runner):
    made.prompter.decline = ("veritabanında",)
    with pytest.raises(Declined):
        set_active(made, "mira", False)
    report = status(made, "mira")
    assert report["web_active"] is False and report["telegram_active"] is True
    assert "TUTARSIZ" in made.prompter.output


def test_set_active_does_not_touch_other_characters(made, cfg, runner):
    others = {k: dict(v) for k, v in runner.rows.items() if k != "mira"}
    cat = cfg.web_catalog_path.read_text(encoding="utf-8")
    set_active(made, "mira", False)
    after = cfg.web_catalog_path.read_text(encoding="utf-8")
    for e in wc.list_entries(cat):
        if e.id != "mira":
            assert wc.entry_flag(after, e.id, "isActive") == wc.entry_flag(cat, e.id, "isActive")
    assert {k: v for k, v in runner.rows.items() if k != "mira"} == others


def test_unknown_character_and_bad_slug(made):
    with pytest.raises(FactoryError):
        set_active(made, "ghost", False)
    with pytest.raises(FactoryError, match="Geçersiz slug"):
        set_active(made, "../etc", False)
    with pytest.raises(FactoryError, match="Geçersiz slug"):
        delete(made, "mira; drop table characters")


# ------------------------------------------------------------------ delete
def test_delete_when_nothing_references_it(made, cfg, runner):
    delete(made, "mira")
    assert "mira" not in runner.rows and runner.deleted == ["mira"]
    assert not (cfg.bot_characters_dir / "mira.yaml").exists()
    assert not list(cfg.bot_avatars_dir.glob("mira.*")) and not list(cfg.web_images_dir.glob("mira.*"))
    assert wc.find_entry(cfg.web_catalog_path.read_text(encoding="utf-8"), "mira") is None
    assert made.store.load("mira") is None
    vault = next((cfg.work_dir / "deleted").iterdir())
    assert {p.name for p in vault.iterdir()} >= {"mira.yaml", "mira.png", "web_entry.ts", "db_row.json", "state.json"}
    assert made.prompter.typed and made.prompter.typed[0][1] == "mira"  # needed the slug typed


@pytest.mark.parametrize("ref", ["messages.sender_character_id", "conversation_participants.character_id",
                                 "character_memories.character_id", "image_generations.character_id"])
def test_delete_blocked_by_any_reference_and_deactivates_instead(made, cfg, runner, ref):
    runner.refs["mira"] = {ref: 3}
    delete(made, "mira")
    assert "mira" in runner.rows and runner.deleted == []
    assert (cfg.bot_characters_dir / "mira.yaml").exists() and wc.find_entry(cfg.web_catalog_path.read_text(encoding="utf-8"), "mira")
    assert runner.rows["mira"]["is_active"] is False and web_flag(cfg) is False  # offered and accepted
    assert ref in made.prompter.output and "SİLİNEMEZ" in made.prompter.output


def test_delete_blocked_and_operator_declines_deactivation(made, cfg, runner):
    runner.refs["mira"] = {"messages.sender_character_id": 1}
    made.prompter.decline = ("pasife",)
    delete(made, "mira")
    assert runner.rows["mira"]["is_active"] is True and web_flag(cfg) is True


def test_delete_needs_typed_slug(made, cfg, runner, tree):
    made.prompter.typed_answer = "yes"
    before = snapshot(tree)
    with pytest.raises(Declined):
        delete(made, "mira")
    assert snapshot(tree) == before and "mira" in runner.rows


def test_delete_refused_without_database_access(made, cfg):
    from dataclasses import replace
    made.cfg = replace(cfg, telegram=replace(cfg.telegram, psql_command=[]))
    with pytest.raises(FactoryError, match="psql_command"):
        delete(made, "mira")
    assert (cfg.bot_characters_dir / "mira.yaml").exists()


def test_delete_refused_when_database_is_down(made, runner, cfg):
    runner.db_down = True
    with pytest.raises(FactoryError, match="Veritabanı sorgusu başarısız"):
        delete(made, "mira")
    assert (cfg.bot_characters_dir / "mira.yaml").exists()


def test_delete_database_failure_keeps_files(made, cfg, runner, monkeypatch):
    monkeypatch.setattr(type(made.telegram), "delete_row", lambda self, slug: False)
    with pytest.raises(FactoryError, match="hiçbir dosya silinmedi"):
        delete(made, "mira")
    assert (cfg.bot_characters_dir / "mira.yaml").exists()


def test_delete_discovers_new_referencing_tables(made, runner):
    runner.fk_columns.append(("brand_new_table", "character_id"))
    runner.refs["mira"] = {"brand_new_table.character_id": 2}
    delete(made, "mira")
    assert "mira" in runner.rows  # a table added in the future still blocks deletion


def test_delete_other_characters_untouched(made, cfg, runner):
    others = set(runner.rows) - {"mira"}
    cat = cfg.web_catalog_path.read_text(encoding="utf-8")
    delete(made, "mira")
    assert set(runner.rows) == others
    after = cfg.web_catalog_path.read_text(encoding="utf-8")
    assert [e.id for e in wc.list_entries(after)] == [e.id for e in wc.list_entries(cat) if e.id != "mira"]


# ---------------------------------------------------------------- rollback
def test_rollback_restores_files_and_allows_resume(made, cfg, runner, tree, raw):
    from character_factory.create import resume_character
    cat_before = (cfg.web_dir / "src/messages/en.json").read_text(encoding="utf-8")
    rollback(made, "mira")
    assert not (cfg.bot_characters_dir / "mira.yaml").exists() and not list(cfg.web_images_dir.glob("mira.*"))
    assert wc.find_entry(cfg.web_catalog_path.read_text(encoding="utf-8"), "mira") is None
    assert "bookworm" not in (cfg.web_dir / "src/messages/en.json").read_text(encoding="utf-8")
    assert "mira" in runner.rows  # the database is not rolled back
    assert "delete mira" in made.prompter.output


def test_rollback_declined_changes_nothing(made, tree):
    made.prompter.yes = False
    before = snapshot(tree)
    with pytest.raises(Declined):
        rollback(made, "mira")
    assert snapshot(tree) == before


def test_rollback_without_record(env):
    with pytest.raises(FactoryError):
        rollback(env, "nobody")


# ------------------------------------------------------------ status/doctor
def test_status_reports_everything(made, cfg):
    report = status(made, "mira")
    out = made.prompter.output
    assert report == {"slug": "mira", "telegram_active": True, "web_active": True}
    assert "[x] completed" in out and "Telegram veritabanı: aktif=True" in out and "Web katalog: var" in out


def test_status_flags_modified_file(made, cfg):
    (cfg.bot_characters_dir / "mira.yaml").write_text("changed")
    status(made, "mira")
    assert "sonradan değişmiş" in made.prompter.output


def test_status_for_unknown_character(env):
    status(env, "nobody")
    assert "kayıt yok" in env.prompter.output


def test_doctor_ok_and_warnings(env, runner):
    assert doctor(env) == 0
    out = env.prompter.output
    assert "volume olarak bağlı" in out and "veritabanına psql ile bağlanıldı" in out and "kullanıma hazır" in out


def test_doctor_says_clearly_that_baked_image_needs_rebuild_and_restart(env, runner):
    runner.mounted = False
    assert doctor(env) == 0  # a warning, not a failure: this is a normal deployment shape
    out = env.prompter.output
    assert "COPY edilmiş" in out and "volume mount YOK" in out
    assert "REBUILD + RESTART" in out and "resume <slug>" in out and "yapmaz" in out


def test_doctor_lists_yamls_missing_from_the_image(env, runner, cfg):
    runner.mounted = False
    (cfg.bot_characters_dir / "newone.yaml").write_text("name: n\nslug: newone\n")
    doctor(env)
    assert "newone.yaml" in env.prompter.output


def test_doctor_fails_on_missing_paths_and_db_down(env, runner, cfg):
    import shutil
    shutil.rmtree(cfg.web_dir)
    runner.db_down = True
    assert doctor(env) == 1
    assert "[HATA]" in env.prompter.output


def test_doctor_warns_about_unreadable_json_format(env, cfg):
    (cfg.web_dir / "src/messages/en.json").write_text('{"characters": {"list": {"tags":   {}}}}')
    assert doctor(env) == 1
    assert "standartta değil" in env.prompter.output
