"""Plays the per-light loops the Glowform app bakes, from one clock, on Twinkly, WLED, pixel controllers
(sACN, Art-Net, DDP) and Home Assistant lamps.

Nothing in here imports Home Assistant: everything it needs from outside (HTTP to the lights, sending UDP,
calling light services) goes through a `Backend`, so the engine can be tested on its own.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import struct
import time
from typing import Any, Protocol

_LOGGER = logging.getLogger(__name__)


class HttpStatusError(Exception):
    """A light answered with an HTTP error."""

    def __init__(self, status: int):
        super().__init__(f"HTTP {status}")
        self.status = status


class Backend(Protocol):
    async def http_json(self, url: str, payload: Any = None, token: str | None = None) -> Any: ...
    async def resolve(self, host: str) -> str: ...
    def send_udp(self, ip: str, port: int, packets: list[bytes]) -> None: ...
    async def call_light(self, service: str, body: dict[str, Any]) -> None: ...


# ---------------------------------------------------------------------------
# Wire formats
# ---------------------------------------------------------------------------

def ddp_packets(rgb: bytes) -> list[bytes]:
    """WLED DDP (UDP 4048): 10-byte header, RGB 8-bit, push flag on the last packet."""
    out = []
    offset = 0
    while offset < len(rgb):
        end = min(len(rgb), offset + 1440)
        flags = 0x41 if end == len(rgb) else 0x40
        out.append(struct.pack(">BBBBIH", flags, 0, 0x01, 0x01, offset, end - offset) + rgb[offset:end])
        offset = end
    return out


# Pixel controllers (sACN / Art-Net / DDP). Same layout as the app's PixelOutput: a pixel never
# straddles two universes, and the light's start channel only moves the first universe.

E131_CID = bytes([0x47, 0x6C, 0x6F, 0x77, 0x66, 0x6F, 0x72, 0x6D, 0x2D, 0x53, 0x63, 0x61, 0x6E, 0x00, 0x01, 0x01])
PIXEL_PORTS = {"e131": 5568, "artnet": 6454, "ddp": 4048}


def pixel_universe_slices(channels: bytes, cpp: int, universe: int, start_channel: int) -> list[tuple[int, bytes]]:
    """Channel bytes split into (universe, data from channel 1) pairs."""
    per_universe = 512 // cpp
    first_capacity = max(0, (512 - (start_channel - 1)) // cpp)
    slices: dict[int, bytearray] = {}
    order: list[int] = []
    for i in range(len(channels) // cpp):
        if i < first_capacity:
            u, ch = universe, start_channel + i * cpp
        else:
            rest = i - first_capacity
            u, ch = universe + 1 + rest // per_universe, 1 + (rest % per_universe) * cpp
        if u not in slices:
            slices[u] = bytearray()
            order.append(u)
        buf = slices[u]
        end = ch - 1 + cpp
        if len(buf) < end:
            buf.extend(bytes(end - len(buf)))
        buf[ch - 1:end] = channels[i * cpp:(i + 1) * cpp]
    return [(u, bytes(slices[u])) for u in order]


def e131_packet(universe: int, data: bytes, sequence: int, priority: int = 200) -> bytes:
    """One E1.31 (sACN) data packet: root, framing and DMP layers, DMX start code 0."""
    data = data[:512]
    total = 126 + len(data)

    def flags_length(length: int) -> bytes:
        return struct.pack(">H", 0x7000 | (length & 0x0FFF))

    source = b"Glowform".ljust(64, b"\x00")
    root = struct.pack(">HH", 0x0010, 0) + b"ASC-E1.17\x00\x00\x00" + flags_length(total - 16) + struct.pack(">I", 4) + E131_CID
    framing = flags_length(total - 38) + struct.pack(">I", 2) + source + struct.pack(">BHBBH", priority, 0, sequence & 0xFF, 0, universe)
    dmp = flags_length(total - 115) + bytes([0x02, 0xA1]) + struct.pack(">HHH", 0, 1, len(data) + 1) + b"\x00" + data
    return root + framing + dmp


def artdmx_packet(universe: int, data: bytes, sequence: int) -> bytes:
    """One Art-Net ArtDmx packet; data padded to an even length of at least 2."""
    data = data[:512]
    if len(data) < 2:
        data = data + bytes(2 - len(data))
    if len(data) % 2:
        data = data + b"\x00"
    port = max(0, min(32767, universe))
    return b"Art-Net\x00" + bytes([0x00, 0x50, 0, 14, sequence & 0xFF, 0, port & 0xFF, (port >> 8) & 0x7F]) + struct.pack(">H", len(data)) + data


def ddp_offset_packets(channels: bytes, start_channel: int, rgbw: bool) -> list[bytes]:
    """DDP packets from the light's start channel (DDP offsets are bytes), push flag on the last."""
    out = []
    base = max(0, start_channel - 1)
    data_type = 0x1B if rgbw else 0x01
    offset = 0
    while offset < len(channels):
        end = min(len(channels), offset + 1440)
        flags = 0x41 if end == len(channels) else 0x40
        out.append(struct.pack(">BBBBIH", flags, 0, data_type, 0x01, base + offset, end - offset) + channels[offset:end])
        offset = end
    return out


