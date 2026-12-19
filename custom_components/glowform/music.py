"""Music shows (#354): the room's lights follow what Music Assistant plays, in time with the speakers.

Music Assistant sends Glowform what the music does (loudness, low to high sound, beats) a moment before it
plays, each with the time it plays. `MusicTimeline` keeps that by time, so each light can be drawn for the
moment it will show the frame: the hub sends every light its frame early by that light's own delay.

`colours` is the app's Music mode (Party, Rise, Sweep, Spectrum, Burst) for a whole light at once.
Nothing in here imports Home Assistant or the Sendspin library, so it can be tested on its own.
"""

from __future__ import annotations

import bisect
import math
from dataclasses import dataclass
from typing import Any

import numpy as np

MODES = ("party", "rise", "sweep", "spectrum", "burst")

# Music Assistant's loudness and spectrum are decibels from -60 (0) to 0 (65535).
_DB_FLOOR = -60.0
# Below this (about -51 dB) a band counts as silent and nothing is amplified.
NOISE_FLOOR = 0.0028
# Shortest gap between two beats when they are picked out of sound peaks (about 270 a minute).
SHORTEST_BEAT_GAP = 0.22
# How long a beat's flash takes to fade, as on the phone.
BEAT_FADE = 0.16


def db_to_amplitude(value: int) -> float:
    """A 0...65535 decibel figure as amplitude, 0...1."""
    db = _DB_FLOOR + (max(0, min(65535, value)) / 65535.0) * -_DB_FLOOR
    return 0.0 if value <= 0 else 10.0 ** (db / 20.0)


def bin_centres(count: int, scale: str, f_min: float, f_max: float) -> list[float]:
    """The middle frequency of each spectrum bin."""
    if count <= 0:
        return []
    if scale == "lin":
        step = (f_max - f_min) / count
        return [f_min + step * (i + 0.5) for i in range(count)]
    if scale == "mel":
        def mel(f: float) -> float:
            return 2595.0 * math.log10(1 + f / 700.0)

        def hz(m: float) -> float:
            return 700.0 * (10 ** (m / 2595.0) - 1)

        lo, hi = mel(f_min), mel(f_max)
        step = (hi - lo) / count
        return [hz(lo + step * (i + 0.5)) for i in range(count)]
    lo, hi = math.log(max(1.0, f_min)), math.log(f_max)
    step = (hi - lo) / count
    return [math.exp(lo + step * (i + 0.5)) for i in range(count)]


@dataclass
class Levels:
    """What the music is doing at one moment, as the phone's Music mode sees it."""

    bass: float = 0.0
    mid: float = 0.0
    treble: float = 0.0
    beat: float = 0.0
    beat_count: int = 0
    beat_age: float = 10.0

    @property
    def loudness(self) -> float:
        return max(self.bass, self.mid, self.treble)


SILENT = Levels()


