"""The engine on its own: wire formats, checks, Twinkly upkeep and hand-back, lamps, one clock."""

import asyncio
import base64

import pytest

from custom_components.glowform.engine import (
    HttpStatusError,
    LampLight,
    Player,
    build_lights,
    artdmx_packet,
    ddp_offset_packets,
    ddp_packets,
    e131_packet,
    pixel_universe_slices,
    twinkly_packets,
    twinkly_v3_packets,
)


class FakeBackend:
    """A Twinkly at 10.0.0.5 (one login token at a time), a WLED at 10.0.0.6, and Home Assistant lamps."""

    def __init__(self):
        self.mode = "movie"
        self.token = None
        self.logins = 0
        self.http = []
        self.udp = []
        self.lamp_calls = []

    def revoke(self):
        self.token = None

    async def http_json(self, url, payload=None, token=None):
        self.http.append((url, payload))
        if "/xled/v1/login" in url:
            self.logins += 1
            self.token = base64.b64encode(bytes([self.logins] * 8)).decode()
            return {"authentication_token": self.token, "challenge-response": "x"}
        if "/xled/v1/" in url:
            if token != self.token:
                raise HttpStatusError(401)
            if url.endswith("/verify"):
                return {}
            if url.endswith("/led/mode"):
                if payload is None:
                    return {"mode": self.mode}
                self.mode = payload["mode"]
                return {}
        return {}

    async def resolve(self, host):
        return "10.0.0.9"

    def send_udp(self, ip, port, packets):
        self.udp.append((ip, port, len(packets)))

    async def call_light(self, service, body):
        self.lamp_calls.append((service, body))


def show(frames=4, lamp=True):
    lights = [
        {"kind": "twinkly", "name": "Tree", "host": "10.0.0.5", "led_count": 2, "bytes_per_led": 3,
         "data": base64.b64encode(bytes(range(6 * frames))).decode()},
        {"kind": "wled", "name": "Garland", "host": "10.0.0.6", "led_count": 2,
         "data": base64.b64encode(bytes(6 * frames)).decode()},
    ]
    if lamp:
        colours = b"".join(bytes([255, 0, 0, 200]) if i % 2 == 0 else bytes([0, 0, 255, 200]) for i in range(frames))
        lights.append({"kind": "ha_light", "name": "Lamp", "entity_id": "light.lamp", "data": base64.b64encode(colours).decode()})
    return {"name": "Rainbow · Living Room", "room": "Living Room", "effect": "Rainbow", "fps": 20, "frames": frames, "lights": lights}


def test_wire_formats():
    rgb = bytes(range(256)) * 12  # 3072 bytes → 3 DDP packets
    packets = ddp_packets(rgb)
    assert len(packets) == 3
    assert packets[0][0] == 0x40 and packets[-1][0] == 0x41
    assert b"".join(p[10:] for p in packets) == rgb
    tw = twinkly_v3_packets(b"ABCDEFGH", bytes(2000))
    assert len(tw) == 3 and tw[0][:9] == b"\x03ABCDEFGH" and tw[2][11] == 2


def test_bad_shows_are_refused():
    with pytest.raises(ValueError):
        build_lights({"frames": 4, "fps": 20, "lights": []})
    bad = show()
    bad["lights"][0]["data"] = base64.b64encode(b"short").decode()
    with pytest.raises(ValueError):
        build_lights(bad)
    with pytest.raises(ValueError):
        build_lights({**show(), "fps": 500})
    with pytest.raises(ValueError):
        build_lights({**show(), "lights": [{"kind": "ha_light", "entity_id": "switch.x", "data": ""}]})


def test_lamp_skips_tiny_changes_and_turns_off():
    lamp = LampLight({"entity_id": "light.a", "data": base64.b64encode(bytes([200, 0, 0, 200, 205, 0, 0, 205, 0, 0, 0, 0])).decode()}, 3)
    assert lamp.service_call(0, 1.0)[0] == "turn_on"
    assert lamp.service_call(1, 1.0) is None  # too small to see
    service, body = lamp.service_call(2, 1.0)
    assert service == "turn_off" and body["entity_id"] == "light.a"