def twinkly_v3_packets(token: bytes, frame: bytes) -> list[bytes]:
    """Twinkly real-time UDP 7777, version 3: token, then 900-byte fragments."""
    out = []
    for index, offset in enumerate(range(0, len(frame), 900)):
        out.append(bytes([0x03]) + token + bytes([0x00, 0x00, index & 0xFF]) + frame[offset:offset + 900])
    return out


def twinkly_packets(version: int, token: bytes, frame: bytes, led_count: int) -> list[bytes]:
    """Twinkly real-time UDP 7777 in the version the light's firmware takes: 1 for Gen I (token, LED
    count, frame), 2 for Gen II before firmware 2.4.14 (token, a zero byte, frame), 3 since (fragments).
    A light silently ignores frames in a version it doesn't take."""
    if version == 1:
        return [bytes([0x01]) + token + bytes([min(255, max(0, led_count))]) + frame]
    if version == 2:
        return [bytes([0x02]) + token + bytes([0x00]) + frame]
    return twinkly_v3_packets(token, frame)


def is_ipv4(host: str) -> bool:
    parts = host.split(".")
    return len(parts) == 4 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts)


# ---------------------------------------------------------------------------
# Lights
# ---------------------------------------------------------------------------

class Light:
    kind = ""

    def __init__(self, spec: dict[str, Any], frames: int):
        self.name = str(spec.get("name") or spec.get("host") or spec.get("entity_id") or "Light")
        self.frames = frames
        self.error: str | None = None
        # A frame that failed to go out on the last tick; cleared by the next one that does (#317).
        self.frame_error: str | None = None

    async def start(self, backend: Backend) -> None:
        """Begin any upkeep the light needs while a show plays."""

    async def stop(self, backend: Backend) -> None:
        """Hand the light back."""

    def status(self) -> dict[str, Any]:
        problem = self.error or self.frame_error
        return {"name": self.name, "kind": self.kind, "ok": problem is None, "problem": problem}


class StrandLight(Light):
    """A Twinkly set or WLED strip: one frame of raw LED bytes per tick."""

    port = 0

    def __init__(self, spec: dict[str, Any], frames: int, bytes_per_led: int):
        super().__init__(spec, frames)
        # "host" or "host:http_port"; real-time frames always go to the light's own UDP port.
        self.http_host = str(spec["host"]).strip()
        if not self.http_host or any(c in self.http_host for c in "/ @"):
            raise ValueError(f"{self.name}: bad host")
        self.host = self.http_host.split(":")[0]
        self.ip: str | None = self.host if is_ipv4(self.host) else None
        self.led_count = int(spec["led_count"])
        self.bpl = bytes_per_led
        self.frame_size = self.led_count * self.bpl
        self.data = base64.b64decode(spec["data"])
        if self.led_count <= 0 or len(self.data) != self.frame_size * frames:
            raise ValueError(f"{self.name}: expected {self.frame_size * frames} bytes, got {len(self.data)}")
        self.task: asyncio.Task | None = None

    async def resolve(self, backend: Backend) -> None:
        if self.ip is None:
            self.ip = await backend.resolve(self.host)

    def frame(self, index: int) -> bytes:
        o = (index % self.frames) * self.frame_size
        return self.data[o:o + self.frame_size]

    def packets(self, index: int) -> list[bytes] | None:
        raise NotImplementedError

    async def _cancel_task(self) -> None:
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):
                pass
            self.task = None