class MusicTimeline:
    """The music by the time it plays, on the hub's own clock (seconds, the event loop's time).

    Sound is levelled as it arrives (in the order it plays), like the phone's analyser: the loudest recent
    level sinks slowly and jumps up at once, and each band rises fast and falls gently. Beats come from Music
    Assistant's beat track when it has one, otherwise from its sound peaks.
    """

    keep_behind = 6.0      # seconds of the past kept
    stale_after = 0.5      # a sample older than this at the asked time no longer counts
    beat_track_lasts = 8.0  # a beat track counts while it has a beat this recent

    def __init__(self) -> None:
        self.clear()

    def clear(self) -> None:
        self.times: list[float] = []
        self.samples: list[tuple[float, float, float]] = []
        self.beats: list[float] = []
        self.peaks: list[float] = []
        self.beats_dropped = 0
        self.peaks_dropped = 0
        self.last_beat_track: float | None = None
        self._peak = 0.0
        self._level = (0.0, 0.0, 0.0)
        self._last_time: float | None = None
        self.bins: list[float] = []

    # ------------------------------------------------------------------ feeding

    def set_spectrum(self, count: int, scale: str, f_min: float, f_max: float) -> None:
        self.bins = bin_centres(count, scale, f_min, f_max)

    def add_spectrum(self, at: float, values: list[int]) -> None:
        """One spectrum frame: bass below 160 Hz, middle 400 Hz to 4 kHz, treble above 4 kHz."""
        amps = [db_to_amplitude(v) for v in values]
        if len(amps) != len(self.bins) or not amps:
            return

        def band(lo: float, hi: float) -> float:
            picked = [a for a, f in zip(amps, self.bins) if lo <= f < hi]
            if not picked:  # a coarse spectrum: the nearest bin
                centre = math.sqrt(max(lo, 20.0) * min(hi, 20000.0))
                picked = [min(zip(amps, self.bins), key=lambda af: abs(math.log(af[1] / centre)))[0]]
            return math.sqrt(sum(a * a for a in picked) / len(picked))

        # Music carries less energy higher up, so the upper bands get a lift to sit level with the bass.
        self._add(at, band(0, 160), band(400, 4000) * 1.3, band(4000, 1e9) * 3.0)

    def add_loudness(self, at: float, value: int) -> None:
        """Loudness only (when the server sends no spectrum): every band follows it."""
        if self.bins:
            return
        a = db_to_amplitude(value)
        self._add(at, a, a, a)

    def _add(self, at: float, bass: float, mid: float, treble: float) -> None:
        dt = 0.02 if self._last_time is None else max(0.0, min(0.5, at - self._last_time))
        if self._last_time is not None and at < self._last_time - 1.0:
            dt = 0.02  # time went back (a seek): carry on from here
        self._last_time = at
        self._peak = max(bass, mid, treble, self._peak * math.exp(-dt * 0.14))

        def levelled(v: float) -> float:
            if v <= NOISE_FLOOR:
                return 0.0
            return min(1.0, v / max(self._peak, NOISE_FLOOR * 4))

        def follow(current: float, target: float) -> float:
            time = 0.012 if target > current else 0.14
            return current + (target - current) * min(1.0, dt / time)

        self._level = tuple(follow(c, levelled(v)) for c, v in zip(self._level, (bass, mid, treble)))
        i = bisect.bisect_right(self.times, at)
        self.times.insert(i, at)
        self.samples.insert(i, self._level)

    def add_beat(self, at: float) -> None:
        bisect.insort(self.beats, at)
        self.last_beat_track = max(at, self.last_beat_track or at)

    def add_peak(self, at: float) -> None:
        """A sound peak (onset). Used as the beat when no beat track arrives."""
        i = bisect.bisect_right(self.peaks, at)
        before = self.peaks[i - 1] if i else None
        after = self.peaks[i] if i < len(self.peaks) else None
        if (before is not None and at - before < SHORTEST_BEAT_GAP) or (
            after is not None and after - at < SHORTEST_BEAT_GAP
        ):
            return
        self.peaks.insert(i, at)

    def clear_from(self, at: float | None) -> None:
        """A seek or a skip: everything from `at` on is dropped (all of it when None)."""
        if at is None:
            dropped_beats = self.beats_dropped + len(self.beats)
            dropped_peaks = self.peaks_dropped + len(self.peaks)
            self.clear()
            # Beat numbers only go up, so colours keep moving on after a skip.
            self.beats_dropped, self.peaks_dropped = dropped_beats, dropped_peaks
            return
        i = bisect.bisect_left(self.times, at)
        del self.times[i:], self.samples[i:]
        del self.beats[bisect.bisect_left(self.beats, at):]
        del self.peaks[bisect.bisect_left(self.peaks, at):]
        self._last_time = self.times[-1] if self.times else None

    def trim(self, now: float) -> None:
        """Forget what played more than `keep_behind` seconds ago."""
        cut = now - self.keep_behind
        i = bisect.bisect_left(self.times, cut)
        if i > 1:  # keep one sample before the cut, so the level just after it is known
            del self.times[: i - 1], self.samples[: i - 1]
        i = bisect.bisect_left(self.beats, cut)
        if i > 1:
            self.beats_dropped += i - 1
            del self.beats[: i - 1]
        i = bisect.bisect_left(self.peaks, cut)
        if i > 1:
            self.peaks_dropped += i - 1
            del self.peaks[: i - 1]

    # ------------------------------------------------------------------ reading

    def has_music(self, now: float, within: float = 3.0) -> bool:
        """Whether music is playing around `now` (sound from `within` seconds ago up to ahead of now)."""
        if not self.times:
            return False
        newest = self.times[-1]
        return newest >= now - within and any(max(s) > 0.02 for s in self.samples[-50:])

    def levels_at(self, at: float) -> Levels:
        """The music at time `at` (when a light will show its frame)."""
        i = bisect.bisect_right(self.times, at)
        if i == 0 or at - self.times[i - 1] > self.stale_after:
            bass = mid = treble = 0.0
        else:
            bass, mid, treble = self.samples[i - 1]
        use_track = self.last_beat_track is not None and self.last_beat_track >= at - self.beat_track_lasts
        beats, dropped = (self.beats, self.beats_dropped) if use_track else (self.peaks, self.peaks_dropped)
        j = bisect.bisect_right(beats, at)
        count = dropped + j
        age = at - beats[j - 1] if j else 10.0
        beat = math.exp(-age / BEAT_FADE) if age < 2.0 else 0.0
        return Levels(bass=bass, mid=mid, treble=treble, beat=beat, beat_count=count, beat_age=min(age, 10.0))


