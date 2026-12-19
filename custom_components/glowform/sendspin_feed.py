"""Listens to Music Assistant as a Sendspin visualizer (#354), so a music show knows the music before it plays.

Glowform joins Music Assistant's Sendspin server as a silent "Glowform lights" player that only asks for
what the music does: loudness, a short spectrum, beats and sound peaks, each stamped with when it plays.
In Music Assistant, group "Glowform lights" with the speaker the lights should follow.

The Sendspin library (`aiosendspin`) is only imported once a music show starts, so Glowform still loads
on a Home Assistant whose libraries it can't run with. Nothing here imports Home Assistant.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from .music import Levels, MusicTimeline

_LOGGER = logging.getLogger(__name__)

PLAYER_NAME = "Glowform lights"
SPECTRUM_BINS = 8
SPECTRUM = {"scale": "log", "f_min": 40, "f_max": 16000}
# How often Music Assistant may send loudness and spectrum: about two per light frame.
RATE = 40


class SendspinFeed:
    """Keeps a connection to Music Assistant while a music show plays and fills a `MusicTimeline`.

    `find_servers` gives the Sendspin server addresses to try, best first. The connection is tried again,
    waiting longer each time (up to 30 s), for as long as the show plays.
    """

    def __init__(
        self,
        storage_dir: Path,
        find_servers: Callable[[], Awaitable[list[str]]],
        version: str,
        session: Any = None,
    ) -> None:
        self.storage_dir = storage_dir
        self.find_servers = find_servers
        self.version = version
        self.session = session
        self.timeline = MusicTimeline()
        self.task: asyncio.Task | None = None
        self.client: Any = None
        self.server: str | None = None
        self.state = "off"  # off, connecting, connected, streaming, error
        self.problem: str | None = None
        self.playing_group: str | None = None
        self.pairing_code: str | None = None

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        if self.task is None or self.task.done():
            self.state = "connecting"
            self.task = asyncio.create_task(self._run(), name="glowform-sendspin")

    async def stop(self) -> None:
        task, self.task = self.task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        await self._disconnect()
        self.timeline.clear()
        self.state = "off"
        self.problem = None
        self.playing_group = None

    async def _disconnect(self) -> None:
        client, self.client = self.client, None
        if client is not None:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ what the engine reads

    def levels_at(self, at: float) -> Levels:
        return self.timeline.levels_at(at)

    def has_music(self, now: float) -> bool:
        return self.timeline.has_music(now)

    def trim(self, now: float) -> None:
        self.timeline.trim(now)

    def status(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "server": self.server,
            "player": PLAYER_NAME,
            "problem": self.problem,
            "pairing_code": self.pairing_code,
        }

    # ------------------------------------------------------------------ connection

    async def _run(self) -> None:
        failures = 0
        while True:
            try:
                servers = await self.find_servers()
                if not servers:
                    raise ConnectionError("Music Assistant's Sendspin server wasn't found")
                last: Exception | None = None
                for url in servers:
                    try:
                        await self._connect(url)
                        break
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        last = exc
                else:
                    raise last or ConnectionError("no server")
                failures = 0
                self.problem = None
                await self._closed.wait()
                self.state = "connecting"
            except asyncio.CancelledError:
                raise
            except ImportError as exc:
                self.state = "error"
                self.problem = f"Glowform couldn't load the Sendspin library ({exc})."
                return
            except Exception as exc:  # noqa: BLE001
                failures += 1
                self.state = "error" if failures > 1 else "connecting"
                self.problem = _describe(exc)
                if failures == 1:
                    _LOGGER.info("Couldn't reach Music Assistant: %s", exc)
            await self._disconnect()
            await asyncio.sleep(min(30.0, 2.0 * 2 ** min(failures, 4)))

    async def _connect(self, url: str) -> None:
        from aiosendspin.client import SendspinClient
        from aiosendspin.clock import LoopClock
        from aiosendspin.models.core import DeviceInfo
        from aiosendspin.models.types import Roles
        from aiosendspin.models.visualizer import (
            ClientHelloVisualizerSupport,
            VisualizerSpectrum,
            VisualizerStatePayload,
        )
        from aiosendspin.noise.trust_store import FileClientPairingStore

        loop = asyncio.get_running_loop()
        identity, delay_ms = await loop.run_in_executor(None, self._load_identity)
        store = await FileClientPairingStore.open(self.storage_dir / "sendspin-pairing.json")
        client = SendspinClient(
            identity,
            PLAYER_NAME,
            [Roles.VISUALIZER],
            pairing_store=store,
            device_info=DeviceInfo(product_name="Glowform", manufacturer="Glowform", software_version=self.version),
            visualizer_support=ClientHelloVisualizerSupport(buffer_capacity=2_000_000),
            visualizer_state=VisualizerStatePayload(
                types=["loudness", "spectrum", "beat", "peak"],
                rate_max=RATE,
                spectrum=VisualizerSpectrum(n_disp_bins=SPECTRUM_BINS, **SPECTRUM),
            ),
            session=self.session,
            clock=LoopClock(loop),
            output_delay_ms=delay_ms,
        )
        # Glowform has no microphone or line-in, so Music Assistant may use it without pairing.
        await client.set_unpaired_access(enabled=True)
        self._closed = asyncio.Event()
        client.add_visualizer_listener(self._on_frames)
        client.add_stream_start_listener(self._on_stream_start)
        client.add_stream_end_listener(self._on_stream_end)
        client.add_stream_clear_listener(self._on_stream_clear)
        client.add_disconnect_listener(self._closed.set)
        client.add_output_delay_listener(self._on_output_delay)
        self.client = client
        self.server = url
        self.state = "connecting"
        await client.connect(url)
        self.state = "connected"
        _LOGGER.info("Listening to Music Assistant at %s", url)

    # ------------------------------------------------------------------ what arrives

    def _play_time(self, server_us: int) -> float | None:
        client = self.client
        if client is None or not client.is_time_synchronized():
            return None
        return client.compute_play_time(server_us) / 1_000_000

    def _on_frames(self, frames: list[Any]) -> None:
        timeline = self.timeline
        for frame in frames:
            at = self._play_time(frame.timestamp_us)
            if at is None:
                continue
            self.state = "streaming"
            if frame.spectrum is not None:
                timeline.add_spectrum(at, frame.spectrum)
            elif frame.loudness is not None:
                timeline.add_loudness(at, frame.loudness)
            elif frame.is_downbeat is not None:
                timeline.add_beat(at)
            elif frame.peak_strength is not None:
                timeline.add_peak(at)

    def _on_stream_start(self, message: Any) -> None:
        visualizer = getattr(message.payload, "visualizer", None)
        if visualizer is None:
            return
        spectrum = getattr(visualizer, "spectrum", None)
        if spectrum is not None and "spectrum" in visualizer.types:
            self.timeline.set_spectrum(spectrum.n_disp_bins, spectrum.scale, spectrum.f_min, spectrum.f_max)
        else:
            self.timeline.set_spectrum(0, "log", 40, 16000)

    def _on_stream_end(self, roles: list[str] | None) -> None:
        if roles is None or any(r.startswith("visualizer") for r in roles):
            self.timeline.clear_from(None)
            if self.state == "streaming":
                self.state = "connected"

    def _on_stream_clear(self, message: Any) -> None:
        roles = message.payload.roles
        if roles is not None and not any(r.startswith("visualizer") for r in roles):
            return
        from_us = message.payload.from_timestamp
        self.timeline.clear_from(None if from_us is None else self._play_time(from_us))

    def _on_output_delay(self, delay_ms: float) -> None:
        """The delay set for "Glowform lights" in Music Assistant: kept across restarts, as Sendspin asks."""
        try:
            self._save({"output_delay_ms": float(delay_ms)})
        except OSError as exc:
            _LOGGER.warning("Couldn't save the Music Assistant delay: %s", exc)

    # ------------------------------------------------------------------ storage

    def _file(self) -> Path:
        return self.storage_dir / "sendspin.json"

    def _read(self) -> dict[str, Any]:
        try:
            return json.loads(self._file().read_text())
        except (OSError, ValueError):
            return {}

    def _save(self, changes: dict[str, Any]) -> None:
        data = self._read() | changes
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._file().with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self._file())

    def _load_identity(self) -> tuple[Any, float]:
        """Glowform's own Sendspin key, made once, so Music Assistant knows it after a restart."""
        from aiosendspin.noise.keys import Identity

        data = self._read()
        key = data.get("identity")
        if isinstance(key, str):
            try:
                return Identity.from_private_bytes(base64.b64decode(key)), float(data.get("output_delay_ms") or 0)
            except ValueError:
                pass
        identity = Identity.generate()
        self._save({"identity": base64.b64encode(identity.private_bytes).decode()})
        return identity, float(data.get("output_delay_ms") or 0)


def _describe(exc: Exception) -> str:
    text = str(exc) or exc.__class__.__name__
    if isinstance(exc, ConnectionError) and "wasn't found" in text:
        return "Music Assistant's Sendspin server wasn't found. Is Music Assistant running?"
    return f"Couldn't reach Music Assistant ({text})"
