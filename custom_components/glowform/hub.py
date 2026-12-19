"""The Glowform hub inside Home Assistant: saved shows, the player, and what entities and the panel see."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
from pathlib import Path
from typing import Any

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from .const import LAMP_UPDATES_PER_SECOND, SENDSPIN_REQUIREMENT, SIGNAL_UPDATE, VERSION
from .engine import HttpStatusError, Player, build_lights, is_music_show
from .library import ShowLibrary, display_name
from .sendspin_feed import SendspinFeed

_LOGGER = logging.getLogger(__name__)


class _UDP(asyncio.DatagramProtocol):
    pass


class HassBackend:
    """What the engine needs from the outside world, done through Home Assistant."""

    def __init__(self, hass: HomeAssistant, storage_dir: Path):
        self.hass = hass
        self.session = async_get_clientsession(hass)
        self.transport: asyncio.DatagramTransport | None = None
        self.storage_dir = storage_dir
        self.feed: SendspinFeed | None = None
        # The Music Assistant address the last music show asked for, if it gave one.
        self.sendspin_url: str | None = None

    async def ensure_open(self) -> None:
        """Opens the UDP socket the first time a show with strands plays."""
        if self.transport is not None:
            return
        loop = asyncio.get_running_loop()
        self.transport, _ = await loop.create_datagram_endpoint(_UDP, family=socket.AF_INET)

    def close(self) -> None:
        if self.transport is not None:
            self.transport.close()
            self.transport = None

    async def http_json(self, url: str, payload: Any = None, token: str | None = None) -> Any:
        headers = {"X-Auth-Token": token} if token else {}
        timeout = aiohttp.ClientTimeout(total=3)
        method = "POST" if payload is not None else "GET"
        async with self.session.request(method, url, json=payload, headers=headers, timeout=timeout) as resp:
            if resp.status >= 400:
                raise HttpStatusError(resp.status)
            text = await resp.text()
        return json.loads(text or "{}")

    async def resolve(self, host: str) -> str:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, family=socket.AF_INET)
        return infos[0][4][0]

    def send_udp(self, ip: str, port: int, packets: list[bytes]) -> None:
        if self.transport is None:
            raise OSError("not open")
        for packet in packets:
            self.transport.sendto(packet, (ip, port))

    async def call_light(self, service: str, body: dict[str, Any]) -> None:
        await self.hass.services.async_call("light", service, body, blocking=False)

    # ------------------------------------------------------------------ Music Assistant (#354)

    async def ensure_sendspin(self) -> None:
        """Installs the Sendspin library the first time a music show plays (not when Glowform loads, so a
        Home Assistant that can't run it still plays every other show)."""
        try:
            import aiosendspin  # noqa: F401
            return
        except ImportError:
            pass
        from homeassistant.requirements import RequirementsNotFound, async_process_requirements

        try:
            await async_process_requirements(self.hass, "glowform", [SENDSPIN_REQUIREMENT])
        except RequirementsNotFound as exc:
            raise ValueError(
                "Glowform couldn't install what it needs to listen to Music Assistant "
                f"({SENDSPIN_REQUIREMENT}). Updating Home Assistant usually fixes this."
            ) from exc

    def music_feed(self) -> SendspinFeed:
        if self.feed is None:
            self.feed = SendspinFeed(self.storage_dir, self.find_sendspin_servers, VERSION, self.session)
        return self.feed

    async def find_sendspin_servers(self) -> list[str]:
        """Music Assistant's Sendspin servers to try, best first: the address the show gave, the ones found
        on the network, then Music Assistant running on this machine (the Music Assistant app)."""
        urls: list[str] = []
        if self.sendspin_url:
            urls.append(self.sendspin_url)
        try:
            urls += await _discover_sendspin(self.hass)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Sendspin discovery failed: %s", exc)
        urls.append("ws://127.0.0.1:8927/sendspin")
        return list(dict.fromkeys(urls))


async def _discover_sendspin(hass: HomeAssistant, wait: float = 2.0) -> list[str]:
    """Sendspin servers announcing themselves over mDNS (`_sendspin-server._tcp`)."""
    from homeassistant.components import zeroconf as ha_zeroconf
    from zeroconf import ServiceStateChange
    from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo

    service = "_sendspin-server._tcp.local."
    aiozc = await ha_zeroconf.async_get_async_instance(hass)
    names: list[str] = []

    def on_change(zeroconf, service_type, name, state_change):  # noqa: ANN001
        if state_change is ServiceStateChange.Added and name not in names:
            names.append(name)

    browser = AsyncServiceBrowser(aiozc.zeroconf, service, handlers=[on_change])
    try:
        await asyncio.sleep(wait)
    finally:
        await browser.async_cancel()
    urls = []
    for name in names:
        info = AsyncServiceInfo(service, name)
        if not await info.async_request(aiozc.zeroconf, 2000):
            continue
        path = (info.properties or {}).get(b"path", b"/sendspin").decode(errors="ignore") or "/sendspin"
        for address in info.parsed_addresses():
            if ":" in address:
                continue
            urls.append(f"ws://{address}:{info.port}{path if path.startswith('/') else '/' + path}")
    return urls


class GlowformHub:
    def __init__(self, hass: HomeAssistant, library: ShowLibrary):
        self.hass = hass
        self.library = library
        self.backend = HassBackend(hass, library.dir)
        self.player = Player(self.backend, LAMP_UPDATES_PER_SECOND)
        self.shows: list[dict[str, Any]] = []
        self.current: str | None = None
        # The last time a playing show was stopped, by what and why (#317): a show that ends overnight
        # can then be explained, from the panel, the app, or the switch's history in Home Assistant.
        self.last_stop: dict[str, Any] | None = None

    async def async_start(self) -> None:
        await self.hass.async_add_executor_job(self.library.ensure)
        self.shows = await self.hass.async_add_executor_job(self.library.list)
        state = await self.hass.async_add_executor_job(self.library.load_state)
        self.last_stop = state.get("last_stop") if isinstance(state.get("last_stop"), dict) else None
        self.current = state.get("current") if any(s["id"] == state.get("current") for s in self.shows) else None
        if self.current is None and self.shows:
            self.current = self.shows[0]["id"]
        if state.get("playing") and self.current:
            try:
                await self.play(self.current)
                _LOGGER.info("Resumed %s", self.current)
            except Exception as exc:  # a light gone, a bad file: start idle rather than fail setup
                _LOGGER.warning("Couldn't resume the last show: %s", exc)
                self._record_stop("Home Assistant restart", f"Couldn't play it again ({exc})")
                try:  # still marked playing, so the next restart tries again
                    await self._save_state(playing=True)
                except Exception as save_exc:  # noqa: BLE001
                    _LOGGER.warning("Couldn't save Glowform's state: %s", save_exc)

    async def async_stop(self) -> None:
        """Home Assistant is stopping or the integration unloads: hand the lights back, remember playing."""
        await self.player.stop()
        self.backend.close()

    # ------------------------------------------------------------------ actions

    async def save_show(self, show: dict[str, Any], play: bool = True) -> str:
        build_lights(show)  # check before storing
        sid = await self.hass.async_add_executor_job(self.library.save, show, self.current)
        self.shows = await self.hass.async_add_executor_job(self.library.list)
        self.current = sid
        if play:
            await self.play(sid)
        else:
            await self._save_state()
            self._notify()
        return sid

    async def play(self, sid: str | None = None) -> None:
        sid = sid or self.current
        if not sid:
            raise ValueError("No show saved yet. Save an effect from a room in the Glowform app.")
        show = await self.hass.async_add_executor_job(self.library.load, sid)
        if show is None:
            raise ValueError("That show isn't saved here any more.")
        if any(l.get("kind") in ("twinkly", "wled", "pixel") for l in show.get("lights") or []):
            await self.backend.ensure_open()
        if is_music_show(show):
            await self.backend.ensure_sendspin()
            url = show.get("sendspin_url")
            self.backend.sendspin_url = url if isinstance(url, str) and url.startswith(("ws://", "wss://")) else None
        await self.player.play(show)
        self.current = sid
        await self._save_state()
        self._notify()

    async def stop(self, by: str = "", reason: str = "") -> None:
        """Stops the show. `by` is what asked (the app, the panel, the switch) and `reason` why, kept as
        `last_stop` and logged, so a show that ends while nobody is watching can be traced."""
        was_playing = self.player.playing
        await self.player.stop()
        if was_playing:
            self._record_stop(by, reason)
        await self._save_state()
        self._notify()

    def _record_stop(self, by: str, reason: str) -> None:
        meta = self.current_meta()
        title = display_name(meta) if meta else None

        def clean(text: str, limit: int) -> str:  # one line of plain text: it is logged and shown
            return "".join(c if c.isprintable() else " " for c in text).strip()[:limit]

        self.last_stop = {
            "at": dt_util.utcnow().isoformat(timespec="seconds"),
            "by": clean(by, 80) or "Unknown",
            "reason": clean(reason or "", 160) or None,
            "show": title,
        }
        _LOGGER.info("Stopped %s: %s%s", title or "the show", self.last_stop["by"],
                     f" ({self.last_stop['reason']})" if self.last_stop["reason"] else "")

    async def delete(self, sid: str, by: str = "") -> None:
        if sid == self.current and self.player.playing:
            await self.player.stop()
            self._record_stop(by, "Show deleted")
        await self.hass.async_add_executor_job(self.library.delete, sid)
        self.shows = await self.hass.async_add_executor_job(self.library.list)
        if sid == self.current:
            self.current = self.shows[0]["id"] if self.shows else None
        await self._save_state()
        self._notify()

    async def _save_state(self, playing: bool | None = None) -> None:
        await self.hass.async_add_executor_job(
            self.library.save_state, self.current, self.player.playing if playing is None else playing, self.last_stop
        )

    def _notify(self) -> None:
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)

    # ------------------------------------------------------------------ status

    def current_meta(self) -> dict[str, Any] | None:
        return next((s for s in self.shows if s["id"] == self.current), None)

    def status(self) -> dict[str, Any]:
        meta = self.current_meta() or {}
        lights = self.player.light_status()
        if not self.player.lights:
            lights = [{"name": n, "kind": None, "ok": None, "problem": None} for n in meta.get("lights") or []]
        return {
            "version": VERSION,
            "playing": self.player.playing,
            "current": self.current,
            "show": meta.get("name"),
            "title": display_name(meta) if meta else None,
            "effect": meta.get("effect"),
            "room": meta.get("room"),
            "lights": lights,
            "shows": self.shows,
            "last_stop": self.last_stop,
            "music": self.player.music_status(),
        }