async def test_plays_in_step_and_hands_back():
    backend = FakeBackend()
    player = Player(backend, lamp_hz=4.0)
    await player.play(show())
    await asyncio.sleep(0.5)
    assert player.playing
    assert backend.mode == "rt"
    twinkly = [u for u in backend.udp if u[1] == 7777]
    wled = [u for u in backend.udp if u[1] == 4048]
    assert len(twinkly) >= 5 and len(wled) >= 5
    assert backend.lamp_calls and backend.lamp_calls[0][0] == "turn_on"
    await player.stop()
    assert not player.playing
    assert backend.mode == "movie"  # put back how it was
    assert ("http://10.0.0.6/json/state", {"live": False}) in backend.http


async def test_twinkly_logs_in_again_when_another_app_takes_the_token():
    backend = FakeBackend()
    player = Player(backend)
    tree = show(lamp=False)
    tree["lights"] = tree["lights"][:1]
    await player.play(tree)
    await asyncio.sleep(0.1)
    assert backend.logins == 1
    backend.revoke()
    backend.mode = "movie"
    player.lights[0].keepalive_seconds = 0.05
    await asyncio.sleep(3.2)  # first keepalive waits the full 3 s
    assert backend.logins >= 2 and backend.mode == "rt"
    assert player.lights[0].error is None
    await player.stop()


def test_twinkly_frames_follow_the_firmware():
    token = b"ABCDEFGH"
    frame = bytes(range(250)) * 16  # 1000 RGBW LEDs, 4000 bytes
    # Gen I: one datagram, token then the LED count (one byte) then the frame.
    v1 = twinkly_packets(1, token, bytes(300), 100)
    assert v1 == [b"\x01" + token + bytes([100]) + bytes(300)]
    # Gen II before 2.4.14: one datagram, token then a zero byte.
    v2 = twinkly_packets(2, token, bytes(300), 100)
    assert v2 == [b"\x02" + token + b"\x00" + bytes(300)]
    # Since 2.4.14: 900-byte fragments, numbered from 0, whatever the bytes per LED.
    v3 = twinkly_packets(3, token, frame, 1000)
    assert [len(p) - 12 for p in v3] == [900, 900, 900, 900, 400]
    assert [p[11] for p in v3] == [0, 1, 2, 3, 4]
    assert b"".join(p[12:] for p in v3) == frame


def test_twinkly_udp_version_comes_from_the_show():
    old = show(lamp=False)
    old["lights"] = old["lights"][:1]
    assert build_lights(old)[0].udp_version == 3  # shows from older apps leave it out
    old["lights"][0]["udp_version"] = 1
    light = build_lights(old)[0]
    light.token, light.ip = b"ABCDEFGH", "10.0.0.5"
    assert light.packets(0)[0][:10] == b"\x01ABCDEFGH\x02"
    old["lights"][0]["udp_version"] = 7
    with pytest.raises(ValueError):
        build_lights(old)
    old["lights"][0]["udp_version"] = 3
    old["lights"][0]["bytes_per_led"] = 5
    with pytest.raises(ValueError):
        build_lights(old)


async def test_twinkly_says_when_something_keeps_signing_in():
    backend = FakeBackend()
    player = Player(backend)
    tree = show(lamp=False)
    tree["lights"] = tree["lights"][:1]
    await player.play(tree)
    light = player.lights[0]
    light.keepalive_seconds = 0.05
    await asyncio.sleep(1.2)  # the first upkeep sleeps the full second
    assert light.status()["problem"] is None
    for _ in range(2):  # Home Assistant's own Twinkly integration logs in, twice
        backend.revoke()
        await asyncio.sleep(0.3)
    status = light.status()
    assert status["ok"] is True and backend.mode == "rt"
    assert "keeps signing in to Tree" in status["problem"]
    await player.stop()


