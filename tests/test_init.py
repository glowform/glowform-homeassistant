"""The integration in Home Assistant: add it, save a show through the API, entities, panel, unload."""

import base64

import pytest

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.glowform.const import DOMAIN

from .test_engine import FakeBackend


def lamp_show(effect="Rainbow", room="Living Room"):
    colours = bytes([255, 0, 0, 200, 0, 0, 255, 200])
    # Like the app: the effect's title as "name", its id as "effect".
    return {"name": effect, "effect": effect.lower().replace(" ", "_"), "room": room, "fps": 20, "frames": 2,
            "lights": [{"kind": "ha_light", "name": "Lamp", "entity_id": "light.lamp", "data": base64.b64encode(colours).decode()}]}


@pytest.fixture(autouse=True)
def own_config_dir(hass: HomeAssistant, tmp_path):
    """Shows are saved under the config folder: give each test its own."""
    hass.config.config_dir = str(tmp_path)


async def setup(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, title="Glowform", data={})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_config_flow_adds_one(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    again = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert again["type"] is FlowResultType.ABORT


async def test_app_saves_and_plays_a_show(hass: HomeAssistant, hass_client):
    calls = []
    hass.services.async_register("light", "turn_on", lambda call: calls.append(call.data))
    hass.services.async_register("light", "turn_off", lambda call: calls.append(call.data))
    entry = await setup(hass)
    client = await hass_client()

    resp = await client.get("/api/glowform/status")
    assert resp.status == 200
    body = await resp.json()
    assert body["playing"] is False and body["shows"] == []

    resp = await client.post("/api/glowform/show", json=lamp_show())
    assert resp.status == 200, await resp.text()
    body = await resp.json()
    assert body["playing"] is True and body["effect"] == "Rainbow" and len(body["shows"]) == 1
    await hass.async_block_till_done()

    assert hass.states.get("switch.glowform_show").state == "on"
    select = hass.states.get("select.glowform_saved_show")
    assert select.state == "Rainbow · Living Room"

    # A second effect, saved without playing, shows up in the picker; picking it plays it.
    resp = await client.post("/api/glowform/show", json={**lamp_show("Candle"), "play": False})
    assert resp.status == 200
    await hass.async_block_till_done()
    select = hass.states.get("select.glowform_saved_show")
    assert "Candle · Living Room" in select.attributes["options"]
    await hass.services.async_call("select", "select_option",
                                   {"entity_id": "select.glowform_saved_show", "option": "Candle · Living Room"}, blocking=True)
    assert (await (await client.get("/api/glowform/status")).json())["effect"] == "Candle"

    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.glowform_show"}, blocking=True)
    switch = hass.states.get("switch.glowform_show")
    assert switch.state == "off"
    # What stopped it is kept in the switch's history (#317).
    assert switch.attributes["stopped_by"].startswith("Glowform Show switch")
    assert switch.attributes["stopped_at"]

    # Saving the same room and effect again replaces it rather than adding another.
    await client.post("/api/glowform/show", json={**lamp_show("Candle"), "play": False})
    assert len((await (await client.get("/api/glowform/status")).json())["shows"]) == 2

    resp = await client.post("/api/glowform/show", json={"frames": 2, "lights": []})
    assert resp.status == 400

    assert await hass.config_entries.async_unload(entry.entry_id)
    resp = await client.get("/api/glowform/status")
    assert resp.status == 503


async def test_only_admins_change_saved_shows(hass: HomeAssistant, hass_client, hass_admin_user):
    await setup(hass)
    hass_admin_user.groups = []  # now an ordinary user
    client = await hass_client()
    resp = await client.post("/api/glowform/show", json=lamp_show())
    assert resp.status == 403
    assert (await client.get("/api/glowform/status")).status == 200


def test_show_ids_keep_rooms_apart():
    from custom_components.glowform.library import show_id
    a = show_id({"room": "リビング", "effect": "rainbow"})
    b = show_id({"room": "寝室", "effect": "rainbow"})
    assert a != b and a.startswith("rainbow-")
    assert show_id({"room": "Living Room", "effect": "rainbow"}) == show_id({"room": "Living Room", "effect": "rainbow"})


async def test_needs_a_home_assistant_login(hass: HomeAssistant, aiohttp_client, hass_client_no_auth):
    await setup(hass)
    client = await hass_client_no_auth()
    resp = await client.get("/api/glowform/status")
    assert resp.status == 401


async def test_panel_is_in_the_sidebar(hass: HomeAssistant):
    await setup(hass)
    assert "glowform" in hass.data["frontend_panels"]


async def test_a_stop_says_who_and_why(hass: HomeAssistant, hass_client):
    """A show that ends while nobody watches can be traced: the app or panel says why, the hub keeps it (#317)."""
    hass.services.async_register("light", "turn_on", lambda call: None)
    hass.services.async_register("light", "turn_off", lambda call: None)
    entry = await setup(hass)
    client = await hass_client()
    await client.post("/api/glowform/show", json=lamp_show("Snow Drift"))

    resp = await client.post("/api/glowform/stop", json={"from": "Glowform app", "reason": "Scanning a light"})
    body = await resp.json()
    assert body["playing"] is False
    stop = body["last_stop"]
    assert stop["by"].startswith("Glowform app") and stop["reason"] == "Scanning a light"
    assert stop["show"] == "Snow Drift · Living Room" and stop["at"]
    switch = hass.states.get("switch.glowform_show")
    assert switch.attributes["stop_reason"] == "Scanning a light"

    # Control characters never reach the log or the record.
    await client.post("/api/glowform/play", json={})
    resp = await client.post("/api/glowform/stop", json={"from": "Glowform app", "reason": "Scanning\nfake line"})
    assert (await resp.json())["last_stop"]["reason"] == "Scanning fake line"
    await client.post("/api/glowform/play", json={})
    await hass.async_block_till_done()
    assert hass.states.get("switch.glowform_show").attributes["stop_reason"] is None  # playing: no stop shown
    await client.post("/api/glowform/stop", json={"from": "Glowform app", "reason": "Scanning a light"})

    # Stopping again when nothing plays leaves the record alone; older apps send an empty body.
    resp = await client.post("/api/glowform/stop", data=b"")
    assert (await resp.json())["last_stop"]["reason"] == "Scanning a light"

    # It survives a restart of the integration.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    body = await (await client.get("/api/glowform/status")).json()
    assert body["last_stop"]["reason"] == "Scanning a light"


async def test_a_music_show_follows_music_assistant(hass: HomeAssistant, hass_client, monkeypatch):
    """Saved like any show; it listens to Music Assistant and says so in the status (#354)."""
    from custom_components.glowform import hub as hub_module

    from .test_music import FakeFeed, music_show

    feed = FakeFeed()

    async def no_install(self):
        return None

    monkeypatch.setattr(hub_module.HassBackend, "ensure_sendspin", no_install)
    monkeypatch.setattr(hub_module.HassBackend, "music_feed", lambda self: feed)
    await setup(hass)
    client = await hass_client()
    show = music_show(name="Party", effect="music_party", room="Lounge", sendspin_url="ws://192.168.0.7:8927/sendspin")
    resp = await client.post("/api/glowform/show", json=show)
    assert resp.status == 200, await resp.text()
    body = await resp.json()
    assert body["playing"] is True and feed.started == 1
    assert body["music"]["following"] is False
    assert body["shows"][0]["music"] is True
    assert hass.data[DOMAIN].backend.sendspin_url == "ws://192.168.0.7:8927/sendspin"
    resp = await client.post("/api/glowform/stop", json={"from": "test"})
    assert (await resp.json())["music"] is None and feed.stopped == 1


async def test_sendspin_servers_to_try(hass: HomeAssistant, monkeypatch):
    from custom_components.glowform import hub as hub_module

    async def found(hass, wait=2.0):
        return ["ws://192.168.0.107:8927/sendspin"]

    monkeypatch.setattr(hub_module, "_discover_sendspin", found)
    await setup(hass)
    backend = hass.data[DOMAIN].backend
    assert await backend.find_sendspin_servers() == ["ws://192.168.0.107:8927/sendspin", "ws://127.0.0.1:8927/sendspin"]
    backend.sendspin_url = "ws://10.0.0.2:8927/sendspin"
    assert (await backend.find_sendspin_servers())[0] == "ws://10.0.0.2:8927/sendspin"