# ---------------------------------------------------------------------------
# Looks (the app's MusicShow, for a whole light at once)
# ---------------------------------------------------------------------------

def _fract(x):
    return x - np.floor(x)


def _hsv(h, s, v):
    """HSV to RGB like the app's ShaderEngine.hsv; h, s, v may be arrays. Returns an (..., 3) array."""
    h = np.asarray(h, dtype=np.float64)
    hh = _fract(h) * 6.0
    c = v * s
    x = c * (1.0 - np.abs(np.mod(hh, 2.0) - 1.0))
    m = v - c
    sector = np.floor(hh).astype(int)
    zero = np.zeros_like(hh)
    c = np.broadcast_to(c, hh.shape)
    x = np.broadcast_to(x, hh.shape)
    r = np.select([sector == 0, sector == 1, sector == 2, sector == 3, sector == 4], [c, x, zero, zero, x], c)
    g = np.select([sector == 0, sector == 1, sector == 2, sector == 3, sector == 4], [x, c, c, x, zero], zero)
    b = np.select([sector == 0, sector == 1, sector == 2, sector == 3, sector == 4], [zero, zero, x, c, c], x)
    return np.stack([r + m, g + m, b + m], axis=-1)


def _glitter_pick(index, beat_count):
    return _fract(np.sin(index * 12.9898 + beat_count * 4.1) * 43758.547)