async def test_unreachable_light_does_not_stop_the_others():
    backend = FakeBackend()

    async def no_dns(host):
        raise OSError("no such host")

    backend.resolve = no_dns
    s = show(lamp=False)
    s["lights"][0]["host"] = "tree.local"
    player = Player(backend)
    await player.play(s)
    await asyncio.sleep(0.4)
    assert any(u[1] == 4048 for u in backend.udp)
    assert not any(u[1] == 7777 for u in backend.udp)
    assert "Not reaching Tree" in (player.lights[0].error or "")
    await player.stop()


def test_pixel_wire_formats_match_the_app():
    # Same layout as PixelOutput: 170 RGB pixels per universe, start channel only moves the first.
    slices = pixel_universe_slices(bytes([7]) * (100 * 3), 3, 1, 301)
    assert [u for u, _ in slices] == [1, 2]
    assert len(slices[0][1]) == 300 + 70 * 3 and slices[0][1][299] == 0 and slices[0][1][300] == 7
    assert len(slices[1][1]) == 30 * 3

    p = e131_packet(258, bytes([9]) * 510, 42)
    assert len(p) == 126 + 510
    assert p[4:16] == b"ASC-E1.17\x00\x00\x00"
    assert int.from_bytes(p[16:18], "big") == 0x7000 | (len(p) - 16)
    assert int.from_bytes(p[38:40], "big") == 0x7000 | (len(p) - 38)
    assert int.from_bytes(p[115:117], "big") == 0x7000 | (len(p) - 115)
    assert p[44:52] == b"Glowform" and p[108] == 200 and p[111] == 42
    assert int.from_bytes(p[113:115], "big") == 258
    assert int.from_bytes(p[123:125], "big") == 511 and p[125] == 0 and p[126] == 9

    a = artdmx_packet(0x1234, bytes([1, 2, 3]), 7)
    assert a[:8] == b"Art-Net\x00" and a[8:10] == bytes([0x00, 0x50]) and a[12] == 7
    assert a[14] == 0x34 and a[15] == 0x12 and int.from_bytes(a[16:18], "big") == 4
    assert a[18:] == bytes([1, 2, 3, 0])

    d = ddp_offset_packets(bytes(600 * 3), 31, False)
    assert [int.from_bytes(x[4:8], "big") for x in d] == [30, 30 + 1440]
    assert [x[0] for x in d] == [0x40, 0x41]
    assert ddp_offset_packets(bytes(4), 1, True)[0][2] == 0x1B


class PacketBackend(FakeBackend):
    def send_udp(self, ip, port, packets):
        self.udp.append((ip, port, list(packets)))


async def test_plays_pixel_controllers_universe_by_universe():
    backend = PacketBackend()
    player = Player(backend, lamp_hz=4.0)
    frames = 4
    await player.play({
        "name": "Arches · Yard", "room": "Yard", "effect": "Arches", "fps": 20, "frames": frames,
        "lights": [
            {"kind": "pixel", "name": "Arches", "host": "10.0.0.7", "led_count": 200, "bytes_per_led": 3,
             "protocol": "e131", "universe": 5, "start_channel": 1, "port": 5568,
             "data": base64.b64encode(bytes([7]) * (200 * 3 * frames)).decode()},
            {"kind": "pixel", "name": "Roofline", "host": "10.0.0.8", "led_count": 10, "bytes_per_led": 4,
             "protocol": "artnet", "universe": 0, "data": base64.b64encode(bytes([9]) * (10 * 4 * frames)).decode()},
        ],
    })
    await asyncio.sleep(0.4)
    await player.stop()
    sacn = [p for _, port, p in backend.udp if port == 5568]
    assert sacn and [int.from_bytes(x[113:115], "big") for x in sacn[0]] == [5, 6]  # 200 pixels = 2 universes
    assert any(sacn[0][0][126:])  # the show's own frames are lit
    seqs = [p[0][111] for p in sacn]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)  # every packet takes the next number
    artnet = [p for _, port, p in backend.udp if port == 6454]
    assert artnet and len(artnet[0]) == 1 and int.from_bytes(artnet[0][0][16:18], "big") == 40
    # Stopping ends every universe on a dark frame, so controllers don't hold the last look.
    last_sacn, last_artnet = sacn[-1], artnet[-1]
    assert [int.from_bytes(x[113:115], "big") for x in last_sacn] == [5, 6]
    assert all(not any(x[126:]) for x in last_sacn) and not any(last_artnet[0][18:])
    with pytest.raises(ValueError):
        build_lights({"frames": 1, "fps": 20, "lights": [{"kind": "pixel", "name": "x", "host": "10.0.0.2", "led_count": 1,
                                                          "protocol": "dmx512", "data": base64.b64encode(bytes(3)).decode()}]})


