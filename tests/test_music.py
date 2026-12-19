"""Music shows (#354): the music by time, the looks, and lights following Music Assistant."""

import asyncio
import base64
import struct

import numpy as np
import pytest

from custom_components.glowform import music
from custom_components.glowform.engine import Player, StrandLight, build_lights
from custom_components.glowform.music import Levels, MusicTimeline

from .test_engine import FakeBackend


def db(amplitude: float) -> int:
    """Music Assistant's 0...65535 decibel figure for an amplitude."""
    import math

    return int(round((20 * math.log10(amplitude) + 60) / 60 * 65535))


def points(n: int) -> str:
    """n LEDs up a pole in the middle of the room."""
    return base64.b64encode(b"".join(struct.pack("<3f", 0.0, i / max(1, n - 1), 0.0) for i in range(n))).decode()


def music_show(**extra):
    show = {
        "kind": "music",
        "mode": "party",
        "fps": 20,
        "lights": [
            {"kind": "wled", "name": "Strip", "host": "10.0.0.6", "led_count": 4, "profile": "rgb",
             "points": points(4), "delay_ms": 300},
            {"kind": "twinkly", "name": "Tree", "host": "10.0.0.5", "led_count": 3, "bytes_per_led": 3,
             "profile": "aww", "points": points(3), "delay_ms": 450},
        ],
    }
    show.update(extra)
    return show


# ---------------------------------------------------------------------------- the music by time

def test_beats_count_by_when_they_play():
    t = MusicTimeline()
    for i in range(8):
        t.add_beat(10.0 + i * 0.5)
    assert t.levels_at(9.9).beat_count == 0
    lv = t.levels_at(11.1)
    assert lv.beat_count == 3 and lv.beat_age == pytest.approx(0.1)
    assert lv.beat == pytest.approx(np.exp(-0.1 / music.BEAT_FADE))
    # A light that shows its frame 0.3 s after it's sent is drawn for then: it already sees the next beat.
    assert t.levels_at(11.2 + 0.3).beat_count == 4


def test_sound_peaks_stand_in_for_a_beat_track_and_are_spaced():
    t = MusicTimeline()
    for at in (1.0, 1.05, 1.5, 1.6, 2.0):  # 1.05 and 1.6 come too soon after the one before
        t.add_peak(at)
    assert t.peaks == [1.0, 1.5, 2.0]
    assert t.levels_at(2.1).beat_count == 3
    # Once a beat track arrives it is used instead.
    t.add_beat(2.05)
    assert t.levels_at(2.1).beat_count == 1


def test_beat_numbers_only_go_up_through_trims_and_skips():
    t = MusicTimeline()
    seen = []
    for i in range(40):
        t.add_beat(i * 0.5)
        if i % 5 == 0:
            t.trim(i * 0.5)
        seen.append(t.levels_at(i * 0.5 + 0.01).beat_count)
    assert seen == list(range(1, 41))
    t.clear_from(None)  # a skip to the next song
    t.add_beat(30.0)
    assert t.levels_at(30.01).beat_count == 41


def test_a_seek_drops_what_was_coming():
    t = MusicTimeline()
    for i in range(10):
        t.add_beat(i * 0.5)
        t.add_loudness(i * 0.5, db(0.5))
    t.clear_from(2.25)
    assert max(t.beats) == 2.0 and max(t.times) == 2.0


def test_sound_is_levelled_and_split_into_bands():
    t = MusicTimeline()
    t.set_spectrum(8, "log", 40, 16000)
    bass_heavy = [db(0.5), db(0.5), db(0.01), db(0.02), db(0.02), db(0.02), db(0.005), db(0.005)]
    for i in range(50):
        t.add_spectrum(i * 0.025, bass_heavy)
    lv = t.levels_at(1.2)
    assert lv.bass > 0.95
    assert lv.mid < 0.2 and lv.treble < 0.2
    # Nothing at all: dark.
    quiet = MusicTimeline()
    quiet.set_spectrum(8, "log", 40, 16000)
    for i in range(20):
        quiet.add_spectrum(i * 0.025, [0] * 8)
    assert quiet.levels_at(0.4).loudness == 0


def test_old_sound_does_not_hang_on():
    t = MusicTimeline()
    t.add_loudness(1.0, db(0.5))
    assert t.levels_at(1.2).bass > 0.5
    assert t.levels_at(2.0).bass == 0  # nothing new for a second: the music stopped
    assert t.has_music(1.5) and not t.has_music(10.0)


def test_spectrum_bins():
    centres = music.bin_centres(8, "log", 40, 16000)
    assert centres[0] < 160 < centres[2] and centres[-1] > 4000
    assert len(music.bin_centres(16, "mel", 20, 20000)) == 16


# ---------------------------------------------------------------------------- the looks

@pytest.mark.parametrize("mode", music.MODES)
def test_every_look_lights_up_on_a_beat_and_stays_in_range(mode):
    pts = np.array([[x, y, z] for x in (-0.4, 0, 0.4) for y in (0.1, 0.5, 0.9) for z in (-0.3, 0.3)])
    loud = music.colours(mode, pts, 0, Levels(bass=0.9, mid=0.7, treble=0.6, beat=1, beat_count=5, beat_age=0.05))
    assert loud.shape == (len(pts), 3)
    assert loud.min() >= 0 and loud.max() <= 1
    assert loud.max() > 0.3
    silent = music.colours(mode, pts, 0, music.SILENT)
    assert silent.max() <= 0.12


