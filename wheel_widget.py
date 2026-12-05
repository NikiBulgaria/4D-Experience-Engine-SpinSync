"""
wheel_widget.py — the prize wheel: rendering, timing, sound, and the winner call.

The simulation lives next door in wheel_physics.py, which knows nothing about
Qt. This file draws the wheel, feeds it real elapsed time, plays the flapper's
clicks, and turns "the wheel came to rest at 214.7 degrees" into "slice 3 won".

THE ONE RULE
============
Every call to `spin()` produces exactly one `spin_ended`, always, within
`spin_time_limit`. There is no input, no ordering and no failure that leads to
zero results or two.

That rule is the whole reason this file was rewritten. The old widget began its
spin with:

    def spin_physics(self):
        if self.is_spinning or not self.pieces:
            return

so a spin requested while the previous one was still turning was silently
dropped. Three independent guarantees now:

  * `spin()` never refuses. Anything in flight is abandoned and a fresh spin
    starts immediately.
  * One result per spin, enforced by a token. A late result from an abandoned
    spin is discarded instead of being delivered to the wrong question.
  * A second, independent QTimer force-settles the wheel if the frame timer has
    not produced a result by the deadline — so even a stopped or starved frame
    timer cannot hang the show.

Two outcome models, both fed from the OS cryptographic pool:

  physics  The rigid body is integrated to a standstill and whatever sits under
           the pointer wins.
  draw     The winner is drawn first from the exact chance weights, then the
           wheel follows a physically shaped path onto it (push, coast-down
           under friction and air drag, and sometimes a rock back off the last
           peg) — see wheel_physics.DrawMotion.

WHAT MAKES IT LOOK AND SOUND REAL
=================================
  * Frames are driven by a PRECISE timer. Windows' default coarse timers snap
    to its 15.6 ms tick, so a "16 ms" timer alternated between 15.6 and 31.2 ms
    and the wheel visibly judddered — a stutter the eye reads as stepping.
  * Motion blur. A camera or an eye integrates over time; a fast wheel smears.
    Several sub-frame samples of the face are averaged, spanning the motion
    since the last frame, so speed reads as speed instead of as a strobe.
  * Every peg strike clicks, at the moment the solver resolved it and as loud
    as the impact was hard (wheel_audio.py).
  * Lighting that does not rotate: a soft key light and a rim vignette over a
    face that does, a metal frame, a drop shadow, and marquee bulbs that idle,
    chase with the wheel's speed while it spins, and flash the winner's colour.

Slice geometry is imported from wheel_physics rather than duplicated here. When
the drawing and the winner logic disagree about where a slice starts, the wheel
lies, and that is a very hard bug to see.
"""

from __future__ import annotations

import math
import time
from typing import List, Optional, Tuple

from PyQt6.QtCore import QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (QBrush, QColor, QFont, QFontMetricsF, QLinearGradient,
                         QPainter, QPainterPath, QPen, QPixmap, QPolygonF,
                         QRadialGradient)
from PyQt6.QtWidgets import QSizePolicy, QWidget

import wheel_audio
import wheel_physics as wp
from config import WheelSettings
from rng import entropy
from wheel_physics import angle_to_index, index_to_angle, slice_bounds

FLASH_SECONDS = 2.2
FRAME_MS = 16
IDLE_FRAME_MS = 110          # attract-mode bulbs, cheap
BULBS = 24
GEOM = 1.17                  # radius budget: face 1.0, rim, bulbs, flapper pin


def _wrap180(d: float) -> float:
    return (d + 180.0) % 360.0 - 180.0