async def test_pixel_controller_that_cannot_be_found_yet_is_tried_again():
    class SlowName(PacketBackend):
        tries = 0

        async def resolve(self, host):
            self.tries += 1
            if self.tries < 3:
                raise OSError("mDNS has no answer yet")
            return "10.0.0.9"

    backend = SlowName()
    light = build_lights({"frames": 1, "fps": 20, "lights": [
        {"kind": "pixel", "name": "Arches", "host": "arches.local", "led_count": 1, "bytes_per_led": 3,
         "protocol": "ddp", "data": base64.b64encode(bytes(3)).decode()}]})[0]
    light.check_seconds = 0.01
    await light.start(backend)
    await asyncio.sleep(0.1)
    assert backend.tries == 3 and light.ip == "10.0.0.9" and light.error is None
    assert light.task.done()  # found, so it stops trying
    await light.stop(backend)


async def test_a_light_that_throws_never_stops_the_show():
    """One bad frame used to end the frame loop silently: the switch stayed on and the lights stopped (#317)."""
    backend = FakeBackend()
    player = Player(backend)
    two = show(lamp=False)
    await player.play(two)
    tree, garland = player.lights
    calls = {"n": 0}

    def broken(index):
        calls["n"] += 1
        raise RuntimeError("bad frame")

    tree.packets = broken
    await asyncio.sleep(0.4)
    assert calls["n"] >= 5  # still asked every tick
    assert player.playing and player.tasks[0].done() is False
    assert "Couldn't play Tree" in tree.status()["problem"]
    assert any(u[1] == 4048 for u in backend.udp[-3:])  # the garland kept playing
    await player.stop()


async def test_a_failed_frame_loop_starts_again():
    backend = FakeBackend()
    player = Player(backend)
    runs = {"n": 0}
    real_loop = player._strand_loop

    async def flaky(strands, fps, t0):
        runs["n"] += 1
        if runs["n"] == 1:
            raise RuntimeError("boom")
        await real_loop(strands, fps, t0)

    player._strand_loop = flaky
    await player.play(show(lamp=False))
    await asyncio.sleep(1.3)  # the first retry waits a second
    assert runs["n"] == 2 and player.playing
    before = len(backend.udp)
    await asyncio.sleep(0.2)
    assert len(backend.udp) > before
    await player.stop()
    assert not player.playing


async def test_a_lamp_that_throws_never_stops_the_other_lamps():
    backend = FakeBackend()
    player = Player(backend, lamp_hz=4.0)
    two = show(lamp=True)
    two["lights"] = [two["lights"][2], {**two["lights"][2], "name": "Other", "entity_id": "light.other"}]
    await player.play(two)
    bad = player.lights[0]

    def broken(index, transition):
        raise RuntimeError("bad colour")

    bad.service_call = broken
    await asyncio.sleep(0.6)
    assert any(body["entity_id"] == "light.other" for _, body in backend.lamp_calls)
    assert "Couldn't play Lamp" in bad.status()["problem"]
    await player.stop()


async def test_a_frame_error_clears_once_frames_go_out_again():
    backend = FakeBackend()
    player = Player(backend)
    await player.play(show(lamp=False))
    garland = player.lights[1]
    real = garland.packets
    garland.packets = lambda index: (_ for _ in ()).throw(RuntimeError("once"))
    await asyncio.sleep(0.15)
    assert garland.status()["ok"] is False
    garland.packets = real
    await asyncio.sleep(0.15)
    assert garland.status()["ok"] is True
    await player.stop()
