"""
wheel_widget.py — the prize wheel: rendering, timing, and the winner call.

The simulation lives next door in wheel_physics.py, which knows nothing about
Qt. This file draws the wheel, feeds it real elapsed time, and turns "the wheel
came to rest at 214.7 degrees" into "slice 3 won".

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
dropped. That mattered because the engine's watchdog fired at 17 s while about
one physics spin in a hundred legitimately ran to 18.8 s: the watchdog would
rescue, advance the show, ask for the next spin, and the wheel — still turning —
would throw the request away. The show then sat on SPINNING waiting for a result
that was never coming, the wheel drifted to a halt somewhere meaningless, and
the only way out was to restart the app.

Three independent guarantees now:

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
           wheel is animated onto it. Use it when the odds have to be exactly
           the configured percentages.

Slice geometry is imported from wheel_physics rather than duplicated here. When
the drawing and the winner logic disagree about where a slice starts, the wheel
lies, and that is a very hard bug to see.
"""

from __future__ import annotations

import math
import time
from typing import List, Optional, Tuple

from PyQt6.QtCore import QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (QBrush, QColor, QFont, QFontMetricsF, QPainter,
                         QPainterPath, QPen, QPixmap, QPolygonF,
                         QRadialGradient)
from PyQt6.QtWidgets import QSizePolicy, QWidget

import wheel_physics as wp
from config import WheelSettings
from rng import entropy
from wheel_physics import angle_to_index, index_to_angle, slice_bounds

FLASH_SECONDS = 2.2
FRAME_MS = 16