def test_frames_are_written_in_each_lights_own_format():
    c = np.array([[1.0, 0.5, 0.0]])
    assert music.encode(c, "rgb") == bytes([255, 128, 0])
    assert music.encode(c, "rgbw") == bytes([0, 255, 128, 0])
    assert music.encode(c, "aww") == bytes([217, 96, 0])
    assert music.encode(c, "rgb", order="GRB") == bytes([128, 255, 0])
    assert music.encode(c, "rgb", level=0.5) == bytes([128, 64, 0])
    assert music.lamp_colour("spectrum", (0, 0.15, 0), Levels(bass=1)) == (255, 38, 13, 255)


def test_music_shows_are_checked():
    lights = build_lights(music_show())
    assert [type(l).__name__ for l in lights] == ["WLEDLight", "TwinklyLight"]
    assert lights[1].delay == pytest.approx(0.45)
    bad = music_show()
    bad["lights"][0]["points"] = points(3)
    with pytest.raises(ValueError, match="points"):
        build_lights(bad)
    bad = music_show(mode="disco")
    with pytest.raises(ValueError, match="look"):
        build_lights(bad)
    bad = music_show()
    bad["lights"][1]["profile"] = "rgbw"
    with pytest.raises(ValueError, match="profile"):
        build_lights(bad)
    lamp = music_show()
    lamp["lights"].append({"kind": "ha_light", "entity_id": "light.lamp", "name": "Lamp"})
    with pytest.raises(ValueError, match="point"):
        build_lights(lamp)


# ---------------------------------------------------------------------------- following the music

class FakeFeed:
    def __init__(self):
        self.timeline = MusicTimeline()
        self.started = 0
        self.stopped = 0
        self.asked = []

    async def start(self):
        self.started += 1

    async def stop(self):
        self.stopped += 1

    def levels_at(self, at):
        self.asked.append(at)
        return self.timeline.levels_at(at)

    def has_music(self, now):
        return self.timeline.has_music(now, within=0.3)

    def trim(self, now):
        self.timeline.trim(now)

    def status(self):
        return {"state": "streaming"}


class MusicBackend(FakeBackend):
    def __init__(self):
        super().__init__()
        self.feed = FakeFeed()

    def music_feed(self):
        return self.feed


def play_music(feed: FakeFeed, start: float, seconds: float):
    for i in range(int(seconds / 0.025)):
        feed.timeline.add_loudness(start + i * 0.025, db(0.4))
    for i in range(int(seconds / 0.5)):
        feed.timeline.add_beat(start + i * 0.5)


async def test_lights_wait_for_music_follow_it_and_go_back_when_it_stops():
    backend = MusicBackend()
    player = Player(backend)
    player.music_hand_back_after = 0.4
    loop = asyncio.get_running_loop()
    await player.play(music_show())
    await asyncio.sleep(0.3)
    # No music yet: the lights are left as they are.
    assert backend.feed.started == 1
    assert not player.music_on and backend.udp == [] and backend.mode == "movie"
    play_music(backend.feed, loop.time(), 0.8)
    await asyncio.sleep(0.5)
    assert player.music_on and backend.mode == "rt"
    assert any(port == 4048 for _, port, _ in backend.udp)
    assert player.music_status() == {"state": "streaming", "following": True,
                                     "summary": "Following the music from Music Assistant."}
    # Music stopped: after the quiet spell the Twinkly goes back to its own effect and WLED leaves live mode.
    await asyncio.sleep(1.4)
    assert not player.music_on
    assert backend.mode == "movie"
    assert ("http://10.0.0.6/json/state", {"live": False}) in backend.http
    sent = len(backend.udp)
    await asyncio.sleep(0.2)
    assert len(backend.udp) == sent
    await player.stop()
    assert backend.feed.stopped == 1 and player.music_status() is None


async def test_each_light_is_drawn_for_when_it_shows_the_frame():
    backend = MusicBackend()
    player = Player(backend)
    loop = asyncio.get_running_loop()
    play_music(backend.feed, loop.time(), 3.0)
    await player.play(music_show())
    await asyncio.sleep(0.5)
    asked = list(backend.feed.asked)
    await player.stop()
    # Each tick asks for the strip (300 ms) then the tree (450 ms): 150 ms apart.
    gaps = [b - a for a, b in zip(asked[::2], asked[1::2])]
    assert gaps and all(g == pytest.approx(0.15, abs=0.01) for g in gaps)
    first_tick = asked[0] - loop.time()
    assert -0.5 < first_tick < 0.4


async def test_a_nudge_moves_every_light():
    backend = MusicBackend()
    player = Player(backend)
    loop = asyncio.get_running_loop()
    play_music(backend.feed, loop.time(), 2.0)
    await player.play(music_show(nudge_ms=-200))
    await asyncio.sleep(0.3)
    sent_at = loop.time()
    asked = backend.feed.asked[-2]
    await player.stop()
    assert asked - sent_at == pytest.approx(0.3 + 0.025 - 0.2, abs=0.06)


async def test_stopping_a_quiet_music_show_leaves_the_lights_alone():
    backend = MusicBackend()
    player = Player(backend)
    await player.play(music_show())
    await asyncio.sleep(0.1)
    await player.stop()
    assert backend.http == [] and backend.mode == "movie"


def test_saved_light_shows_still_play_from_their_loops():
    """A strand made for a loop show keeps reading its frames from the loop."""
    data = base64.b64encode(bytes(range(6)) * 2).decode()
    light = build_lights({"frames": 2, "lights": [{"kind": "wled", "host": "10.0.0.6", "led_count": 2, "data": data}]})[0]
    assert isinstance(light, StrandLight)
    light.ip = "10.0.0.6"
    assert light.packets(1)[0][10:] == bytes(range(6))
