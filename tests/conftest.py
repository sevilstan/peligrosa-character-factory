"""Test doubles: fake Xavira API, fake docker/psql runner, scripted prompter, temp project trees."""

from __future__ import annotations

import io
import json
import re
import shutil
import sys
from pathlib import Path

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from character_factory.config import Config, TelegramConfig, WebConfig, XaviraConfig  # noqa: E402
from character_factory.core import Env  # noqa: E402
from character_factory.inputs import RawInputs  # noqa: E402
from character_factory.runner import CommandResult  # noqa: E402
from character_factory.ui import Redactor  # noqa: E402
from character_factory.xavira import Response, XaviraClient  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"
EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
API_KEY = "xv_test_SECRET_KEY_123456"
CONTAINER_DIR = "/app/characters"


def make_image(fmt: str = "PNG", size=(300, 400)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (120, 80, 160)).save(buf, fmt)
    return buf.getvalue()


# ------------------------------------------------------------------ fake API
class FakeXavira:
    """Behaves like api.xavira.ai for the three calls the tool uses. Counts every call."""

    def __init__(self, image: bytes | None = None):
        self.image = image if image is not None else make_image()
        self.calls: list[tuple[str, str]] = []
        self.posts: list[dict] = []
        self.idem_keys: list[str] = []
        self.auth_headers: list[str] = []
        self.pending_polls = 1
        self.balance = 100.0
        self.cost = 1.0
        self.fail_generation = False
        self.post_error: tuple[int, str] | None = None
        self.post_responses: list[Response] = []  # consumed first (to simulate 429/502)
        self.created: dict[str, dict] = {}  # idempotency key -> response data
        self._polls = 0

    def __call__(self, method, url, headers, body, timeout) -> Response:
        path = url.split("api.xavira.ai", 1)[-1] if "api.xavira.ai" in url else url
        self.calls.append((method, path))
        if "authorization" in {k.lower() for k in headers}:
            self.auth_headers.append(headers.get("Authorization", ""))
        if path == "/v1/account":
            return _json(200, {"credits_remaining": self.balance})
        if method == "POST" and path == "/v1/characters":
            if self.post_responses:
                return self.post_responses.pop(0)
            if self.post_error:
                status, code = self.post_error
                return _json(status, {"error": {"code": code, "message": "nope", "request_id": "req1"}})
            payload = json.loads(body)
            key = headers["Idempotency-Key"]
            self.idem_keys.append(key)
            if key in self.created:  # replay: same answer, no new charge
                return _json(202, self.created[key])
            self.posts.append(payload)
            self.balance -= self.cost
            data = {"character_id": f"char-{len(self.created) + 1}-aaaaaaaa", "generation_id": f"gen-{len(self.created) + 1}",
                    "status": "pending", "avatar_url": None, "cost_credits": self.cost, "credits_remaining": self.balance}
            self.created[key] = data
            return _json(202, data)
        if method == "GET" and path.startswith("/v1/generations/"):
            self._polls += 1
            if self.fail_generation:
                return _json(200, {"generation_id": "g", "status": "failed", "error_message": "gpu died"})
            if self._polls <= self.pending_polls:
                return _json(200, {"generation_id": "g", "status": "pending"})
            return _json(200, {"generation_id": "g", "status": "completed", "output_url": "https://cdn.example/avatar.png", "credits_remaining": self.balance})
        if url == "https://cdn.example/avatar.png":
            return Response(200, {"content-type": "image/png"}, self.image)
        return _json(404, {"error": {"code": "not_found", "message": "x"}})


def _json(status: int, data: dict) -> Response:
    return Response(status, {}, json.dumps(data).encode())