class TwinklyLight(StrandLight):
    kind = "twinkly"
    port = 7777
    keepalive_seconds = 1.0  # a Twinkly takes one login at a time: win it back fast when another app signs in
    # Two sign-ins by something else within two minutes: say so, as the light pauses each time.
    takeover_window = 120.0
    takeovers_to_report = 2

    def __init__(self, spec: dict[str, Any], frames: int):
        bpl = int(spec.get("bytes_per_led", 3))
        if bpl not in (3, 4):
            raise ValueError(f"{spec.get('name')}: bytes_per_led must be 3 or 4")
        super().__init__(spec, frames, bpl)
        self.udp_version = int(spec.get("udp_version") or 3)
        if self.udp_version not in (1, 2, 3):
            raise ValueError(f"{self.name}: unknown Twinkly udp_version {self.udp_version}")
        self.token_text: str | None = None
        self.token: bytes | None = None
        self.restore_mode = "movie"
        self.first_check = True
        self.base = f"http://{self.http_host}/xled/v1"
        self.takeovers: list[float] = []

    def note_takeover(self, now: float) -> None:
        """Our token was refused while we still held it: something else logged in to the light."""
        self.takeovers = [t for t in self.takeovers if now - t <= self.takeover_window] + [now]

    def looks_shared(self, now: float) -> bool:
        return sum(1 for t in self.takeovers if now - t <= self.takeover_window) >= self.takeovers_to_report

    def status(self) -> dict[str, Any]:
        out = super().status()
        if out["ok"] and self.looks_shared(time.monotonic()):
            # Still playing, so still ok: but say why it keeps pausing.
            out["problem"] = (
                f"Something else keeps signing in to {self.name}, such as Home Assistant's Twinkly "
                f"integration. {self.name} pauses for a moment each time. Turn off that integration's "
                "polling while shows play."
            )
        return out

    async def login(self, backend: Backend) -> None:
        challenge = base64.b64encode(os.urandom(32)).decode()
        reply = await backend.http_json(f"{self.base}/login", {"challenge": challenge})
        token = reply["authentication_token"]
        await backend.http_json(f"{self.base}/verify", {"challenge-response": reply.get("challenge-response", "")}, token)
        self.token_text = token
        self.token = base64.b64decode(token)

    async def ensure_realtime(self, backend: Backend) -> None:
        """Logs in when needed (Home Assistant's own Twinkly integration can replace the token) and puts the
        set back into real-time mode if anything switched it out."""
        if self.token_text is None:
            await self.login(backend)
        try:
            mode = (await backend.http_json(f"{self.base}/led/mode", token=self.token_text)).get("mode")
        except HttpStatusError as err:
            if err.status != 401:
                raise
            self.note_takeover(time.monotonic())
            self.token_text = None
            self.token = None
            await self.login(backend)
            mode = (await backend.http_json(f"{self.base}/led/mode", token=self.token_text)).get("mode")
        if self.first_check:
            self.restore_mode = "movie" if mode in (None, "rt", "off") else str(mode)
            self.first_check = False
        if mode != "rt":
            await backend.http_json(f"{self.base}/led/mode", {"mode": "rt"}, self.token_text)

    async def start(self, backend: Backend) -> None:
        self.task = asyncio.create_task(self._keepalive(backend), name=f"glowform-twinkly-{self.host}")

    async def _keepalive(self, backend: Backend) -> None:
        while True:
            try:
                await self.resolve(backend)
                await self.ensure_realtime(backend)
                self.error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # unreachable, rebooting, or a refused login
                self.error = f"Not reaching {self.name} ({exc.__class__.__name__})"
                self.token_text = None
                self.token = None
            await asyncio.sleep(self.keepalive_seconds)

    def packets(self, index: int) -> list[bytes] | None:
        token = self.token
        if token is None or len(token) != 8 or self.ip is None:
            return None
        return twinkly_packets(self.udp_version, token, self.frame(index), self.led_count)

    async def stop(self, backend: Backend) -> None:
        # Stop the upkeep first, so it can't switch real-time back on after the restore.
        await self._cancel_task()
        if self.token_text is None:
            return
        try:
            await backend.http_json(f"{self.base}/led/mode", {"mode": self.restore_mode}, self.token_text)
        except Exception:
            pass


