"""Command line: create, resume, status, set-active, delete, rollback, doctor."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from .config import Config, load_config
from .core import Env
from .create import create_character, resume_character
from .errors import FactoryError, ValidationError
from .inputs import RawInputs, read_file, read_pasted
from .manage import delete, doctor, rollback, set_active, status
from .runner import SubprocessRunner
from .ui import ConsolePrompter, Redactor, RedactingFilter
from .xavira import XaviraClient

log = logging.getLogger("character_factory")
TOOL_DIR = Path(__file__).resolve().parent.parent


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="create_character.py", description="Peligrosa Character Factory")
    p.add_argument("--config", help="config.toml yolu (varsayılan: ./config.toml)")
    sub = p.add_subparsers(dest="command")

    c = sub.add_parser("create", help="yeni karakter oluştur (varsayılan komut)")
    c.add_argument("--telegram", help="telegram.yaml dosyası (verilmezse yapıştırılır)")
    c.add_argument("--xavira", help="xavira.json dosyası")
    c.add_argument("--website", help="website.json dosyası")
    c.add_argument("--retry-failed", action="store_true", help="başarısız (iade edilmiş) avatar üretimini yeniden dene")

    r = sub.add_parser("resume", help="yarım kalan oluşturmayı arşivlenmiş girdilerle sürdür")
    r.add_argument("slug")
    r.add_argument("--retry", action="store_true", help="başarısız avatar üretimini yeniden dene")

    s = sub.add_parser("status", help="karakterin durumunu göster")
    s.add_argument("slug")

    a = sub.add_parser("set-active", help="Telegram ve web'de aktif/pasif yap")
    a.add_argument("slug")
    g = a.add_mutually_exclusive_group(required=True)
    g.add_argument("--on", action="store_true")
    g.add_argument("--off", action="store_true")
    a.add_argument("--only", choices=["telegram", "web"], help="yalnızca bir tarafı değiştir")

    d = sub.add_parser("delete", help="güvenliyse karakteri sil, değilse pasife almayı öner")
    d.add_argument("slug")

    b = sub.add_parser("rollback", help="aracın yazdığı dosyaları geri al")
    b.add_argument("slug")

    sub.add_parser("doctor", help="kurulumu ve yapılandırmayı kontrol et")
    return p


def setup_logging(cfg: Config, redactor: Redactor) -> None:
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(cfg.log_dir / "factory.log", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    handler.addFilter(RedactingFilter(redactor))
    root = logging.getLogger("character_factory")
    root.setLevel(logging.INFO)
    root.handlers[:] = [handler]


def make_client(cfg: Config):
    def factory(api_key: str) -> XaviraClient:
        return XaviraClient(cfg.xavira.base_url, api_key, max_retries=cfg.xavira.max_retries)
    return factory


def main(argv: list[str] | None = None, env: Env | None = None) -> int:
    args = build_parser().parse_args(argv)
    command = args.command or "create"
    try:
        if env is None:
            cfg = load_config(args.config)
            redactor = Redactor()
            env = Env(cfg, ConsolePrompter(redactor), SubprocessRunner(), redactor, make_client(cfg), dotenv=TOOL_DIR / ".env")
            setup_logging(cfg, redactor)
        if command == "create":
            if args.telegram and args.xavira and args.website:
                raw = RawInputs(read_file(args.telegram, "telegram.yaml"), read_file(args.xavira, "xavira.json"), read_file(args.website, "website.json"))
            elif args.telegram or args.xavira or args.website:
                raise FactoryError("Üç dosyayı birden ver (--telegram --xavira --website) ya da hiçbirini verme ve yapıştır.")
            else:
                raw = RawInputs(read_pasted("telegram.yaml"), read_pasted("xavira.json"), read_pasted("website.json"))
            create_character(env, raw, args.retry_failed)
        elif command == "resume":
            resume_character(env, args.slug, args.retry)
        elif command == "status":
            status(env, args.slug)
        elif command == "set-active":
            set_active(env, args.slug, args.on, args.only)
        elif command == "delete":
            delete(env, args.slug)
        elif command == "rollback":
            rollback(env, args.slug)
        elif command == "doctor":
            return doctor(env)
        return 0
    except ValidationError as exc:
        print("Girdi hataları:\n" + str(exc), file=sys.stderr)
        return 1
    except FactoryError as exc:
        print(f"HATA: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nİptal edildi. Aynı komutu tekrar çalıştırmak güvenlidir (durum dosyası korunur).", file=sys.stderr)
        return 130
