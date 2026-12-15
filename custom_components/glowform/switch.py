"""Glowform show switch: on while a room effect is playing."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import GlowformConfigEntry
from .entity import GlowformEntity


async def async_setup_entry(hass: HomeAssistant, entry: GlowformConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([GlowformShowSwitch(entry.runtime_data, entry.entry_id, "show")])


class GlowformShowSwitch(GlowformEntity, SwitchEntity):
    _attr_translation_key = "show"
    _attr_icon = "mdi:string-lights"

    @property
    def is_on(self) -> bool:
        return self.hub.player.playing

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        s = self.hub.status()
        stop = (s["last_stop"] or {}) if not s["playing"] else {}
        return {
            "show": s["title"],
            "room": s["room"],
            "lights": [l["name"] for l in s["lights"]],
            "problems": [l["problem"] for l in s["lights"] if l.get("problem") and l.get("ok") is False],
            # Recorded in Home Assistant's history with each change, so an "off" says what stopped it.
            "stopped_at": stop.get("at"),
            "stopped_by": stop.get("by"),
            "stop_reason": stop.get("reason"),
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        try:
            await self.hub.play()
        except ValueError as exc:
            raise HomeAssistantError(str(exc)) from exc

    async def async_turn_off(self, **kwargs: Any) -> None:
        by = "Glowform Show switch"
        user_id = self._context.user_id if self._context else None
        user = await self.hass.auth.async_get_user(user_id) if user_id else None
        if user is not None and user.name:
            by += f" ({user.name})"
        elif self._context and self._context.parent_id:
            by += " (an automation or script)"
        await self.hub.stop(by=by)
