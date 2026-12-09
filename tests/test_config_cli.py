import io
import os
import stat

import pytest

from character_factory import cli
from character_factory.config import ConfigError, find_config, load_config, parse_config
from character_factory.errors import FactoryError
from character_factory.inputs import read_pasted
from character_factory.ui import Redactor, get_api_key, read_dotenv

from .conftest import API_KEY, EXAMPLES, ScriptedPrompter

ROOT = EXAMPLES.parent


def test_example_config_parses():
    cfg = load_config(str(ROOT / "config.example.toml"))
    assert str(cfg.bot_dir) == "/opt/peligrosa" and cfg.telegram.container_exec[:2] == ["docker", "compose"]
    assert cfg.web.required_locales == ["en", "tr"] and cfg.xavira.estimated_cost_credits == {}


def test_no_server_value_is_hardcoded_in_code():
    import pathlib
    code = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "character_factory").glob("*.py"))
    for needle in ("/opt/peligrosa", "docker-compose", "realistic-sharp-v1 =", "cost_credits = "):
        assert needle not in code


@pytest.mark.parametrize("data,msg", [
    ({}, "paths"),
    ({"paths": {"bot_dir": "a", "web_dir": "b"}}, "work_dir"),
    ({"paths": {"bot_dir": "a", "web_dir": "b", "work_dir": "c"}, "bogus": {}}, "Unknown section"),
    ({"paths": {"bot_dir": "a", "web_dir": "b", "work_dir": "c"}, "xavira": {"base_url": "http://x"}}, "https"),
    ({"paths": {"bot_dir": "a", "web_dir": "b", "work_dir": "c"}, "xavira": {"typo_key": 1}}, "Unknown key"),
    ({"paths": {"bot_dir": "a", "web_dir": "b", "work_dir": "c"}, "web": {"required_locales": ["tr"]}}, "en"),
    ({"paths": {"bot_dir": "a", "web_dir": "b", "work_dir": "c"}, "xavira": {"estimated_cost_credits": {"m": -1}}}, ">= 0"),
    ({"paths": {"bot_dir": "a", "web_dir": "b", "work_dir": "c"}, "telegram": {"psql_command": "psql"}}, "list"),
])
def test_bad_config_gives_clear_errors(data, msg):
    with pytest.raises(ConfigError, match=msg):
        parse_config(data)


def test_missing_and_invalid_config_files(tmp_path):
    with pytest.raises(ConfigError, match="config.toml bulunamadı"):
        find_config(str(tmp_path / "nope.toml"))
    bad = tmp_path / "c.toml"
    bad.write_text("not = [valid")
    with pytest.raises(ConfigError, match="invalid TOML"):
        load_config(str(bad))


# ----------------------------------------------------------------- secrets
def test_api_key_sources_in_order(tmp_path):
    red = Redactor()
    p = ScriptedPrompter(secret="from-prompt-123456")
    assert get_api_key("K", p, red, None, {"K": "from-env-123456"}) == "from-env-123456"
    env_file = tmp_path / ".env"
    env_file.write_text("# c\nK='from-file-123456'\n")
    os.chmod(env_file, 0o600)
    assert get_api_key("K", p, red, env_file, {}) == "from-file-123456"
    assert not any("okunabilir" in s for s in p.said)
    assert get_api_key("K", p, red, tmp_path / "missing", {}) == "from-prompt-123456"


def test_world_readable_dotenv_warns(tmp_path):
    f = tmp_path / ".env"
    f.write_text("K=abcdef123456\n")
    os.chmod(f, 0o644)
    p = ScriptedPrompter()
    get_api_key("K", p, Redactor(), f, {})
    assert any("chmod 600" in s for s in p.said)


def test_empty_key_is_an_error():
    with pytest.raises(FactoryError):
        get_api_key("K", ScriptedPrompter(secret=" "), Redactor(), None, {})


def test_redactor_hides_key_and_bearer_tokens():
    r = Redactor()
    r.add(API_KEY)
    assert API_KEY not in r(f"key={API_KEY}") and "***" in r("Authorization: Bearer abcdefghijkl1234")


def test_log_file_never_contains_key(tmp_path, cfg):
    import logging
    red = Redactor()
    red.add(API_KEY)
    cli.setup_logging(cfg, red)
    logging.getLogger("character_factory").info("calling with %s", API_KEY)
    for h in logging.getLogger("character_factory").handlers:
        h.flush()
    assert API_KEY not in (cfg.log_dir / "factory.log").read_text()
    assert "***" in (cfg.log_dir / "factory.log").read_text()


def test_dotenv_parser():
    assert read_dotenv(ROOT / ".env.example") == {"XAVIRA_API_KEY": ""}


# --------------------------------------------------------------------- cli
def test_paste_reads_until_eof_marker():
    out = io.StringIO()
    text = read_pasted("telegram.yaml", io.StringIO("a: 1\nb: 2\nEOF\nignored\n"), out)
    assert text == "a: 1\nb: 2\n"
    with pytest.raises(Exception):
        read_pasted("x", io.StringIO("EOF\n"), out)


def test_cli_create_from_files_end_to_end(env, cfg, runner, capsys):
    argv = ["create", "--telegram", str(EXAMPLES / "telegram.yaml.example"), "--xavira", str(EXAMPLES / "xavira.json.example"),
            "--website", str(EXAMPLES / "website.json.example")]
    assert cli.main(argv, env=env) == 0
    assert runner.rows["mira"]["is_active"] is True


def test_cli_partial_file_args_rejected(env, capsys):
    assert cli.main(["create", "--telegram", "x.yaml"], env=env) == 1
    assert "Üç dosyayı" in capsys.readouterr().err


def test_cli_validation_error_exit_code_and_message(env, tmp_path, capsys, api):
    bad = tmp_path / "t.yaml"
    bad.write_text("name: X\nslug: BAD SLUG\n")
    code = cli.main(["create", "--telegram", str(bad), "--xavira", str(EXAMPLES / "xavira.json.example"), "--website", str(EXAMPLES / "website.json.example")], env=env)
    assert code == 1 and "Girdi hataları" in capsys.readouterr().err and api.calls == []


def test_cli_declined_exit_code(env, capsys):
    env.prompter.yes = False
    argv = ["create", "--telegram", str(EXAMPLES / "telegram.yaml.example"), "--xavira", str(EXAMPLES / "xavira.json.example"), "--website", str(EXAMPLES / "website.json.example")]
    assert cli.main(argv, env=env) == 1 and "onaylanmadı" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["status", "mira"], ["doctor"]])
def test_cli_read_only_commands(env, argv):
    assert cli.main(argv, env=env) in (0, 1)


def test_cli_set_active_requires_direction():
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["set-active", "mira"])


def test_cli_keyboard_interrupt_message(env, monkeypatch, capsys):
    monkeypatch.setattr(cli, "status", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert cli.main(["status", "mira"], env=env) == 130
    assert "güvenlidir" in capsys.readouterr().err


def test_entry_script_runs():
    import subprocess, sys
    r = subprocess.run([sys.executable, str(ROOT / "create_character.py"), "--help"], capture_output=True, text=True)
    assert r.returncode == 0 and "set-active" in r.stdout