class WLEDLight(StrandLight):
    kind = "wled"
    port = 4048
    check_seconds = 20.0

    def __init__(self, spec: dict[str, Any], frames: int):
        super().__init__(spec, frames, 3)
        self.base = f"http://{self.http_host}/json"

    async def start(self, backend: Backend) -> None:
        self.task = asyncio.create_task(self._check(backend), name=f"glowform-wled-{self.host}")

    async def _check(self, backend: Backend) -> None:
        first = True
        while True:
            try:
                await self.resolve(backend)
                if first:
                    await backend.http_json(f"{self.base}/state", {"on": True, "lor": 0})
                    first = False
                else:
                    await backend.http_json(f"{self.base}/info")
                self.error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.error = f"Not reaching {self.name} ({exc.__class__.__name__})"
            await asyncio.sleep(self.check_seconds)

    def packets(self, index: int) -> list[bytes] | None:
        if self.ip is None:
            return None
        return ddp_packets(self.frame(index))

    async def stop(self, backend: Backend) -> None:
        await self._cancel_task()
        try:
            await backend.http_json(f"{self.base}/state", {"live": False})
        except Exception:
            pass


class PixelLight(StrandLight):
    """A pixel controller over sACN, Art-Net or DDP. Its data is channel bytes, already in the
    controller's colour order, so Glowform only splits them into packets."""

    kind = "pixel"
    check_seconds = 20.0

    def __init__(self, spec: dict[str, Any], frames: int):
        cpp = int(spec.get("bytes_per_led") or 3)
        if cpp not in (3, 4):
            raise ValueError(f"{spec.get('name')}: bytes_per_led must be 3 or 4")
        super().__init__(spec, frames, cpp)
        self.protocol = str(spec.get("protocol") or "")
        if self.protocol not in PIXEL_PORTS:
            raise ValueError(f"{self.name}: unknown pixel protocol {self.protocol!r}")
        self.universe = int(spec.get("universe") or (0 if self.protocol == "artnet" else 1))
        self.start_channel = max(1, int(spec.get("start_channel") or 1))
        self.port = int(spec.get("port") or PIXEL_PORTS[self.protocol])
        self.sequence: dict[int, int] = {}

    async def start(self, backend: Backend) -> None:
        self.task = asyncio.create_task(self._resolve_until_found(backend), name=f"glowform-pixel-{self.host}")

    async def _resolve_until_found(self, backend: Backend) -> None:
        # No handshake to check: the address only has to resolve. A controller still booting,
        # or a .local name mDNS can't answer yet, is tried again rather than left dark all show.
        while True:
            try:
                await self.resolve(backend)
                self.error = None
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.error = f"Not reaching {self.name} ({exc.__class__.__name__})"
            await asyncio.sleep(self.check_seconds)

    async def stop(self, backend: Backend) -> None:
        # A pixel controller holds the last frame it got and has no show of its own to go back
        # to, so end on one dark frame per universe (the frame loop has stopped by now).
        await self._cancel_task()
        if self.ip is None:
            return
        try:
            backend.send_udp(self.ip, self.port, self._packets_for(bytes(self.frame_size)))
        except Exception:
            pass

    def _next_sequence(self, universe: int) -> int:
        n = (self.sequence.get(universe, 0) + 1) & 0xFF
        n = n or 1
        self.sequence[universe] = n
        return n

    def packets(self, index: int) -> list[bytes] | None:
        if self.ip is None:
            return None
        return self._packets_for(self.frame(index))

    def _packets_for(self, channels: bytes) -> list[bytes]:
        if self.protocol == "ddp":
            return ddp_offset_packets(channels, self.start_channel, self.bpl == 4)
        slices = pixel_universe_slices(channels, self.bpl, self.universe, self.start_channel)
        if self.protocol == "e131":
            return [e131_packet(u, d, self._next_sequence(u)) for u, d in slices]
        return [artdmx_packet(u, d, self._next_sequence(u)) for u, d in slices]