# --------------------------------------------------------------- fake docker
class FakeRunner:
    """Pretends to be docker + psql + tsc. Holds a tiny in-memory 'characters' database.

    The bot container either mounts characters/ (mounted=True: it sees the host files at once) or has them
    COPYed into its image (mounted=False: it sees only what was there at the last rebuild())."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.commands: list[list[str]] = []
        self.rows: dict[str, dict] = {}  # slug -> {id, is_active, sort_order, hash}
        self.refs: dict[str, dict[str, int]] = {}  # slug -> {"table.col": count}
        self.fk_columns = [("conversation_participants", "character_id"), ("messages", "sender_character_id"),
                           ("character_memories", "character_id"), ("image_generations", "character_id")]
        self.mounted = True
        self.image_files: dict[str, bytes] = {"old.yaml": b"name: old\n"}  # what a baked image contains
        self.sync_runs = 0
        self.typecheck_result = CommandResult(0, "", "")
        self.db_down = False
        self.deleted: list[str] = []
        self.sync_fail: dict[str, str] = {}
        self.sync_flips_active = False  # simulate a (hypothetical) buggy sync that changes is_active
        self.updates: list[str] = []  # every UPDATE statement seen

    # what the bot container can read ---------------------------------------
    def _visible(self) -> dict[str, bytes]:
        if self.mounted:
            root = self.cfg.bot_characters_dir
            return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}
        return dict(self.image_files)

    def rebuild(self) -> None:
        """Bake the current host files into the image (what 'docker compose build' would do)."""
        root = self.cfg.bot_characters_dir
        self.image_files = {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    def restart_bot(self) -> None:
        """The bot syncs characters at startup (sync_characters_on_start)."""
        self._sync()

    def run(self, cmd, input=None, cwd=None, timeout=120.0) -> CommandResult:
        self.commands.append(list(cmd))
        if cmd == self.cfg.web.typecheck_command:
            return self.typecheck_result
        if "psql" in cmd:
            return self._psql(cmd, input or "")
        prefix = self.cfg.telegram.container_exec
        args = cmd[len(prefix):] if cmd[: len(prefix)] == prefix else cmd
        if args[:3] == ["python", "-m", "scripts.sync_characters"]:
            return self._sync()
        if args[:2] == ["test", "-f"]:
            rel = args[2].removeprefix(CONTAINER_DIR + "/")
            if self.cfg.telegram.container_avatars_dir and args[2].startswith(self.cfg.telegram.container_avatars_dir):
                rel = "avatars/" + args[2].removeprefix(self.cfg.telegram.container_avatars_dir + "/")
            return CommandResult(0 if rel in self._visible() else 1)
        if args[:2] == ["ls", "-1"]:
            names = sorted(k for k in self._visible() if "/" not in k and k.endswith(".yaml"))
            return CommandResult(0, "\n".join(names) + "\n")
        if args == ["cat", "/proc/self/mountinfo"]:
            extra = f"60 30 0:50 / {CONTAINER_DIR} rw - ext4 /dev/sda1 rw\n" if self.mounted else ""
            return CommandResult(0, "29 1 0:26 / / rw - overlay overlay rw\n" + extra + "31 29 0:27 / /proc rw - proc proc rw\n")
        if args == ["true"]:
            return CommandResult(0)
        return CommandResult(127, "", f"unknown command {cmd}")

    def _sync(self) -> CommandResult:
        self.sync_runs += 1
        created, updated, unchanged = [], [], []
        visible = self._visible()
        for rel in sorted(k for k in visible if "/" not in k and k.endswith(".yaml")):
            slug = rel.removesuffix(".yaml")
            if slug in self.sync_fail or slug == "old":
                continue
            digest = hash(visible[rel])
            row = self.rows.get(slug)
            if row is None:
                self.rows[slug] = {"id": f"uuid-{slug}", "is_active": True, "sort_order": len(self.rows), "hash": digest}
                created.append(slug)
            elif row["hash"] != digest:
                row["hash"] = digest  # text fields refreshed; is_active is the operator's decision and is kept
                if self.sync_flips_active:
                    row["is_active"] = True
                updated.append(slug)
            else:
                unchanged.append(slug)
        out = (f"created:   {', '.join(created) or '-'}\nupdated:   {', '.join(updated) or '-'}\n"
               f"unchanged: {', '.join(unchanged) or '-'}\n")
        err = "".join(f"FAILED {s}: {r}\n" for s, r in self.sync_fail.items())
        return CommandResult(1 if err else 0, out, err)

    def _psql(self, cmd, sql: str) -> CommandResult:
        if self.db_down:
            return CommandResult(2, "", "connection refused")
        slug = next((c.removeprefix("slug=") for c in cmd if c.startswith("slug=")), "")
        row = self.rows.get(slug)
        if "SELECT 1" in sql:
            return CommandResult(0, "1\n")
        if "pg_constraint" in sql:
            return CommandResult(0, "".join(f"{t}|{c}\n" for t, c in self.fk_columns))
        if "count(*)" in sql:
            refs = self.refs.get(slug, {})
            return CommandResult(0, "".join(f"{t}.{c}|{refs.get(f'{t}.{c}', 0)}\n" for t, c in self.fk_columns))
        if sql.startswith("SELECT id::text"):
            return CommandResult(0, f"{row['id']}|{str(row['is_active']).lower()}|{row['sort_order']}\n" if row else "")
        if sql.startswith("UPDATE characters SET is_active"):
            self.updates.append(sql)
            if not row:
                return CommandResult(0, "")
            row["is_active"] = "true" in sql.split("WHERE")[0]
            return CommandResult(0, f"{str(row['is_active']).lower()}\n")
        if sql.startswith("SELECT row_to_json"):
            return CommandResult(0, json.dumps({"slug": slug, **row}) + "\n" if row else "")
        if sql.startswith("DELETE FROM characters"):
            if not row:
                return CommandResult(0, "")
            if any(self.refs.get(slug, {}).values()):
                return CommandResult(3, "", "violates foreign key constraint")
            del self.rows[slug]
            self.deleted.append(slug)
            return CommandResult(0, f"{row['id']}\n")
        return CommandResult(1, "", f"unexpected sql: {sql[:60]}")


# ------------------------------------------------------------------ prompter
class ScriptedPrompter:
    """Answers confirmations from a rule: yes to everything, or yes except for chosen questions."""

    def __init__(self, yes: bool = True, decline: tuple[str, ...] = (), secret: str = API_KEY):
        self.yes, self.decline, self.secret_value = yes, decline, secret
        self.said: list[str] = []
        self.asked: list[str] = []
        self.typed: list[tuple[str, str]] = []
        self.typed_answer: str | None = None  # None = type the expected word

    def say(self, text: str = "") -> None:
        self.said.append(text)

    def confirm(self, question: str) -> bool:
        self.asked.append(question)
        return self.yes and not any(d.lower() in question.lower() for d in self.decline)

    def confirm_typed(self, question: str, expected: str) -> bool:
        self.typed.append((question, expected))
        return self.yes and (self.typed_answer or expected) == expected

    def secret(self, prompt: str) -> str:
        return self.secret_value

    @property
    def output(self) -> str:
        return "\n".join(self.said)


# ---------------------------------------------------------------- fixtures
@pytest.fixture
def tree(tmp_path) -> Path:
    """A throwaway copy of a bot repo and a web repo (real files from both projects)."""
    bot = tmp_path / "bot"
    shutil.copytree(FIX / "bot", bot)
    (bot / "characters" / "avatars").mkdir(exist_ok=True)
    web = tmp_path / "web"
    shutil.copytree(FIX / "web_head", web)
    (web / "public" / "characters").mkdir(parents=True)
    (web / "node_modules").mkdir()
    (tmp_path / "work").mkdir()
    return tmp_path


def make_config(root: Path, **overrides) -> Config:
    tg = TelegramConfig(
        container_exec=["fakedocker", "exec", "bot"], python="python", container_characters_dir=CONTAINER_DIR,
        psql_command=["fakedocker", "exec", "db", "psql", "-U", "u"],
    )
    cfg = Config(
        bot_dir=root / "bot", web_dir=root / "web", work_dir=root / "work",
        xavira=XaviraConfig(poll_interval_seconds=0, timeout_seconds=30, estimated_cost_credits={"realistic-sharp-v1": 1}),
        telegram=tg, web=WebConfig(typecheck_command=["fake-tsc"]),
    )
    return Config(**{**cfg.__dict__, **overrides}) if overrides else cfg


@pytest.fixture
def cfg(tree) -> Config:
    return make_config(tree)


@pytest.fixture
def api() -> FakeXavira:
    return FakeXavira()


@pytest.fixture
def runner(cfg) -> FakeRunner:
    return FakeRunner(cfg)


@pytest.fixture
def prompter() -> ScriptedPrompter:
    return ScriptedPrompter()


@pytest.fixture
def env(cfg, api, runner, prompter, tmp_path) -> Env:
    redactor = Redactor()
    sleeps: list[float] = []
    e = Env(
        cfg, prompter, runner, redactor,
        lambda key: XaviraClient(cfg.xavira.base_url, key, transport=api, sleep=sleeps.append, max_retries=3),
        dotenv=None, environ={},
    )
    e.sleeps = sleeps  # type: ignore[attr-defined]
    return e


@pytest.fixture
def raw() -> RawInputs:
    return RawInputs(
        (EXAMPLES / "telegram.yaml.example").read_text(encoding="utf-8"),
        (EXAMPLES / "xavira.json.example").read_text(encoding="utf-8"),
        (EXAMPLES / "website.json.example").read_text(encoding="utf-8"),
    )


def snapshot(root: Path) -> dict[str, bytes]:
    """Every file under root (except the tool's own work dir) → bytes. For 'nothing changed' asserts."""
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file() and "work" not in p.relative_to(root).parts}
