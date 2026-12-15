"""Glowform: keeps room effects from the Glowform app playing on Twinkly, WLED and Home Assistant lights,
with the phone closed. Everything stays on the home network."""

from __future__ import annotations

from pathlib import Path

from homeassistant.components import frontend, panel_custom
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant

from .const import DOMAIN, PANEL_URL, STATIC_URL, VERSION
from .http_api import register_views
from .hub import GlowformHub
from .library import ShowLibrary

PLATFORMS = [Platform.SWITCH, Platform.SELECT]

type GlowformConfigEntry = ConfigEntry[GlowformHub]


async def async_setup_entry(hass: HomeAssistant, entry: GlowformConfigEntry) -> bool:
    library = ShowLibrary(Path(hass.config.path(".storage", "glowform")))
    hub = GlowformHub(hass, library)
    await hub.async_start()
    entry.runtime_data = hub
    hass.data[DOMAIN] = hub

    async def _on_stop(_: Event) -> None:
        await hub.async_stop()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_stop))

    if not hass.data.get(f"{DOMAIN}_http"):
        register_views(hass)
        await hass.http.async_register_static_paths(
            [StaticPathConfig(STATIC_URL, str(Path(__file__).parent / "frontend"), cache_headers=False)]
        )
        hass.data[f"{DOMAIN}_http"] = True

    await panel_custom.async_register_panel(
        hass,
        frontend_url_path=PANEL_URL,
        webcomponent_name="glowform-panel",
        sidebar_title="Glowform",
        sidebar_icon="mdi:string-lights",
        module_url=f"{STATIC_URL}/glowform-panel.js?v={VERSION}",
        require_admin=False,
        config={},
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: GlowformConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        frontend.async_remove_panel(hass, PANEL_URL, warn_if_unknown=False)
        await entry.runtime_data.async_stop()
        hass.data.pop(DOMAIN, None)
    return unloaded