class LampLight(Light):
    """A Home Assistant light entity: one colour per tick as [r, g, b, brightness], 0 = off."""

    kind = "ha_light"

    def __init__(self, spec: dict[str, Any], frames: int):
        super().__init__(spec, frames)
        self.entity_id = str(spec["entity_id"])
        if not self.entity_id.startswith("light."):
            raise ValueError(f"{self.name}: not a light entity")
        self.supports_color = bool(spec.get("supports_color", True))
        self.data = base64.b64decode(spec["data"])
        if len(self.data) != 4 * frames:
            raise ValueError(f"{self.name}: expected {4 * frames} colour bytes, got {len(self.data)}")
        self.last_sent: tuple[int, int, int, int] | None = None

    def colour(self, index: int) -> tuple[int, int, int, int]:
        o = (index % self.frames) * 4
        r, g, b, bri = self.data[o:o + 4]
        return r, g, b, bri

    def service_call(self, index: int, transition: float) -> tuple[str, dict[str, Any]] | None:
        """The light.turn_on / turn_off call for this tick, or None when it hasn't visibly changed."""
        now = self.colour(index)
        last = self.last_sent
        if last is not None and max(abs(a - b) for a, b in zip(now, last)) < 13:
            return None
        if last is not None and last[3] < 2 and now[3] < 2:
            return None
        self.last_sent = now
        r, g, b, bri = now
        if bri < 2:
            return "turn_off", {"entity_id": self.entity_id, "transition": transition}
        body: dict[str, Any] = {"entity_id": self.entity_id, "brightness": bri, "transition": transition}
        if self.supports_color and max(r, g, b) > 0:
            body["rgb_color"] = [r, g, b]
        return "turn_on", body


def build_lights(show: dict[str, Any]) -> list[Light]:
    """Checks a show and makes its lights. Raises ValueError on anything malformed."""
    if not isinstance(show, dict):
        raise ValueError("expected a show object")
    frames = int(show["frames"])
    if not 1 <= frames <= 20000:
        raise ValueError("frames out of range")
    fps = float(show.get("fps", 20))
    if not 1 <= fps <= 60:
        raise ValueError("fps out of range")
    lights: list[Light] = []
    for spec in show.get("lights") or []:
        kind = spec.get("kind")
        if kind == "twinkly":
            lights.append(TwinklyLight(spec, frames))
        elif kind == "wled":
            lights.append(WLEDLight(spec, frames))
        elif kind == "pixel":
            lights.append(PixelLight(spec, frames))
        elif kind == "ha_light":
            lights.append(LampLight(spec, frames))
        else:
            raise ValueError(f"unknown light kind {kind!r}")
    if not lights:
        raise ValueError("no lights in show")
    return lights


# ---------------------------------------------------------------------------
# Player
# ---------------------------------------------------------------------------