def colours(mode: str, points: np.ndarray, index_offset: int, lv: Levels) -> np.ndarray:
    """Each LED's colour, channels 0...1, as an (N, 3) array. `points` is (N, 3) in the room's effect space:
    height 0...1 from the floor, left-right and front-back centred on the room."""
    n = len(points)
    if n == 0:
        return np.zeros((0, 3))
    x, y, z = points[:, 0], points[:, 1], points[:, 2]
    index = np.arange(index_offset, index_offset + n, dtype=np.float64)
    hue = _fract(lv.beat_count * 0.13)

    if mode == "rise":
        top = lv.bass * 1.05
        fill = np.clip((top - y) / 0.10 + 0.5, 0, 1)
        c = _hsv(_fract(0.02 + 0.10 * y + hue * 0.5), 0.9, 1.0) * (fill * (0.35 + 0.65 * lv.bass))[:, None]
        sparkle = (y > 0.5) & (_glitter_pick(index, lv.beat_count) < lv.treble * 0.35)
        c = c + sparkle[:, None] * (lv.treble * 0.9)
        return np.minimum(c + lv.beat * 0.10, 1.0)

    if mode == "sweep":
        across = lv.beat_count % 4 < 2
        forward = lv.beat_count % 2 == 0
        along = (x if across else z) + 0.5
        travel = min(1.4, lv.beat_age / 0.32)
        head = travel - 0.2 if forward else 1.2 - travel
        d = (along - head) / 0.16
        band = np.exp(-d * d)
        glow = 0.06 + 0.22 * lv.mid
        return _hsv(np.full(n, hue), 0.95, 1.0) * np.minimum(1.0, band + glow)[:, None]

    if mode == "spectrum":
        low = np.maximum(0, 1 - np.abs(y - 0.15) / 0.30)
        middle = np.maximum(0, 1 - np.abs(y - 0.50) / 0.30)
        high = np.maximum(0, 1 - np.abs(y - 0.85) / 0.30)
        c = (np.array([1.0, 0.15, 0.05]) * (low * lv.bass)[:, None]
             + np.array([0.1, 1.0, 0.25]) * (middle * lv.mid)[:, None]
             + np.array([0.15, 0.35, 1.0]) * (high * lv.treble)[:, None])
        return np.minimum(c, 1.0)

    if mode == "burst":
        from_centre = np.sqrt(x * x + ((y - 0.5) * 0.8) ** 2 + z * z)
        radius = lv.beat_age / 0.45 * 0.9
        d = (from_centre - radius) / 0.13
        ring = np.exp(-d * d) * max(0.0, 1 - lv.beat_age / 0.6)
        glow = 0.05 + 0.25 * lv.bass
        return _hsv(np.full(n, hue), 0.9, 1.0) * np.minimum(1.0, ring + glow)[:, None]

    # party
    top = 0.25 + lv.bass * 0.85
    fill = np.clip((top - y) / 0.12 + 0.5, 0, 1)
    c = _hsv(_fract(hue + 0.18 * y), 0.95, 1.0) * (fill * (0.10 + 0.90 * max(lv.bass, lv.mid * 0.7)))[:, None]
    across = lv.beat_count % 4 < 2
    forward = lv.beat_count % 2 == 0
    along = (x if across else z) + 0.5
    travel = min(1.4, lv.beat_age / 0.30)
    head = travel - 0.2 if forward else 1.2 - travel
    d = (along - head) / 0.15
    c = c + _hsv(_fract(hue + 0.5), 0.55, 1.0) * (np.exp(-d * d) * 0.9)[:, None]
    sparkle = _glitter_pick(index, lv.beat_count) < lv.treble * 0.25
    c = c + sparkle[:, None] * (lv.treble * 0.8)
    return np.minimum(c, 1.0)


def encode(c: np.ndarray, profile: str, level: float = 1.0, order: str | None = None) -> bytes:
    """Colours as the light's own bytes: RGB, Twinkly RGBW (W, R, G, B) or Gold AWW (amber, warm, cool),
    as the app's MusicShow.renderFrame writes them. `order` (such as "GRB" or "GRBW") puts a pixel
    controller's channels in its own order."""
    c = np.clip(c * level, 0.0, 1.0)
    if profile == "aww":
        out = np.stack([c[:, 0] * 0.85, c[:, 1] * 0.75, c[:, 2] * 0.95], axis=-1)
    elif order:
        channel = {"R": c[:, 0], "G": c[:, 1], "B": c[:, 2], "W": np.zeros(len(c))}
        out = np.stack([channel[k] for k in order], axis=-1)
    elif profile == "rgbw":
        out = np.concatenate([np.zeros((len(c), 1)), c], axis=1)
    else:
        out = c
    return np.rint(np.clip(out, 0.0, 1.0) * 255.0).astype(np.uint8).tobytes()


def lamp_colour(mode: str, point: tuple[float, float, float], lv: Levels) -> tuple[int, int, int, int]:
    """One lamp's colour as [r, g, b, brightness], 0...255."""
    c = colours(mode, np.array([point], dtype=np.float64), 0, lv)[0]
    peak = float(max(c))
    if peak < 0.01:
        return 0, 0, 0, 0
    r, g, b = (int(round(v / peak * 255)) for v in c)
    return r, g, b, int(round(peak * 255))


def check_music_show(show: dict[str, Any]) -> None:
    """Raises ValueError when a music show is malformed."""
    if show.get("mode", "party") not in MODES:
        raise ValueError(f"unknown music look {show.get('mode')!r}")
    nudge = show.get("nudge_ms", 0)
    if not isinstance(nudge, (int, float)) or not -2000 <= nudge <= 2000:
        raise ValueError("nudge_ms out of range")