class WheelWidget(QWidget):
    spin_ended = pyqtSignal(int)                 # onSpinEnd(winnerIndex)
    spin_started = pyqtSignal()

    def __init__(self, settings: WheelSettings, parent=None):
        super().__init__(parent)
        self.ws = settings
        self.pieces: List[Tuple[str, float]] = []     # (label, chance)
        self._colors: List[QColor] = []
        self._bounds: List[Tuple[float, float]] = []

        self.sim = wp.new_sim()
        self._phase = "idle"        # idle | physics | draw | resting
        self._token = 0             # bumped on every spin; stale results ignored
        self._reported = True       # has THIS spin already emitted its result?
        self._rest_left = 0.0       # seconds still to hold before announcing
        self._face = None           # cached wheel face, rotated each frame
        self._face_key = None
        self._spin_weights: List[float] = []
        self._draw_from = 0.0
        self._draw_delta = 0.0
        self._draw_winner = 0
        self._draw_elapsed = 0.0
        self._draw_duration = 5.0
        self._winner_flash: Optional[int] = None
        self._flash_t = 0.0
        self._last_t = time.monotonic()

        self._timer = QTimer(self)
        self._timer.setInterval(FRAME_MS)
        self._timer.timeout.connect(self._tick)

        # Independent of the frame timer on purpose. If _tick stops being
        # delivered for any reason at all, this still lands and still produces a
        # result, so the show can never wait forever on a wheel.
        self._deadline = QTimer(self)
        self._deadline.setSingleShot(True)
        self._deadline.timeout.connect(self._deadline_hit)

        self.setSizePolicy(QSizePolicy.Policy.Expanding,
                           QSizePolicy.Policy.Expanding)
        self.setMinimumSize(240, 240)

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

        The show used to be told the answer the instant the solver settled, so
        the next question appeared while the wheel still looked like it was
        coming to rest — which reads as the result having been decided in
        advance. Holding for a beat puts the events in the order the audience
        expects: it stops, the slice lights up, then the show moves on.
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

        self._abandon_any_spin()
        self._token += 1
        self._reported = False
        self._winner_flash = None
        self._spin_weights = self.weights()

        if getattr(self.ws, "outcome_mode", "physics") == "draw":
            self._begin_draw()
        else:
            self._begin_physics()

        self._last_t = time.monotonic()
        if not self._timer.isActive():
            self._timer.start()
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
        self._phase = "idle"
        self._rest_left = 0.0
        self._reported = True

    def _begin_physics(self):
        self.sim.launch(self.ws)
        self._phase = "physics"

    def _begin_draw(self):
        ws = self.ws
        winner = entropy.weighted_index(self._spin_weights)
        # Land somewhere inside the slice rather than dead centre, so the wheel
        # does not visibly park on the identical spot every time it picks the
        # same answer -- which is exactly how someone spots a pre-drawn result.
        final = index_to_angle(winner, self._spin_weights,
                               entropy.uniform(0.18, 0.82))
        turns = entropy.randint(int(getattr(ws, "draw_min_turns", 3)),
                                int(getattr(ws, "draw_max_turns", 7)))
        start = self.sim.angle % 360.0
        lo = float(getattr(ws, "draw_min_time", 4.0))
        hi = float(getattr(ws, "draw_max_time", 9.0))

        self._draw_from = start
        self._draw_delta = (final - start) % 360.0 + 360.0 * max(1, turns)
        self._draw_winner = winner
        self._draw_elapsed = 0.0
        self._draw_duration = max(0.5, min(self.spin_time_limit - 0.5,
                                           entropy.uniform(min(lo, hi),
                                                           max(lo, hi))))
        self.sim.force_settle()
        self.sim.angle = start
        self._phase = "draw"

    def reset_spin_state(self):
        """External interruption. Never leaves the wheel reporting 'spinning'."""
        self._abandon_any_spin()
        self._winner_flash = None
        self._timer.stop()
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
        clock and looked exactly like a wheel that says SPINNING and refuses to
        move. The simulation takes real seconds and chops them into its own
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
            if self.sim.advance(dt):
                self._begin_rest(self._winner_at_rest())
        elif self._phase == "draw":
            self._advance_draw(dt)
        elif self._phase == "resting":
            self._rest_left -= dt
            if self._rest_left <= 0.0:
                self._finish(self._pending_winner)

        if self._winner_flash is not None:
            self._flash_t += dt
            if self._flash_t > FLASH_SECONDS:
                self._winner_flash = None

        if self._phase == "idle" and self._winner_flash is None:
            self._timer.stop()
        self.update()

    def _advance_draw(self, dt: float):
        self._draw_elapsed += dt
        t = min(1.0, self._draw_elapsed / self._draw_duration)
        eased = 1.0 - pow(1.0 - t, 5)        # quintic ease-out: long settle
        self.sim.angle = (self._draw_from + self._draw_delta * eased) % 360.0
        if t >= 1.0:
            self._begin_rest(self._draw_winner)

    def _begin_rest(self, winner: int):
        """The wheel has stopped. Let it sit there for a moment first."""
        self.sim.force_settle()
        self._pending_winner = winner
        self._rest_left = self.settle_hold
        self._phase = "resting"
        if self._rest_left <= 0.0:
            self._finish(winner)

    def _deadline_hit(self):
        """The frame timer did not get us there. Finish anyway."""
        if self._phase == "idle" or self._reported:
            return
        self.sim.force_settle()
        if self._phase == "resting":
            winner = self._pending_winner
        elif self._phase == "draw":
            winner = self._draw_winner
        else:
            winner = self._winner_at_rest()
        self._finish(winner)
        self.update()

    def _finish(self, winner: int):
        """Report exactly once, then stand down."""
        self._deadline.stop()
        self._phase = "idle"
        self.sim.force_settle()
        if self._reported:
            return
        self._reported = True
        if self._pending_pieces is not None:
            # A rebuild arrived mid-spin and was held back; apply it now that
            # the result has been read off the geometry it was spun on.
            held, self._pending_pieces = self._pending_pieces, None
            if winner >= 0:
                self.flash_winner(winner)
                self.spin_ended.emit(winner)
            self._apply_pieces(held)
            return
        if winner >= 0:
            self.flash_winner(winner)
        self.spin_ended.emit(winner)

    def _winner_at_rest(self) -> int:
        """The picker sits at 12 o'clock and slices are laid clockwise from the
        top, so the slice under the pointer is the one whose span contains
        (360 - rotation)."""
        weights = self._spin_weights or self.weights()
        if not weights:
            return -1
        return angle_to_index(self.sim.angle, weights)

    # ------------------------------------------------------------ painting
    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        w, h = self.width(), self.height()
        r = min(w, h) * 0.5 - 22
        if r < 40:
            return
        cx, cy = w * 0.5, h * 0.5
        wheel_rect = QRectF(cx - r, cy - r, 2 * r, 2 * r)

        # outer rim ---------------------------------------------------------
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(16, 18, 22))
        p.drawEllipse(wheel_rect.adjusted(-12, -12, 12, 12))
        p.setBrush(QColor(42, 46, 54))
        p.drawEllipse(wheel_rect.adjusted(-7, -7, 7, 7))

        if not self.pieces:
            p.setBrush(QColor(28, 30, 36))
            p.drawEllipse(wheel_rect)
            p.setPen(QColor(120, 126, 138))
            f = QFont(self.font())
            f.setPointSizeF(max(9.0, r * 0.08))
            p.setFont(f)
            p.drawText(wheel_rect, Qt.AlignmentFlag.AlignCenter,
                       "No slices defined")
            self._draw_pointer(p, cx, cy, r)
            return

        bounds = self._bounds or slice_bounds(self.weights())
        angle = self.sim.angle

        # The face — slices, labels and pegs — is identical from frame to frame
        # apart from its rotation, so it is drawn once into a pixmap and then
        # blitted rotated. Re-running dozens of pies, dozens of laid-out text
        # runs and a hundred peg ellipses every 16 ms is what makes a wheel drop
        # frames on a modest machine, and a wheel that drops frames does not
        # look like it is spinning, it looks like it is jumping between
        # positions.
        p.save()
        p.translate(cx, cy)
        p.rotate(angle)
        rect0 = QRectF(-r, -r, 2 * r, 2 * r)
        face = self._wheel_face(r)
        if face is not None:
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            p.drawPixmap(QRectF(-r, -r, 2 * r, 2 * r), face,
                         QRectF(face.rect()))

        if (self._winner_flash is not None
                and 0 <= self._winner_flash < len(bounds)):
            lo, hi = bounds[self._winner_flash]
            pulse = 0.28 + 0.24 * math.sin(self._flash_t * 9.0)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 255, 255, int(255 * max(0.0, pulse))))
            p.drawPie(rect0, round((90.0 - lo) * 16), round(-(hi - lo) * 16))
        p.restore()

        # hub -----------------------------------------------------------------
        hub_r = r * 0.16
        grad = QRadialGradient(QPointF(cx, cy), hub_r)
        grad.setColorAt(0.0, QColor(64, 70, 82))
        grad.setColorAt(1.0, QColor(22, 24, 28))
        p.setPen(QPen(QColor(10, 11, 13), 2))
        p.setBrush(QBrush(grad))
        p.drawEllipse(QPointF(cx, cy), hub_r, hub_r)

        if getattr(self.ws, "show_pegs", True):
            self._draw_flapper(p, cx, cy, r)
        self._draw_pointer(p, cx, cy, r)

    def _wheel_face(self, r: float) -> Optional[QPixmap]:
        """Slices, labels and pegs, drawn once at rotation zero."""
        profile = getattr(self.sim, "profile", None)
        pegs = int(getattr(profile, "peg_count", 0)
                   or getattr(self.ws, "peg_count", 48))
        phase = float(getattr(profile, "peg_phase", 0.0) or 0.0)
        show_pegs = bool(getattr(self.ws, "show_pegs", True))
        key = (round(r, 1), len(self.pieces), tuple(self.weights()),
               tuple(c.name() for c in self._colors),
               tuple(lbl for lbl, _ in self.pieces),
               pegs, round(phase, 3), show_pegs,
               round(float(self.ws.text_padding), 3))
        if self._face is not None and self._face_key == key:
            return self._face

        size = max(8, int(round(2 * r)))
        pm = QPixmap(size, size)
        pm.fill(QColor(0, 0, 0, 0))
        g = QPainter(pm)
        g.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        g.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        g.translate(size / 2.0, size / 2.0)
        rect0 = QRectF(-r, -r, 2 * r, 2 * r)
        outline = QPen(QColor(14, 15, 18), max(1.0, r * 0.008))
        bounds = self._bounds or slice_bounds(self.weights())
        for i, (lo, hi) in enumerate(bounds):
            colour = (self._colors[i] if i < len(self._colors)
                      else QColor("#3498db"))
            g.setPen(outline)
            g.setBrush(QBrush(colour))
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
        what is being solved. Drawn into the face pixmap, so the painter is
        already centred and unrotated."""
        ring = r * wp.PEG_RING_FRAC
        peg_r = max(1.2, r * wp.PEG_RADIUS_FRAC)
        p.setPen(Qt.PenStyle.NoPen)
        for i in range(count):
            a = math.radians(360.0 * i / count + phase - 90.0)
            x = math.cos(a) * ring
            y = math.sin(a) * ring
            p.setBrush(QColor(0, 0, 0, 90))
            p.drawEllipse(QPointF(x + 0.8, y + 1.0), peg_r, peg_r)
            p.setBrush(QColor(226, 231, 240))
            p.drawEllipse(QPointF(x, y), peg_r, peg_r)

    def _draw_flapper(self, p: QPainter, cx: float, cy: float, r: float):
        """The arm, at the angle the solver has it at."""
        pin_y = cy - r * wp.FLAPPER_PIN_FRAC
        length = r * wp.FLAPPER_LENGTH_FRAC
        p.save()
        p.translate(cx, pin_y)
        # Chipmunk's angle grows counter-clockwise; the screen is mirrored.
        p.rotate(-getattr(self.sim, "flapper_angle", 0.0))
        p.setPen(QPen(QColor(18, 20, 24), max(1.0, r * 0.012),
                      Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(QPointF(0, 0), QPointF(0, length))
        p.setPen(QPen(QColor(255, 196, 84), max(1.0, r * 0.008),
                      Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(QPointF(0, 0), QPointF(0, length))
        p.restore()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(58, 63, 73))
        p.drawEllipse(QPointF(cx, pin_y), max(2.0, r * 0.018),
                      max(2.0, r * 0.018))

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
        p.setBrush(QColor(235, 238, 244))
        p.drawPath(path)
        p.setBrush(QColor(255, 82, 82))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QPointF(cx, base - 1), half * 0.42, half * 0.42)


# `_pending_pieces` is read before it is first assigned in some orderings, so
# give the class a default rather than relying on __init__ having run first.
WheelWidget._pending_pieces = None
