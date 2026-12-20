"""
wheel_audio.py — the sound of the flapper on the pegs.

A real prize wheel is heard before it is seen: a rattle that slows into
countable clicks, then single heavy ticks, then the last one it fails to clear.
That sound is most of what makes a spin feel physical, and it carries real
information — the audience hears the wheel slowing.

Every click here comes from an actual collision in the simulation, at the
moment it happened, at a loudness set by how hard the flapper was struck
(the relative normal velocity at the contact, in m/s). Nothing is looped or
scheduled on a timer, so the rhythm IS the physics.

The clicks are synthesised once at start-up — no audio files ship with the app:
a short bright transient (the leather tongue snapping off the steel peg), a
resonant body (the pin ringing) and a dull thump (the wheel's own wood), with
a few variants so a fast spin does not sound like a machine gun. They play
through a small pool of QSoundEffect voices so fast strikes can overlap, and
every voice is registered with the AudioRouter, so the clicks move to the
headphones along with the video sound.
"""

from __future__ import annotations

import math
import os
import random
import struct
import tempfile
import time
import wave
from typing import List, Optional

from PyQt6.QtCore import QObject, QUrl
from PyQt6.QtMultimedia import QSoundEffect

SAMPLE_RATE = 44100
VARIANTS = 5
VOICES_PER_VARIANT = 3
MIN_GAP = 0.014          # s; strikes closer than this merge into one click
SILENT_BELOW = 0.006     # m/s; a contact that begins at rest (the flapper
                         # settling onto a peg) makes no sound
_CACHE_VERSION = 2


def _synth_click(seed: int) -> List[int]:
    """One flapper strike as 16-bit mono PCM."""
    rng = random.Random(seed)
    tick_f = rng.uniform(2900.0, 3900.0)       # leather snap
    ring_f = rng.uniform(1150.0, 1500.0)       # steel pin
    body_f = rng.uniform(330.0, 470.0)         # wheel body
    tick_tau = rng.uniform(0.0016, 0.0026)
    ring_tau = rng.uniform(0.0045, 0.0075)
    body_tau = rng.uniform(0.0080, 0.0120)
    phase = rng.uniform(0.0, math.pi)
    n = int(SAMPLE_RATE * 0.060)
    out = []
    peak = 1e-9
    raw = []
    for i in range(n):
        t = i / SAMPLE_RATE
        v = (0.55 * math.exp(-t / tick_tau) * math.sin(2 * math.pi * tick_f * t)
             + 0.32 * math.exp(-t / ring_tau) * math.sin(2 * math.pi * ring_f * t + phase)
             + 0.50 * math.exp(-t / body_tau) * math.sin(2 * math.pi * body_f * t))
        if t < 0.0018:                                    # contact noise
            v += rng.uniform(-1.0, 1.0) * 0.45 * (1.0 - t / 0.0018)
        v *= min(1.0, t / 0.00025)                        # no DC click at 0
        raw.append(v)
        peak = max(peak, abs(v))
    scale = 0.92 * 32767.0 / peak
    for v in raw:
        out.append(int(max(-32767, min(32767, v * scale))))
    return out


def _cache_dir() -> str:
    base = os.path.join(tempfile.gettempdir(), "spinsync_audio")
    os.makedirs(base, exist_ok=True)
    return base


def _ensure_samples() -> List[str]:
    paths = []
    folder = _cache_dir()
    for k in range(VARIANTS):
        path = os.path.join(folder, f"peg_click_v{_CACHE_VERSION}_{k}.wav")
        if not os.path.isfile(path) or os.path.getsize(path) < 1000:
            pcm = _synth_click(9000 + k * 7919)
            tmp = path + ".tmp"
            with wave.open(tmp, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(SAMPLE_RATE)
                w.writeframes(struct.pack(f"<{len(pcm)}h", *pcm))
            os.replace(tmp, path)
        paths.append(path)
    return paths


def loudness(impact_speed: float) -> float:
    """Impact speed (m/s at the contact) -> 0..1 loudness.

    The rim passes the flapper at roughly 9 m/s at full speed and a few
    centimetres a second in the final crawl. Perceived loudness follows a
    power law, so the last slow ticks stay audible instead of vanishing.
    """
    s = max(0.0, float(impact_speed))
    return max(0.0, min(1.0, 0.14 + 0.86 * (s / 4.5) ** 0.65))


class TickPlayer(QObject):
    """A small polyphonic voice pool for peg strikes."""

    def __init__(self, cfg, router=None, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.router = router
        self._voices: List[List[QSoundEffect]] = []
        self._next: List[int] = []
        self._last = 0.0
        self._rng = random.Random()
        self.ok = False
        try:
            paths = _ensure_samples()
        except OSError as ex:
            print(f"[Audio] Could not prepare the peg click sound: {ex}")
            return
        for path in paths:
            group = []
            for _ in range(VOICES_PER_VARIANT):
                fx = QSoundEffect(self)
                fx.setSource(QUrl.fromLocalFile(path))
                fx.setLoopCount(1)
                if router is not None:
                    router.attach(fx)
                group.append(fx)
            self._voices.append(group)
            self._next.append(0)
        self.ok = bool(self._voices)

    def enabled(self) -> bool:
        ws = self.cfg.wheel
        return (self.ok and bool(getattr(ws, "tick_sound", True))
                and not bool(getattr(self.cfg.ui, "muted", False)))

    def strike(self, impact_speed: float) -> None:
        """Play one click for a collision of the given impact speed."""
        if not self.enabled() or impact_speed < SILENT_BELOW:
            return
        now = time.perf_counter()
        if now - self._last < MIN_GAP:
            return
        self._last = now
        volume = (loudness(impact_speed)
                  * max(0.0, min(1.0, float(getattr(self.cfg.wheel, "tick_volume", 0.7))))
                  * max(0.0, min(1.0, float(getattr(self.cfg.ui, "volume", 1.0)))))
        if volume <= 0.003:
            return
        variant = self._rng.randrange(len(self._voices))
        group = self._voices[variant]
        idx = self._next[variant]
        self._next[variant] = (idx + 1) % len(group)
        fx = group[idx]
        try:
            fx.setVolume(volume)
            fx.play()
        except RuntimeError:
            pass


# ---------------------------------------------------------------- module hook
# One player for the whole app. The wheel widgets call strike(); when nothing
# has been installed (tests, the fairness worker) every call is a no-op.
_player: Optional[TickPlayer] = None


def install(cfg, router=None, parent=None) -> Optional[TickPlayer]:
    global _player
    try:
        _player = TickPlayer(cfg, router, parent)
    except Exception as ex:                              # noqa: BLE001
        print(f"[Audio] Peg clicks disabled: {ex}")
        _player = None
    return _player


def strike(impact_speed: float) -> None:
    if _player is not None:
        _player.strike(impact_speed)
