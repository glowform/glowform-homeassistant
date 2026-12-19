"""Saved shows, kept as files in Home Assistant's config folder (blocking: call through the executor)."""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

from .const import MAX_SHOWS


def show_id(show: dict[str, Any]) -> str:
    """Same room and effect → same id, so saving an effect again replaces it. The short hash keeps
    rooms apart whose names have no letters the slug keeps (リビング and 寝室)."""
    key = f"{show.get('room') or 'room'}-{show.get('effect') or show.get('name') or 'show'}"
    slug = re.sub(r"[^a-z0-9]+", "-", key.lower()).strip("-")[:48].strip("-")
    digest = hashlib.sha1(key.encode()).hexdigest()[:6]
    return f"{slug}-{digest}" if slug else f"show-{digest}"


def display_name(meta: dict[str, Any]) -> str:
    effect = meta.get("effect") or meta.get("name") or "Show"
    room = meta.get("room")
    return f"{effect} · {room}" if room else str(effect)


class ShowLibrary:
    def __init__(self, directory: Path):
        self.dir = directory
        self.shows_dir = directory / "shows"
        self.state_path = directory / "state.json"

    def ensure(self) -> None:
        self.shows_dir.mkdir(parents=True, exist_ok=True)

    # State: which show is current and whether it was playing (so it resumes after a restart).
    def load_state(self) -> dict[str, Any]:
        try:
            state = json.loads(self.state_path.read_text())
            return state if isinstance(state, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_state(self, current: str | None, playing: bool, last_stop: dict[str, Any] | None = None) -> None:
        self.ensure()
        self.state_path.write_text(json.dumps({"current": current, "playing": playing, "last_stop": last_stop}))

    def save(self, show: dict[str, Any], keep: str | None = None) -> str:
        """Stores a show and returns its id. Drops the oldest shows past `MAX_SHOWS` (never `keep`)."""
        self.ensure()
        sid = show_id(show)
        stored = dict(show)
        stored["id"] = sid
        stored["saved_at"] = time.time()
        stored.pop("play", None)
        (self.shows_dir / f"{sid}.json").write_text(json.dumps(stored))
        metas = self.list()
        for meta in metas[MAX_SHOWS:]:
            if meta["id"] not in (sid, keep):
                self.delete(meta["id"])
        return sid

    def load(self, sid: str) -> dict[str, Any] | None:
        if not re.fullmatch(r"[a-z0-9-]{1,64}", sid or ""):
            return None
        try:
            return json.loads((self.shows_dir / f"{sid}.json").read_text())
        except (OSError, ValueError):
            return None

    def delete(self, sid: str) -> bool:
        if not re.fullmatch(r"[a-z0-9-]{1,64}", sid or ""):
            return False
        try:
            (self.shows_dir / f"{sid}.json").unlink()
            return True
        except OSError:
            return False

    def list(self) -> list[dict[str, Any]]:
        """Saved shows, newest first, without their light data."""
        out = []
        if not self.shows_dir.exists():
            return out
        for path in self.shows_dir.glob("*.json"):
            try:
                show = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            meta = {
                "id": show.get("id") or path.stem,
                "name": show.get("name"),
                # The app sends the effect's title as "name" and its id as "effect": show the title.
                "effect": show.get("name") or show.get("effect"),
                "effect_id": show.get("effect"),
                "room": show.get("room"),
                "saved_at": show.get("saved_at", 0),
                "lights": [l.get("name") or "Light" for l in show.get("lights") or []],
                # A music show follows Music Assistant (#354) rather than playing a loop.
                "music": show.get("kind") == "music",
            }
            meta["title"] = display_name(meta)
            out.append(meta)
        out.sort(key=lambda m: m["saved_at"], reverse=True)
        return out