class Player:
    """Plays one show at a time. Strand frames and lamp colours come from the same clock."""

    def __init__(self, backend: Backend, lamp_hz: float = 1.0):
        self.backend = backend
        self.lamp_hz = max(0.2, min(4.0, lamp_hz))
        self.show: dict[str, Any] | None = None
        self.lights: list[Light] = []
        self.tasks: list[asyncio.Task] = []
        self.lock = asyncio.Lock()

    @property
    def playing(self) -> bool:
        return bool(self.tasks)

    async def play(self, show: dict[str, Any]) -> None:
        lights = build_lights(show)  # check before stopping what's playing
        async with self.lock:
            await self._stop_locked()
            self.show = show
            self.lights = lights
            fps = float(show.get("fps", 20))
            for light in lights:
                await light.start(self.backend)
            loop = asyncio.get_running_loop()
            t0 = loop.time()
            strands = [l for l in lights if isinstance(l, StrandLight)]
            lamps = [l for l in lights if isinstance(l, LampLight)]
            if strands:
                self.tasks.append(asyncio.create_task(
                    self._keep_running("strands", lambda: self._strand_loop(strands, fps, t0)), name="glowform-strands"))
            if lamps:
                self.tasks.append(asyncio.create_task(
                    self._keep_running("lamps", lambda: self._lamp_loop(lamps, fps, t0)), name="glowform-lamps"))

    async def stop(self) -> None:
        async with self.lock:
            await self._stop_locked()

    async def _keep_running(self, what: str, loop_factory) -> None:
        """Runs a frame loop for as long as the show plays. If it ever fails, it starts again on the same
        clock, rather than leave the switch on while the lights stop (#317). A loop that keeps failing
        waits longer each time (up to 30 s) and only its first failure is logged in full."""
        failures = 0
        while True:
            try:
                await loop_factory()
                return
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                failures += 1
                if failures == 1:
                    _LOGGER.exception("The %s frame loop failed; starting it again", what)
                elif failures % 20 == 0:
                    _LOGGER.warning("The %s frame loop has failed %d times", what, failures)
                await asyncio.sleep(min(30.0, 0.5 * 2 ** min(failures, 6)))

    async def _stop_locked(self) -> None:
        for task in self.tasks:
            task.cancel()
        for task in self.tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self.tasks = []
        for light in self.lights:
            try:
                await light.stop(self.backend)
            except Exception:
                pass
        self.lights = []

    async def _strand_loop(self, strands: list[StrandLight], fps: float, t0: float) -> None:
        loop = asyncio.get_running_loop()
        dt = 1.0 / fps
        index = 0
        while True:
            for strand in strands:
                # One light's trouble never stops the others, or the show (#317).
                try:
                    packets = strand.packets(index)
                    if packets and strand.ip:
                        self.backend.send_udp(strand.ip, strand.port, packets)
                    strand.frame_error = None
                except OSError as exc:
                    strand.frame_error = f"Not reaching {strand.name} ({exc.__class__.__name__})"
                except Exception as exc:  # noqa: BLE001
                    strand.frame_error = f"Couldn't play {strand.name} ({exc.__class__.__name__})"
            # Stay on the wall clock: a slow tick skips ahead instead of drifting out of step.
            index = int((loop.time() - t0) / dt) + 1
            await asyncio.sleep(max(0.0, t0 + index * dt - loop.time()))

    async def _lamp_loop(self, lamps: list[LampLight], fps: float, t0: float) -> None:
        loop = asyncio.get_running_loop()
        transition = round(1.0 / self.lamp_hz, 2)
        while True:
            # Sample half a fade ahead, so each fade is centred on the moment it belongs to.
            index = int((loop.time() - t0 + transition / 2) * fps)
            for lamp in lamps:
                # One lamp's trouble never stops the others (#317).
                try:
                    call = lamp.service_call(index, transition)
                    lamp.frame_error = None
                except Exception as exc:  # noqa: BLE001
                    lamp.frame_error = f"Couldn't play {lamp.name} ({exc.__class__.__name__})"
                    continue
                if call is None:
                    continue
                try:
                    await self.backend.call_light(*call)
                    lamp.error = None
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    lamp.error = f"Home Assistant refused {lamp.entity_id} ({exc.__class__.__name__})"
                    lamp.last_sent = None
            await asyncio.sleep(1.0 / self.lamp_hz)

    def light_status(self) -> list[dict[str, Any]]:
        if self.lights:
            return [l.status() for l in self.lights]
        show = self.show or {}
        return [{"name": s.get("name"), "kind": s.get("kind"), "ok": None, "problem": None}
                for s in show.get("lights") or []]