class WheelWidget(QWidget):
    spin_ended = pyqtSignal(int)                 # onSpinEnd(winnerIndex)
    spin_started = pyqtSignal()

    def __init__(self, settings: WheelSettings, parent=None):
        super().__init__(parent)
        self.ws = settings
        self.pieces: List[Tuple[str, float]] = []     # (label, chance)
        self._colors: List[QColor] = []
        self._bounds: List[Tuple[float, float]] = []
        self._pending_pieces = None

        self.sim = wp.new_sim()
        self.sim.hits = []           # the click track (see wheel_physics)
        self._phase = "idle"        # idle | physics | draw | resting
        self._mode_last = "physics"
        self._token = 0             # bumped on every spin; stale results ignored
        self._reported = True       # has THIS spin already emitted its result?
        self._rest_left = 0.0       # seconds still to hold before announcing
        self._pending_winner = -1
        self._face = None           # cached wheel face, rotated each frame
        self._face_key = None
        self._layers: dict = {}     # static frame / lighting pixmaps
        self._spin_weights: List[float] = []
        self._motion: Optional[wp.DrawMotion] = None
        self._draw_winner = 0
        self._draw_elapsed = 0.0
        self._draw_prev = 0.0       # unwrapped angle last frame (draw mode)
        self._draw_phase = 0.0      # peg phase used by the draw-mode clicks
        self._draw_slot = 0
        self._draw_spacing = 7.5
        self._flap_angle = 0.0      # degrees, the flapper in draw mode
        self._flick_amp = 0.0
        self._flick_t = 1.0
        self._winner_flash: Optional[int] = None
        self._flash_t = 0.0
        self._last_t = time.monotonic()
        self._prev_angle = self.sim.angle
        self._frame_delta = 0.0     # degrees moved since the previous frame
        self._chase = 0.0           # marquee position, in bulbs
        self._idle_t = 0.0

        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(FRAME_MS)
        self._timer.timeout.connect(self._tick)

        self._idle_timer = QTimer(self)
        self._idle_timer.setInterval(IDLE_FRAME_MS)
        self._idle_timer.timeout.connect(self._idle_tick)

        # Independent of the frame timer on purpose. If _tick stops being
        # delivered for any reason at all, this still lands and still produces a
        # result, so the show can never wait forever on a wheel.
        self._deadline = QTimer(self)
        self._deadline.setSingleShot(True)
        self._deadline.timeout.connect(self._deadline_hit)

        self.setSizePolicy(QSizePolicy.Policy.Expanding,
                           QSizePolicy.Policy.Expanding)
        self.setMinimumSize(240, 240)
        self._sync_idle_timer()

    # ------------------------------------------------------------ configuration
    @property
    def rotation(self) -> float:
        return self.sim.angle

    @property
    def is_spinning(self) -> bool:
        """True until the result has actually gone out — the settle hold counts,
        so nothing treats the wheel as finished while it is still on screen
        waiting to announce."""
        return self._phase != "idle"

    @property
    def settle_hold(self) -> float:
        """How long the wheel is left visibly at rest before the winner goes out.

        Holding for a beat puts the events in the order the audience expects:
        it stops, the slice lights up, then the show moves on.
        """
        return max(0.0, min(5.0, float(getattr(self.ws, "settle_hold", 0.7))))

    @property
    def spin_time_limit(self) -> float:
        """The longest a spin can possibly last. A real guarantee, not a hope:
        the simulation brakes into it and force-settles at it, and the show
        sizes its watchdog from the same number so the two cannot disagree."""
        return max(5.0, float(getattr(self.ws, "spin_time_limit", 14.0)))

    def set_settings(self, ws: WheelSettings):
        self.ws = ws
        self._rebuild_colors()
        self._face = None
        self._sync_idle_timer()
        self.update()

    def set_pieces(self, pieces: List[Tuple[str, float]]):
        """Rebuild the slices. Refused mid-spin: moving the slice boundaries
        under a wheel that is already turning makes the announced winner
        disagree with what the audience can see under the pointer."""
        if self.is_spinning:
            self._pending_pieces = list(pieces)
            return
        self._apply_pieces(pieces)

    def _apply_pieces(self, pieces):
        clean = [(str(lbl), max(0.0, float(w))) for lbl, w in pieces]
        if clean and sum(w for _, w in clean) <= 0.0:
            clean = [(lbl, 1.0) for lbl, _ in clean]
        self.pieces = clean
        self._bounds = slice_bounds([w for _, w in clean])
        self._pending_pieces = None
        self._rebuild_colors()
        self._face = None
        self.update()

    def weights(self) -> List[float]:
        return [w for _, w in self.pieces]

    def _rebuild_colors(self):
        palette = [QColor(c) for c in (self.ws.colors or ["#3498db"])]
        palette = [c if c.isValid() else QColor("#3498db") for c in palette]
        assigned: List[int] = []
        out: List[QColor] = []
        n = len(self.pieces)
        for i in range(n):
            idx = self._unique_color_index(i, n, assigned, len(palette))
            assigned.append(idx)
            out.append(palette[idx])
        self._colors = out

    @staticmethod
    def _unique_color_index(i: int, total: int, prev: List[int],
                            ncolors: int) -> int:
        """Avoid matching the previous slice and, for the last slice, the first
        one, so no two neighbours share a colour."""
        if ncolors <= 1:
            return 0
        for k in range(ncolors):
            cand = (i + k) % ncolors
            conflict = False
            if i > 0 and cand == prev[i - 1]:
                conflict = True
            if i == total - 1 and prev and cand == prev[0]:
                conflict = True
            if not conflict:
                return cand
        return i % ncolors

    # ------------------------------------------------------------------ spinning
    def spin(self) -> bool:
        """Start a spin. Always starts. Returns False only when there is
        genuinely nothing to spin, and in that case reports a result anyway so
        the caller is never left waiting."""
        entropy.set_mode(getattr(self.ws, "entropy", "system"))

        if self._pending_pieces is not None and not self.is_spinning:
            self._apply_pieces(self._pending_pieces)
        self._abandon_any_spin()
        if self._pending_pieces is not None:
            self._apply_pieces(self._pending_pieces)
        if not self.pieces:
            # Nothing to land on. Say so immediately instead of leaving the
            # show to discover it via a twenty-second watchdog.
            self._token += 1
            self._reported = False
            self._phase = "idle"
            self._finish(-1)
            return False

        self._token += 1
        self._reported = False
        self._winner_flash = None
        self._spin_weights = self.weights()

        if getattr(self.ws, "outcome_mode", "physics") == "draw":
            self._begin_draw()
        else:
            self._begin_physics()

        self._last_t = time.monotonic()
        self._prev_angle = self.sim.angle
        self._frame_delta = 0.0
        if not self._timer.isActive():
            self._timer.start()
        self._sync_idle_timer()
        # Belt and braces: an independent deadline that does not depend on the
        # frame timer being delivered at all.
        self._deadline.start(int((self.spin_time_limit + self.settle_hold
                                  + 2.0) * 1000))
        self.spin_started.emit()
        return True

    def _abandon_any_spin(self):
        """Drop whatever is in flight without reporting it."""
        self._deadline.stop()
        self.sim.force_settle()
        self._motion = None
        self._phase = "idle"
        self._rest_left = 0.0
        self._reported = True

    def _begin_physics(self):
        self.sim.launch(self.ws)
        self._phase = "physics"
        self._mode_last = "physics"

    def _begin_draw(self):
        ws = self.ws
        winner = entropy.weighted_index(self._spin_weights)
        # Land somewhere inside the slice rather than dead centre, so the wheel
        # does not visibly park on the identical spot every time it picks the
        # same answer -- which is exactly how someone spots a pre-drawn result.
        inset = entropy.uniform(0.18, 0.82)
        final = index_to_angle(winner, self._spin_weights, inset)
        turns = entropy.randint(int(getattr(ws, "draw_min_turns", 3)),
                                int(getattr(ws, "draw_max_turns", 7)))
        start = self.sim.angle % 360.0
        lo = float(getattr(ws, "draw_min_time", 4.0))
        hi = float(getattr(ws, "draw_max_time", 9.0))
        duration = max(0.8, min(self.spin_time_limit - 0.5,
                                entropy.uniform(min(lo, hi), max(lo, hi))))
        # A real wheel is shoved either way.
        direction = 1 if entropy.random() < 0.5 else -1
        if direction > 0:
            travel = (final - start) % 360.0 + 360.0 * max(1, turns)
        else:
            travel = -((start - final) % 360.0 + 360.0 * max(1, turns))

        # Sometimes it climbs one more peg, fails, and rolls back. The overshoot
        # never reaches the slice edge, so the slice under the pointer at rest
        # is still the one that was drawn.
        bounds = slice_bounds(self._spin_weights)
        lo_b, hi_b = bounds[winner] if 0 <= winner < len(bounds) else (0.0, 360.0)
        target = lo_b + (hi_b - lo_b) * max(0.02, min(0.98, inset))
        # Clockwise wheel motion moves the pointer towards the slice's low edge.
        room = (target - lo_b) if direction > 0 else (hi_b - target)
        pegs, peg_phase = self._peg_geometry()
        spacing = 360.0 / pegs
        overshoot = 0.0
        if entropy.random() < 0.6:
            overshoot = min(spacing * entropy.uniform(0.25, 0.6), room * 0.55)
        push = entropy.uniform(float(getattr(ws, "min_spin_time", 0.35)),
                               float(getattr(ws, "max_spin_time", 0.8)))

        self._motion = wp.DrawMotion(start, travel, duration, push,
                                     max(0.0, overshoot), entropy)
        self._draw_winner = winner
        self._draw_elapsed = 0.0
        self._draw_prev = start
        self._draw_phase = peg_phase
        self._draw_spacing = spacing
        self._draw_slot = math.floor((start + peg_phase) / spacing)
        self.sim.force_settle()
        self.sim.angle = start
        self._phase = "draw"
        self._mode_last = "draw"

    def reset_spin_state(self):
        """External interruption. Never leaves the wheel reporting 'spinning'."""
        self._abandon_any_spin()
        self._winner_flash = None
        self._timer.stop()
        self._frame_delta = 0.0
        self._sync_idle_timer()
        self.update()

    def flash_winner(self, index: int):
        self._winner_flash = index
        self._flash_t = 0.0
        # Without this the clock could still hold a timestamp from the previous
        # spin and the flash would burn through its whole animation in one frame.
        self._last_t = time.monotonic()
        if not self._timer.isActive():
            self._timer.start()

    # ------------------------------------------------------------ frame loop
    def _tick(self):
        """Advance by however much real time has actually passed.

        Windows throttles timers for windows that are not in front, so a naive
        `dt = 16 ms` stretched a six second spin into half a minute of wall
        clock. The simulation takes real seconds and chops them into its own
        fixed substeps, so a spin takes the same time and follows the same kind
        of path whether the window has focus or not.
        """
        now = time.monotonic()
        dt = now - self._last_t
        self._last_t = now
        if dt <= 0.0:
            return
        dt = min(dt, 1.0)                    # returning from a long freeze

        if self._phase == "physics":
            settled = self.sim.advance(dt)
            self._play_hits()
            if settled:
                self._begin_rest(self._winner_at_rest())
        elif self._phase == "draw":
            self._advance_draw(dt)
        elif self._phase == "resting":
            self._rest_left -= dt
            if self._rest_left <= 0.0:
                self._finish(self._pending_winner)

        # how far the face moved this frame: motion blur and the marquee
        delta = _wrap180(self.sim.angle - self._prev_angle)
        self._prev_angle = self.sim.angle
        self._frame_delta = delta if self._phase in ("physics", "draw") else 0.0
        bulb_step = 360.0 / BULBS
        self._chase += min(abs(delta) / bulb_step, 14.0 * dt)

        if self._flick_t < 1.0:
            self._flick_t += dt

        if self._winner_flash is not None:
            self._flash_t += dt
            if self._flash_t > FLASH_SECONDS:
                self._winner_flash = None

        if self._phase == "idle" and self._winner_flash is None:
            self._timer.stop()
            self._frame_delta = 0.0
            self._sync_idle_timer()
        self.update()

    def _idle_tick(self):
        """Attract mode: the bulbs breathe slowly while nothing is happening."""
        if self._timer.isActive():
            return
        self._idle_t += IDLE_FRAME_MS / 1000.0
        self.update()

    def _sync_idle_timer(self):
        want = (bool(getattr(self.ws, "rim_lights", True))
                and not self._timer.isActive())
        if want and not self._idle_timer.isActive():
            self._idle_timer.start()
        elif not want and self._idle_timer.isActive():
            self._idle_timer.stop()

    def _play_hits(self):
        hits = self.sim.hits
        if not hits:
            return
        strongest = max(s for _t, s in hits)
        hits.clear()
        wheel_audio.strike(strongest)

    def _advance_draw(self, dt: float):
        motion = self._motion
        if motion is None:
            self._begin_rest(self._draw_winner)
            return
        self._draw_elapsed += dt
        angle = motion.angle_at(self._draw_elapsed)
        moved = angle - self._draw_prev
        self._draw_prev = angle
        self.sim.angle = angle % 360.0

        # pegs passing the flapper: a click, and a flick of the arm
        spacing = self._draw_spacing
        slot = math.floor((angle + self._draw_phase) / spacing)
        speed_deg = abs(moved) / max(1e-4, dt)
        if slot != self._draw_slot:
            self._draw_slot = slot
            if speed_deg > 2.0:
                wheel_audio.strike(speed_deg * wp._DEG * wp.PEG_RING * 0.6)
                self._flick_amp = math.copysign(
                    min(34.0, 9.0 + 0.035 * speed_deg), moved)
                self._flick_t = 0.0
        # The approaching peg leans on the arm before it slips past.
        frac = ((angle + self._draw_phase) / spacing) % 1.0
        ahead = frac if moved >= 0 else 1.0 - frac
        lean = max(0.0, (ahead - 0.70) / 0.30) * 20.0
        lean = math.copysign(lean, moved) if speed_deg > 1.0 else 0.0
        t = self._flick_t
        spring = (self._flick_amp * math.exp(-t / 0.055)
                  * math.cos(2.0 * math.pi * t / 0.10)) if t < 1.0 else 0.0
        self._flap_angle = lean + spring

        if motion.finished(self._draw_elapsed):
            self.sim.angle = motion.angle_at(motion.main_time
                                             + motion.rock_time + 1.0) % 360.0
            self._flap_angle = 0.0
            self._begin_rest(self._draw_winner)

    def _begin_rest(self, winner: int):
        """The wheel has stopped. Let it sit there for a moment first."""
        self.sim.force_settle()
        self._motion = None
        self._pending_winner = winner
        self._rest_left = self.settle_hold
        self._phase = "resting"
        if self._rest_left <= 0.0:
            self._finish(winner)

    def _deadline_hit(self):
        """The frame timer did not get us there. Finish anyway."""
        if self._phase == "idle" or self._reported:
            return
        if self._phase == "resting":
            winner = self._pending_winner
        elif self._phase == "draw":
            # park it where it was always going to stop
            if self._motion is not None:
                m = self._motion
                self.sim.angle = m.angle_at(m.main_time + m.rock_time + 1.0) % 360.0
            winner = self._draw_winner
        else:
            winner = self._winner_at_rest()
        self.sim.force_settle()
        self._finish(winner)
        self.update()

    def _finish(self, winner: int):
        """Report exactly once, then stand down."""
        self._deadline.stop()
        self._phase = "idle"
        self._motion = None
        self.sim.force_settle()
        if self._reported:
            return
        self._reported = True
        if winner >= 0:
            self.flash_winner(winner)
        # Read the result off the geometry it was spun on BEFORE applying any
        # rebuild that arrived mid-spin. The old version only emitted inside
        # that branch when the winner was valid, so a held rebuild plus a
        # failed spin produced no result at all — the one thing this widget
        # promises never happens.
        held, self._pending_pieces = self._pending_pieces, None
        self.spin_ended.emit(winner)
        if held is not None:
            self._apply_pieces(held)

    def _winner_at_rest(self) -> int:
        """The picker sits at 12 o'clock and slices are laid clockwise from the
        top, so the slice under the pointer is the one whose span contains
        (360 - rotation)."""
        weights = self._spin_weights or self.weights()
        if not weights:
            return -1
        return angle_to_index(self.sim.angle, weights)

    def _peg_geometry(self) -> Tuple[int, float]:
        """(count, phase) of the pegs as drawn and as solved. Draw mode clicks
        on the same pegs the face shows, so sound and picture agree."""
        profile = getattr(self.sim, "profile", None)
        count = int(getattr(profile, "peg_count", 0)
                    or getattr(self.ws, "peg_count", 48) or 48)
        phase = float(getattr(profile, "peg_phase", 0.0) or 0.0)
        return max(4, count), phase

    # ------------------------------------------------------------ geometry
    def _geometry(self):
        w, h = self.width(), self.height()
        r = min(w, h) * 0.5 / GEOM
        cx, cy = w * 0.5, h * 0.5 + r * 0.045
        return r, cx, cy

    # ------------------------------------------------------------ painting
    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        r, cx, cy = self._geometry()
        if r < 40:
            return
        wheel_rect = QRectF(cx - r, cy - r, 2 * r, 2 * r)

        # Shadow + metal frame, and the lighting + hub on top, never change
        # between frames: they are painted once per size into pixmaps. Filling
        # those large gradients every frame cost more than the face itself.
        p.drawPixmap(QPointF(0, 0), self._layer("frame", self._draw_frame))

        if not self.pieces:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(28, 30, 36))
            p.drawEllipse(wheel_rect)
            p.setPen(QColor(120, 126, 138))
            f = QFont(self.font())
            f.setPointSizeF(max(9.0, r * 0.08))
            p.setFont(f)
            p.drawText(wheel_rect, Qt.AlignmentFlag.AlignCenter,
                       "No slices defined")
            self._draw_bulbs(p, cx, cy, r)
            self._draw_pointer(p, cx, cy, r)
            return

        bounds = self._bounds or slice_bounds(self.weights())
        angle = self.sim.angle

        # The face — slices, labels and pegs — is identical from frame to frame
        # apart from its rotation, so it is drawn once into a pixmap and then
        # blitted rotated.
        face = self._wheel_face(r)
        target = QRectF(-r, -r, 2 * r, 2 * r)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        samples = self._blur_samples()
        for k, offset in enumerate(samples):
            p.save()
            p.translate(cx, cy)
            p.rotate(angle - offset)
            # Sample k at 1/(k+1) opacity leaves every sample with an equal
            # share of the final pixel: a true box-filter average over the
            # shutter interval, not a fading trail.
            p.setOpacity(1.0 / (k + 1))
            if face is not None:
                p.drawPixmap(target, face, QRectF(face.rect()))
            p.restore()
        p.setOpacity(1.0)

        if (self._winner_flash is not None
                and 0 <= self._winner_flash < len(bounds)):
            lo, hi = bounds[self._winner_flash]
            pulse = 0.28 + 0.24 * math.sin(self._flash_t * 9.0)
            p.save()
            p.translate(cx, cy)
            p.rotate(angle)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 255, 255, int(255 * max(0.0, pulse))))
            p.drawPie(target, round((90.0 - lo) * 16), round(-(hi - lo) * 16))
            p.restore()

        p.drawPixmap(QPointF(0, 0), self._layer("light", self._draw_light_hub))
        self._draw_bulbs(p, cx, cy, r)
        if getattr(self.ws, "show_pegs", True):
            self._draw_flapper(p, cx, cy, r)
        self._draw_pointer(p, cx, cy, r)

    def _blur_samples(self) -> List[float]:
        """Angular offsets (degrees, trailing) of the sub-frame samples."""
        delta = self._frame_delta
        if (not getattr(self.ws, "motion_blur", True)
                or self._phase not in ("physics", "draw") or abs(delta) < 2.0):
            return [0.0]
        # a 234-degree film shutter, capped so a frame stalled by the OS does
        # not smear the face into a disc
        shutter = max(-24.0, min(24.0, 0.65 * delta))
        # Samples about 0.8 degrees apart: any sparser and the labels read as
        # separate ghost copies instead of a smear. Each extra sample is one
        # more blit of the cached face, which is cheap.
        # The cost of a sample grows with the face's pixel area, so a very
        # large or high-DPI wheel takes fewer to stay inside the frame budget.
        r, _cx, _cy = self._geometry()
        px = max(1.0, 2.0 * r * max(1.0, float(self.devicePixelRatioF())))
        budget = max(4, min(9, int(9 * (760.0 / px) ** 2)))
        n = max(2, min(budget, int(abs(shutter) / 0.8) + 1))
        return [shutter * k / (n - 1) for k in range(n)]

    def _layer(self, name: str, paint) -> QPixmap:
        """A full-widget transparent pixmap painted once by `paint(p, cx, cy,
        r)` and reused until the widget's size or pixel density changes."""
        dpr = max(1.0, float(self.devicePixelRatioF()))
        key = (self.width(), self.height(), round(dpr, 2))
        cached = self._layers.get(name)
        if cached is not None and cached[0] == key:
            return cached[1]
        pm = QPixmap(max(1, int(round(self.width() * dpr))),
                     max(1, int(round(self.height() * dpr))))
        pm.setDevicePixelRatio(dpr)
        pm.fill(QColor(0, 0, 0, 0))
        g = QPainter(pm)
        g.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        r, cx, cy = self._geometry()
        paint(g, cx, cy, r)
        g.end()
        self._layers[name] = (key, pm)
        return pm

    def _draw_light_hub(self, p: QPainter, cx: float, cy: float, r: float):
        self._draw_lighting(p, cx, cy, r)
        self._draw_hub(p, cx, cy, r)

    def _draw_frame(self, p: QPainter, cx: float, cy: float, r: float):
        """Shadow and the metal frame the wheel turns inside. Static."""
        p.setPen(Qt.PenStyle.NoPen)
        shadow = QRadialGradient(QPointF(cx + r * 0.02, cy + r * 0.07), r * 1.18)
        shadow.setColorAt(0.80, QColor(0, 0, 0, 150))
        shadow.setColorAt(1.00, QColor(0, 0, 0, 0))
        p.setBrush(QBrush(shadow))
        p.drawEllipse(QPointF(cx + r * 0.02, cy + r * 0.07), r * 1.18, r * 1.18)

        outer = r * 1.085
        metal = QLinearGradient(cx, cy - outer, cx, cy + outer)
        metal.setColorAt(0.0, QColor(118, 124, 136))
        metal.setColorAt(0.18, QColor(70, 75, 85))
        metal.setColorAt(0.55, QColor(34, 37, 43))
        metal.setColorAt(1.0, QColor(18, 19, 23))
        p.setBrush(QBrush(metal))
        p.drawEllipse(QPointF(cx, cy), outer, outer)
        p.setBrush(QColor(12, 13, 16))
        p.drawEllipse(QPointF(cx, cy), r * 1.012, r * 1.012)

    def _draw_lighting(self, p: QPainter, cx: float, cy: float, r: float):
        """A key light and a vignette that stay put while the face turns
        under them — the cue that makes a flat disc read as an object."""
        clip = QPainterPath()
        clip.addEllipse(QPointF(cx, cy), r, r)
        p.save()
        p.setClipPath(clip)
        p.setPen(Qt.PenStyle.NoPen)
        vignette = QRadialGradient(QPointF(cx, cy), r)
        vignette.setColorAt(0.70, QColor(0, 0, 0, 0))
        vignette.setColorAt(0.93, QColor(0, 0, 0, 55))
        vignette.setColorAt(1.00, QColor(0, 0, 0, 120))
        p.setBrush(QBrush(vignette))
        p.drawEllipse(QPointF(cx, cy), r, r)
        key = QRadialGradient(QPointF(cx - r * 0.38, cy - r * 0.55), r * 1.25)
        key.setColorAt(0.0, QColor(255, 255, 255, 58))
        key.setColorAt(0.45, QColor(255, 255, 255, 14))
        key.setColorAt(0.75, QColor(255, 255, 255, 0))
        p.setBrush(QBrush(key))
        p.drawEllipse(QPointF(cx, cy), r, r)
        p.restore()

    def _bulb_levels(self) -> List[float]:
        n = BULBS
        if self._winner_flash is not None:
            on = int(self._flash_t * 6.0) % 2
            return [1.0 if (i % 2) == on else 0.25 for i in range(n)]
        if self._phase in ("physics", "draw", "resting"):
            head = self._chase
            out = []
            for i in range(n):
                d = (head - i) % 3.0
                out.append(max(0.22, 1.0 - d * 0.42))
            return out
        t = self._idle_t
        return [0.40 + 0.35 * (0.5 + 0.5 * math.sin(t * 1.6 - i * 0.55))
                for i in range(n)]

    def _draw_bulbs(self, p: QPainter, cx: float, cy: float, r: float):
        if not getattr(self.ws, "rim_lights", True):
            return
        ring = r * 1.048
        size = max(1.6, r * 0.0135)
        warm = QColor(255, 214, 140)
        if (self._winner_flash is not None and
                0 <= self._winner_flash < len(self._colors)):
            warm = QColor(self._colors[self._winner_flash]).lighter(150)
        p.save()
        p.setPen(Qt.PenStyle.NoPen)
        for i, level in enumerate(self._bulb_levels()):
            a = math.radians(360.0 * i / BULBS - 90.0 + 360.0 / BULBS / 2)
            x, y = cx + math.cos(a) * ring, cy + math.sin(a) * ring
            if level > 0.3:
                glow = QRadialGradient(QPointF(x, y), size * 3.2)
                c = QColor(warm)
                c.setAlpha(int(120 * level))
                glow.setColorAt(0.0, c)
                c2 = QColor(warm)
                c2.setAlpha(0)
                glow.setColorAt(1.0, c2)
                p.setBrush(QBrush(glow))
                p.drawEllipse(QPointF(x, y), size * 3.2, size * 3.2)
            core = QColor(warm) if level > 0.3 else QColor(120, 104, 80)
            core.setAlpha(int(90 + 165 * level))
            p.setBrush(core)
            p.drawEllipse(QPointF(x, y), size, size)
        p.restore()

    def _draw_hub(self, p: QPainter, cx: float, cy: float, r: float):
        hub_r = r * 0.16
        grad = QRadialGradient(QPointF(cx - hub_r * 0.35, cy - hub_r * 0.45),
                               hub_r * 1.3)
        grad.setColorAt(0.0, QColor(150, 156, 168))
        grad.setColorAt(0.35, QColor(70, 76, 88))
        grad.setColorAt(1.0, QColor(20, 22, 26))
        p.setPen(QPen(QColor(10, 11, 13), 2))
        p.setBrush(QBrush(grad))
        p.drawEllipse(QPointF(cx, cy), hub_r, hub_r)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(255, 255, 255, 70))
        p.drawEllipse(QPointF(cx - hub_r * 0.38, cy - hub_r * 0.42),
                      hub_r * 0.22, hub_r * 0.14)

    def _wheel_face(self, r: float) -> Optional[QPixmap]:
        """Slices, labels and pegs, drawn once at rotation zero."""
        pegs, phase = self._peg_geometry()
        show_pegs = bool(getattr(self.ws, "show_pegs", True))
        dpr = max(1.0, float(self.devicePixelRatioF()))
        key = (round(r, 1), round(dpr, 2), len(self.pieces),
               tuple(self.weights()),
               tuple(c.name() for c in self._colors),
               tuple(lbl for lbl, _ in self.pieces),
               pegs, round(phase, 3), show_pegs,
               round(float(self.ws.text_padding), 3))
        if self._face is not None and self._face_key == key:
            return self._face

        # Rendered at the screen's real pixel density: a 1x face on a 150 %
        # scaled TV is upscaled and soft, which a spinning wheel makes obvious.
        size = max(8, int(round(2 * r * dpr)))
        pm = QPixmap(size, size)
        pm.setDevicePixelRatio(dpr)
        pm.fill(QColor(0, 0, 0, 0))
        g = QPainter(pm)
        g.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        g.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        g.translate(r, r)
        rect0 = QRectF(-r, -r, 2 * r, 2 * r)
        outline = QPen(QColor(226, 214, 180, 170), max(1.0, r * 0.006))
        bounds = self._bounds or slice_bounds(self.weights())
        for i, (lo, hi) in enumerate(bounds):
            colour = (self._colors[i] if i < len(self._colors)
                      else QColor("#3498db"))
            # Painted, not flat: a little lighter towards the hub and darker at
            # the rim, the way lacquer on a curved board catches the light.
            shade = QRadialGradient(QPointF(0, 0), r)
            shade.setColorAt(0.0, colour.lighter(122))
            shade.setColorAt(0.55, colour)
            shade.setColorAt(1.0, colour.darker(128))
            g.setPen(outline)
            g.setBrush(QBrush(shade))
            # Qt pie angles: 0 = 3 o'clock, counter-clockwise positive. A
            # clockwise-from-top start `lo` maps to (90 - lo); a negative span
            # sweeps clockwise.
            g.drawPie(rect0, round((90.0 - lo) * 16), round(-(hi - lo) * 16))
        for i, (lo, hi) in enumerate(bounds):
            if i < len(self.pieces):
                self._draw_label(g, self.pieces[i][0], (lo + hi) * 0.5,
                                 hi - lo, r)
        if show_pegs and pegs >= 4:
            self._draw_pegs(g, r, pegs, phase)
        g.end()
        self._face, self._face_key = pm, key
        return pm

    def _draw_pegs(self, p: QPainter, r: float, count: int, phase: float):
        """The pegs the solver is actually using, where it is actually using
        them — including the per-spin phase offset, so what is on screen is
        what is being solved."""
        ring = r * wp.PEG_RING_FRAC
        peg_r = max(1.2, r * wp.PEG_RADIUS_FRAC)
        p.setPen(Qt.PenStyle.NoPen)
        for i in range(count):
            a = math.radians(360.0 * i / count + phase - 90.0)
            x = math.cos(a) * ring
            y = math.sin(a) * ring
            p.setBrush(QColor(0, 0, 0, 90))
            p.drawEllipse(QPointF(x + 0.8, y + 1.0), peg_r, peg_r)
            steel = QRadialGradient(QPointF(x - peg_r * 0.35, y - peg_r * 0.35),
                                    peg_r * 1.4)
            steel.setColorAt(0.0, QColor(255, 255, 255))
            steel.setColorAt(0.5, QColor(206, 212, 222))
            steel.setColorAt(1.0, QColor(120, 126, 138))
            p.setBrush(QBrush(steel))
            p.drawEllipse(QPointF(x, y), peg_r, peg_r)

    def _flapper_angle(self) -> float:
        if self._mode_last == "draw":
            return self._flap_angle
        return getattr(self.sim, "flapper_angle", 0.0)

    def _draw_flapper(self, p: QPainter, cx: float, cy: float, r: float):
        """The arm, at the angle the solver has it at."""
        pin_y = cy - r * wp.FLAPPER_PIN_FRAC
        length = r * wp.FLAPPER_LENGTH_FRAC
        p.save()
        p.translate(cx, pin_y)
        # Chipmunk's angle grows counter-clockwise; the screen is mirrored.
        p.rotate(-self._flapper_angle())
        p.setPen(QPen(QColor(18, 20, 24), max(1.0, r * 0.014),
                      Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(QPointF(0, 0), QPointF(0, length))
        p.setPen(QPen(QColor(255, 196, 84), max(1.0, r * 0.009),
                      Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(QPointF(0, 0), QPointF(0, length))
        p.restore()
        p.setPen(QPen(QColor(10, 11, 13), 1.2))
        p.setBrush(QColor(78, 84, 96))
        p.drawEllipse(QPointF(cx, pin_y), max(2.0, r * 0.02),
                      max(2.0, r * 0.02))

    def _draw_label(self, p: QPainter, text: str, bisector: float,
                    span: float, r: float):
        if not text or span <= 0.05:
            return
        p.save()
        p.rotate(bisector)
        radius = r * max(0.2, min(0.95, self.ws.text_padding))
        chord = 2.0 * radius * math.sin(math.radians(min(170.0, span) * 0.5)) * 0.9
        chord = max(chord, r * 0.18)

        f = QFont(self.font())
        f.setBold(True)
        size = max(7.0, min(r * 0.085, 26.0))
        f.setPointSizeF(size)
        fm = QFontMetricsF(f)
        shown = text
        while size > 7.0 and fm.horizontalAdvance(shown) > chord:
            size -= 1.0
            f.setPointSizeF(size)
            fm = QFontMetricsF(f)
        if fm.horizontalAdvance(shown) > chord:
            shown = fm.elidedText(shown, Qt.TextElideMode.ElideRight, int(chord))
        p.setFont(f)

        rect = QRectF(-chord / 2, -radius - fm.height() * 0.5, chord, fm.height())
        p.setPen(QColor(0, 0, 0, 150))
        p.drawText(rect.translated(1.2, 1.2), Qt.AlignmentFlag.AlignCenter, shown)
        p.setPen(QColor(255, 255, 255))
        p.drawText(rect, Qt.AlignmentFlag.AlignCenter, shown)
        p.restore()

    def _draw_pointer(self, p: QPainter, cx: float, cy: float, r: float):
        tip = QPointF(cx, cy - r + max(10.0, r * 0.10))
        base = cy - r - max(8.0, r * 0.06)
        half = max(9.0, r * 0.05)
        tri = QPolygonF([QPointF(cx - half, base), QPointF(cx + half, base), tip])
        path = QPainterPath()
        path.addPolygon(tri)
        path.closeSubpath()
        p.setPen(QPen(QColor(12, 12, 14), 2.5))
        body = QLinearGradient(cx - half, base, cx + half, base)
        body.setColorAt(0.0, QColor(255, 255, 255))
        body.setColorAt(1.0, QColor(196, 200, 210))
        p.setBrush(QBrush(body))
        p.drawPath(path)
        p.setBrush(QColor(255, 82, 82))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QPointF(cx, base - 1), half * 0.42, half * 0.42)
