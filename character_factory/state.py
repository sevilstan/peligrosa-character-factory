"""Per-character progress file. This is what makes an interrupted run safe to repeat:
the Xavira character id is saved the moment we get it, so a second run never pays again.

The file never contains the API key.
"""

from __future__ import annotations

import json
from pathlib import Path

from .config import Config
from .errors import FactoryError
from .fsutil import atomic_write_text, timestamp

STEPS = ("validated", "xavira_requested", "xavira_completed", "image_saved", "files_written", "db_synced", "completed")


class State:
    def __init__(self, path: Path, data: dict):
        self.path = path
        self.data = data

    # ------------------------------------------------------------- access
    @property
    def slug(self) -> str:
        return self.data["slug"]

    @property
    def xavira(self) -> dict:
        return self.data.setdefault("xavira", {})

    @property
    def image(self) -> dict:
        return self.data.setdefault("image", {})

    @property
    def written(self) -> list[dict]:
        return self.data.setdefault("files", [])

    def done(self, step: str) -> bool:
        return bool(self.data.setdefault("steps", {}).get(step))

    def mark(self, step: str, **info) -> None:
        self.data.setdefault("steps", {})[step] = {"at": timestamp(), **info}
        self.save()

    def unmark(self, *steps: str) -> None:
        for step in steps:
            self.data.setdefault("steps", {}).pop(step, None)
        self.save()

    def record_file(self, path: Path, sha: str | None, backup: Path | None, existed: bool, kind: str) -> None:
        for item in self.written:
            if item["path"] == str(path):
                item.update(sha256=sha, backup=str(backup) if backup else item.get("backup"), kind=kind)
                self.save()
                return
        self.written.append({"path": str(path), "sha256": sha, "backup": str(backup) if backup else None, "existed": existed, "kind": kind})
        self.save()

    def owned_paths(self) -> frozenset[str]:
        owned = {item["path"] for item in self.written}
        if any(item.get("kind") == "web_catalog" for item in self.written):
            owned.add("catalog")
        return frozenset(owned)

    def save(self) -> None:
        atomic_write_text(self.path, json.dumps(self.data, indent=2, ensure_ascii=False, sort_keys=True) + "\n")


class StateStore:
    def __init__(self, cfg: Config):
        self._dir = cfg.state_dir

    def path(self, slug: str) -> Path:
        return self._dir / f"{slug}.json"

    def load(self, slug: str) -> State | None:
        path = self.path(slug)
        if not path.is_file():
            return None
        try:
            return State(path, json.loads(path.read_text(encoding="utf-8")))
        except ValueError as exc:
            raise FactoryError(f"Durum dosyası bozuk: {path} ({exc}). Elle düzeltmeden devam etme; Xavira karakteri oluşmuş olabilir.") from exc

    def create(self, slug: str, **extra) -> State:
        state = State(self.path(slug), {"slug": slug, "created_at": timestamp(), "steps": {}, **extra})
        state.save()
        return state

    def all_slugs(self) -> list[str]:
        return sorted(p.stem for p in self._dir.glob("*.json")) if self._dir.is_dir() else []
