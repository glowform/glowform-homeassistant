"""Glowform show picker: choosing a saved show plays it."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import GlowformConfigEntry
from .entity import GlowformEntity


async def async_setup_entry(hass: HomeAssistant, entry: GlowformConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([GlowformShowSelect(entry.runtime_data, entry.entry_id, "show_select")])


class GlowformShowSelect(GlowformEntity, SelectEntity):
    _attr_translation_key = "show_select"
    _attr_icon = "mdi:playlist-star"

    def _titles(self) -> list[tuple[str, str]]:
        """(id, title) for every saved show, titles made unique."""
        seen: dict[str, int] = {}
        out = []
        for s in self.hub.shows:
            title = s["title"]
            n = seen.get(title, 0)
            seen[title] = n + 1
            out.append((s["id"], title if n == 0 else f"{title} ({n + 1})"))
        return out

    @property
    def options(self) -> list[str]:
        return [t for _, t in self._titles()]

    @property
    def current_option(self) -> str | None:
        return next((t for sid, t in self._titles() if sid == self.hub.current), None)

    async def async_select_option(self, option: str) -> None:
        sid = next((sid for sid, t in self._titles() if t == option), None)
        if sid is None:
            raise HomeAssistantError(f"No saved show called {option}")
        try:
            await self.hub.play(sid)
        except ValueError as exc:
            raise HomeAssistantError(str(exc)) from exc
