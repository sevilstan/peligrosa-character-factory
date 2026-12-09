"""Configuration (TOML). Nothing about the server is hardcoded in the code:
paths, docker commands and the database command all come from here."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .errors import ConfigError

CONFIG_ENV = "CHARACTER_FACTORY_CONFIG"


@dataclass(frozen=True)
class XaviraConfig:
    base_url: str = "https://api.xavira.ai"
    api_key_env: str = "XAVIRA_API_KEY"
    poll_interval_seconds: float = 2.0
    timeout_seconds: float = 300.0
    max_retries: int = 3
    strict_enums: bool = True
    # model_id -> credits, filled by the operator. Only used for the pre-call estimate;
    # the real cost always comes from the API response.
    estimated_cost_credits: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class TelegramConfig:
    # Prefix that runs a command inside the bot container (a docker compose exec command).
    # Empty list = run the sync directly on the host, inside bot_dir.
    container_exec: list[str] = field(default_factory=list)
    python: str = "python"
    container_characters_dir: str = ""  # where the container sees characters/; "" = skip check
    # Where the bot reads YAML files and avatar pictures ON THIS MACHINE. Empty = the bot's own
    # layout (<bot_dir>/characters and <bot_dir>/characters/avatars). Relative paths start at bot_dir.
    characters_dir: str = ""
    avatars_dir: str = ""
    container_avatars_dir: str = ""  # where the container sees avatars; "" = <container_characters_dir>/avatars
    # Full command that opens psql on the bot database; SQL is sent on stdin.
    psql_command: list[str] = field(default_factory=list)
    command_timeout_seconds: float = 120.0


@dataclass(frozen=True)
class WebConfig:
    catalog_file: str = "src/data/characters.ts"
    filter_config_file: str = "src/lib/characterConfig.ts"
    locales_file: str = "src/lib/locales.ts"
    messages_dir: str = "src/messages"
    images_dir: str = "public/characters"
    required_locales: list[str] = field(default_factory=lambda: ["en", "tr"])
    typecheck_command: list[str] = field(default_factory=lambda: ["npx", "--no-install", "tsc", "--noEmit"])
    typecheck_timeout_seconds: float = 600.0


@dataclass(frozen=True)
class Config:
    bot_dir: Path
    web_dir: Path
    work_dir: Path
    xavira: XaviraConfig = field(default_factory=XaviraConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    web: WebConfig = field(default_factory=WebConfig)
    source: Path | None = None

    # derived locations ---------------------------------------------------
    @property
    def bot_characters_dir(self) -> Path:
        return self._under_bot(self.telegram.characters_dir, self.bot_dir / "characters")

    @property
    def bot_avatars_dir(self) -> Path:
        return self._under_bot(self.telegram.avatars_dir, self.bot_characters_dir / "avatars")

    def _under_bot(self, configured: str, default: Path) -> Path:
        if not configured:
            return default
        path = Path(configured)
        return path if path.is_absolute() else self.bot_dir / path

    @property
    def web_catalog_path(self) -> Path:
        return self.web_dir / self.web.catalog_file

    @property
    def web_images_dir(self) -> Path:
        return self.web_dir / self.web.images_dir

    @property
    def state_dir(self) -> Path:
        return self.work_dir / "state"

    @property
    def archive_dir(self) -> Path:
        return self.work_dir / "characters"

    @property
    def backup_dir(self) -> Path:
        return self.work_dir / "backups"

    @property
    def log_dir(self) -> Path:
        return self.work_dir / "logs"


def _section(data: dict, name: str, allowed: set[str]) -> dict:
    section = data.get(name, {})
    if not isinstance(section, dict):
        raise ConfigError(f"[{name}] must be a table.")
    unknown = set(section) - allowed
    if unknown:
        raise ConfigError(f"Unknown key(s) in [{name}]: {', '.join(sorted(unknown))}")
    return section


def _str_list(value, where: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ConfigError(f"{where} must be a list of non-empty strings.")
    return list(value)


def parse_config(data: dict, source: Path | None = None) -> Config:
    unknown = set(data) - {"paths", "xavira", "telegram", "web"}
    if unknown:
        raise ConfigError(f"Unknown section(s): {', '.join(sorted(unknown))}")

    paths = _section(data, "paths", {"bot_dir", "web_dir", "work_dir"})
    for key in ("bot_dir", "web_dir", "work_dir"):
        if not isinstance(paths.get(key), str) or not paths[key]:
            raise ConfigError(f"[paths] {key} is required.")

    x = _section(data, "xavira", set(XaviraConfig.__dataclass_fields__))
    xav = XaviraConfig(**{**x, "estimated_cost_credits": dict(x.get("estimated_cost_credits", {}))})
    if not xav.base_url.startswith("https://"):
        raise ConfigError("[xavira] base_url must start with https://")
    for model, cost in xav.estimated_cost_credits.items():
        if isinstance(cost, bool) or not isinstance(cost, (int, float)) or cost < 0:
            raise ConfigError(f"[xavira.estimated_cost_credits] {model} must be a number >= 0.")

    t = _section(data, "telegram", set(TelegramConfig.__dataclass_fields__))
    tg = TelegramConfig(
        container_exec=_str_list(t.get("container_exec", []), "[telegram] container_exec") if t.get("container_exec") else [],
        python=t.get("python", "python"),
        container_characters_dir=t.get("container_characters_dir", ""),
        characters_dir=t.get("characters_dir", ""),
        avatars_dir=t.get("avatars_dir", ""),
        container_avatars_dir=t.get("container_avatars_dir", ""),
        psql_command=_str_list(t["psql_command"], "[telegram] psql_command") if t.get("psql_command") else [],
        command_timeout_seconds=float(t.get("command_timeout_seconds", 120.0)),
    )

    w = _section(data, "web", set(WebConfig.__dataclass_fields__))
    web = WebConfig(**{**w}) if w else WebConfig()
    if not web.required_locales or "en" not in web.required_locales:
        raise ConfigError("[web] required_locales must include 'en'.")

    return Config(
        bot_dir=Path(paths["bot_dir"]),
        web_dir=Path(paths["web_dir"]),
        work_dir=Path(paths["work_dir"]),
        xavira=xav,
        telegram=tg,
        web=web,
        source=source,
    )


def find_config(explicit: str | None = None) -> Path:
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    elif os.environ.get(CONFIG_ENV):
        candidates.append(Path(os.environ[CONFIG_ENV]))
    else:
        candidates += [Path.cwd() / "config.toml", Path(__file__).resolve().parent.parent / "config.toml"]
    for path in candidates:
        if path.is_file():
            return path
    raise ConfigError(
        "config.toml bulunamadı. config.example.toml dosyasını config.toml olarak kopyalayıp doldur "
        f"(ya da --config ver / {CONFIG_ENV} ayarla). Bakılan yerler: " + ", ".join(str(c) for c in candidates)
    )


def load_config(explicit: str | None = None) -> Config:
    path = find_config(explicit)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: invalid TOML: {exc}") from exc
    return parse_config(data, path)
