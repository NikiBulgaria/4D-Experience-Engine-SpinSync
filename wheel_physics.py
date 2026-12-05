"""
wheel_physics.py — a real wheel, in real units, in a real physics engine.

WHAT THIS IS
============
A pymunk (Chipmunk2D) simulation of an actual carnival prize wheel, built to
scale in SI units. Every number below is a physical quantity you could measure
on a real machine:

    wheel     1.50 m across, 20 kg, so I = 1/2 M R^2 = 5.6 kg.m^2
    pegs      48 steel pins, 14 mm, set on a 0.70 m ring
    flapper   a 30 g leather tongue 0.22 m long, hanging by its own weight
              from a pin above the rim, on a light return spring
    gravity   9.81 m/s^2, which is what holds the flapper down on the pegs

The app does not compute the motion. It builds that machine once per spin and
then, every substep, sets a single torque on the wheel:

    tau = tau_hand  -  c_v * w  -  c_q * w|w|  -  tau_bearing * sign(w)  +  noise
          ^push        ^viscous   ^air drag      ^dry friction

Chipmunk integrates it, resolves the peg/flapper collisions and the joints, and
hands back an angle. Nothing about where it lands is computed, chosen, drawn or
nudged — it is where the machine ended up.

HOW IT BEHAVES, AND WHY THAT MATTERS
====================================
Measured on the shipping defaults: a spin runs about **15 seconds**, makes
**10 or so revolutions**, and delivers roughly **550 peg strikes**. It starts at
about two turns a second, which is fast but readable, and then it slows the way
a heavy thing with a good bearing actually slows:

    ~2 rev/s   fast, ticking rapidly
    ~1 rev/s   the ticks become countable
    ~0.2 rev/s the last revolution takes several seconds
    crawling   it climbs each peg individually, visibly losing the fight
    rock-back  it fails to clear one, rolls back against the flapper, settles

The previous version launched at up to **7.8 revolutions a second** and was
over in four. At that speed a 60 Hz display advances the wheel 30 degrees per
frame: it does not look like a wheel spinning, it looks like slices being
shuffled, because you are seeing eight unrelated positions a second. That is
almost certainly what "it feels like it is picking a random shuffled option"
was describing. This version tops out near two turns a second — about 12
degrees per frame — which the eye reads as rotation.

RESULT TIMING
=============
The winner is not announced when the solver settles. `WheelWidget` holds the
result for a beat after the wheel is visibly at rest, so the sequence the
audience sees is: wheel stops, slice lights up, show moves on. The old order —
result first, wheel still visibly moving — is the other half of the report this
rewrite addresses.

WHY IT CANNOT BE PREDICTED
==========================
Three separate mechanisms, and they are not equally strong, so it is worth
being precise:

1. The machine is drawn fresh every spin from the OS cryptographic pool: hand
   torque and duration, direction, bearing friction, air drag, viscous drag,
   flapper stiffness, peg phase. Nobody knows the wheel they are watching.
2. A continuous Ornstein-Uhlenbeck bearing-noise torque is resampled every
   substep from a stream seeded with 256 bits of real entropy. Re-running the
   *identical* machine with a fresh draw of that noise moves the landing point
   by tens of degrees. Most of the result is decided after the wheel is let go.
3. The peg collisions make it chaotic in the strict sense. Each strike's
   impulse depends on exactly where the peg was and exactly how the arm was
   moving, and feeds back into both, so a difference in the release grows
   exponentially across the ~550 strikes in a spin.

`measure_chaos()` reports 2 and 3 separately so both can be checked rather than
taken on trust, and the Wheel page runs it on a button.

FAIRNESS
========
A flapper strong enough to stop the wheel also quantises where it can rest — to
the gaps between pegs. On a real wheel the pegs are fixed relative to the
artwork, so those gaps fall on the same slices every time and quietly distort
the odds; it is why casinos align pegs to slice boundaries.

So the peg ring's phase is re-rolled every spin. The gaps land somewhere
different relative to the slices each time, and the resting angle stays uniform
over the whole circle. It is invisible: evenly spaced identical pegs rotated by
a random offset look exactly the same, and the renderer applies the same offset,
so what is on screen is what is being solved.

`uniformity_test()` chi-square tests the landing angle and `weight_test()` the
per-slice hit rate against the configured chance weights.

RELIABILITY
===========
`launch()` always starts and never refuses. `advance()` is bounded per call so
a late frame cannot lock the UI thread. The spin cannot outlive
`spin_time_limit`: a brake ramps in near the end and `force_settle()` is the
backstop, and a non-finite solver state is caught explicitly rather than left to
spin forever.

If pymunk is missing the module falls back to an equivalent hand-written
integrator so the app still runs, and the Wheel page says which one is active.
"""

from __future__ import annotations

import math
from typing import List, Optional, Sequence, Tuple

from rng import entropy

try:
    import pymunk
    HAVE_PYMUNK = True
    PYMUNK_VERSION = getattr(pymunk, "version", "?")
except Exception:                                    # pragma: no cover
    pymunk = None
    HAVE_PYMUNK = False
    PYMUNK_VERSION = ""


# ===================================================== the machine, in SI units
WHEEL_RADIUS = 0.75             # m   (1.5 m across, a typical carnival wheel)
WHEEL_MASS = 20.0               # kg
WHEEL_MOMENT = 0.5 * WHEEL_MASS * WHEEL_RADIUS ** 2        # 5.625 kg.m^2

PEG_RING = 0.70                 # m   radius the pegs sit on
PEG_RADIUS = 0.014              # m   14 mm pins

FLAPPER_LENGTH = 0.22           # m
FLAPPER_MASS = 0.030            # kg  a light leather tongue
FLAPPER_MOMENT = FLAPPER_MASS * FLAPPER_LENGTH ** 2 / 3.0  # rod about its end
FLAPPER_PIN_GAP = 0.14          # m   how far above the peg ring it is pinned
FLAPPER_PIN_Y = PEG_RING + FLAPPER_PIN_GAP
FLAPPER_LIMIT = 1.0             # rad of travel either side of hanging down
GRAVITY = 9.81                  # m/s^2

# Fractions of the wheel radius, for the renderer. Everything above is metres;
# the widget draws in pixels, so it needs these rather than the raw dimensions.
PEG_RING_FRAC = PEG_RING / WHEEL_RADIUS
PEG_RADIUS_FRAC = PEG_RADIUS / WHEEL_RADIUS
FLAPPER_PIN_FRAC = FLAPPER_PIN_Y / WHEEL_RADIUS
FLAPPER_LENGTH_FRAC = FLAPPER_LENGTH / WHEEL_RADIUS

UNITY_TORQUE_DIVISOR = 60.0     # legacy inspector numbers -> deg/s^2

# Substep tiers. A peg of radius PEG_RADIUS on the PEG_RING subtends
# 2*PEG_RADIUS/PEG_RING = 0.040 rad, and the rim must not advance more than
# about half of that in one step or the flapper tunnels straight through and the
# collisions — the entire point — silently stop happening. Three fixed tiers
# rather than a smoothly varying dt, because Chipmunk warm-starts its solver
# from the previous step and dislikes a timestep that wobbles every frame.
_STEP_FAST = 1.0 / 2400.0       # above _OMEGA_HI
_STEP_MED = 1.0 / 1200.0
_STEP_SLOW = 1.0 / 600.0        # below _OMEGA_LO; also the spring's stability limit
_OMEGA_HI = 8.0                 # rad/s  (~1.3 rev/s)
_OMEGA_LO = 3.0                 # rad/s  (~0.5 rev/s)

_DEG = math.pi / 180.0
_RAD = 180.0 / math.pi

# The wheel is at rest when it is below this for a continuous window. 0.03 rad/s
# is 1.7 deg/s — about a millimetre a second at the rim, which is not moving.
_REST_OMEGA = 0.03              # rad/s
_REST_WINDOW = 0.30             # s


class SpinProfile:
    """Every constant drawn from the entropy pool for one spin, in SI units.

    Held as an object so a spin can be replayed exactly, which is what the chaos
    measurement needs: run the same machine twice and change exactly one thing.
    """

    __slots__ = ("direction", "inertia", "hand_torque", "push_time",
                 "target_omega", "bearing_torque", "viscous", "quadratic",
                 "noise_sigma", "noise_tau", "peg_count", "peg_phase",
                 "flapper_stiffness", "flapper_damping", "elasticity",
                 "brake_after", "hard_stop")

    def __repr__(self) -> str:                    # pragma: no cover - debugging
        return (f"<SpinProfile dir={self.direction:+d} "
                f"hand={self.hand_torque:.0f}N.m x{self.push_time:.2f}s "
                f"target={self.target_omega / (2 * math.pi):.2f}rev/s "
                f"bearing={self.bearing_torque:.2f}N.m pegs={self.peg_count}>")


def _f(ws, name: str, default: float) -> float:
    try:
        return float(getattr(ws, name, default))
    except (TypeError, ValueError):
        return default


def _i(ws, name: str, default: int) -> int:
    try:
        return int(getattr(ws, name, default))
    except (TypeError, ValueError):
        return default


def draw_profile(ws) -> SpinProfile:
    """Build one spin's machine out of the OS cryptographic pool."""
    p = SpinProfile()

    # Which way it goes. A real wheel gets shoved either way; the original port
    # inherited Unity's always-negative torque and then dropped the sign, so it
    # spun clockwise every single time.
    p.direction = 1 if entropy.random() < 0.5 else -1

    # No two spins load the bearing quite the same way.
    p.inertia = WHEEL_MOMENT * math.exp(entropy.uniform(-0.16, 0.16))

    # ---- the hand that spins it ---------------------------------------------
    # `target_max_speed` is in deg/s, so a hard human spin is around 750 deg/s
    # (a bit over two turns a second). The push is a real torque held for a real
    # time, sized so it arrives at the target: tau = I * w / t.
    variance = max(0.0, _f(ws, "speed_variance", 220.0))
    target_deg = max(120.0, _f(ws, "target_max_speed", 750.0)
                     + entropy.uniform(-variance, variance))
    p.target_omega = target_deg * _DEG
    lo, hi = sorted((_f(ws, "min_spin_time", 0.35), _f(ws, "max_spin_time", 0.8)))
    p.push_time = max(0.12, entropy.uniform(max(0.1, lo), max(0.15, hi)))
    wanted = p.inertia * p.target_omega / p.push_time
    # A person can only push so hard. `acceleration_power` carries the old
    # inspector scale, so it is mapped rather than used directly.
    ceiling = max(20.0, _f(ws, "acceleration_power", 200000.0) / 900.0)
    p.hand_torque = min(wanted, ceiling) * entropy.uniform(0.85, 1.15)

    # ---- what slows it down --------------------------------------------------
    # One knob, `bearing_friction`, scales all three losses together, so "spins
    # for longer" stays a single intuitive control.
    drag = max(0.15, _f(ws, "bearing_friction", 1.0))
    p.bearing_torque = drag * entropy.uniform(0.55, 1.25)      # N.m, dry
    p.viscous = drag * entropy.uniform(0.20, 0.42)             # N.m per rad/s
    p.quadratic = drag * entropy.uniform(0.013, 0.030)         # N.m per (rad/s)^2

    # Bearing noise: a band-limited random torque, driven harder the faster the
    # bearing is being rubbed past, which is what a real one does. It also
    # leaves the last second calm enough to settle instead of shivering.
    p.noise_sigma = drag * entropy.uniform(0.6, 2.4)           # N.m
    p.noise_tau = entropy.uniform(0.05, 0.40)                  # s

    # ---- the peg ring --------------------------------------------------------
    p.peg_count = max(12, min(120, _i(ws, "peg_count", 48)))
    p.peg_phase = entropy.uniform(0.0, 360.0)

    # ---- the flapper ---------------------------------------------------------
    # Soft enough to be flicked aside by a peg, stiff enough to drop back before
    # the next one arrives, and — crucially — able to stop the wheel at the very
    # end. That last barrier is where the chaos lives: whether it clears one more
    # peg or not is decided by a hair.
    strength = max(0.0, min(1.0, _f(ws, "flapper_strength", 0.5)))
    omega_n = 35.0 + 55.0 * strength
    omega_n = min(omega_n, 0.35 / _STEP_SLOW)     # keep the spring integrable
    p.flapper_stiffness = FLAPPER_MOMENT * omega_n * omega_n
    critical = 2.0 * math.sqrt(max(1e-12, p.flapper_stiffness * FLAPPER_MOMENT))
    p.flapper_damping = critical * entropy.uniform(0.18, 0.45)
    p.elasticity = entropy.uniform(0.10, 0.35)

    # ---- guaranteed to finish ------------------------------------------------
    # The brake only engages once the wheel has already made many turns, by
    # which point the landing angle is uniform, so trimming the tail cannot bias
    # anything. It exists so `spin_time_limit` is a real promise the show's
    # watchdog can be sized from.
    limit = max(8.0, _f(ws, "spin_time_limit", 35.0))
    p.brake_after = max(5.0, limit - 6.0)
    p.hard_stop = limit
    return p


# ================================================================ the simulator
class _PymunkSim:
    """The real thing: a Chipmunk2D space with a pinned disc, a ring of pegs and
    a gravity-hung flapper."""

    backend = "pymunk"

    def __init__(self):
        self.space = None
        self.wheel = None
        self.flapper = None
        self.profile: Optional[SpinProfile] = None
        self.angle = 0.0            # degrees, clockwise, 0..360
        self.omega = 0.0            # deg/s, clockwise positive
        self.flapper_angle = 0.0    # degrees, for drawing
        self.elapsed = 0.0
        self.revolutions = 0.0
        self.strikes = 0
        self.settled = True
        self.blew_up = False
        # Set to a list by the renderer to receive (time, impact m/s) for every
        # peg strike — the click track. None (the default) records nothing, so
        # the thousands of spins in the self test cost no memory.
        self.hits: Optional[list] = None
        self._stream = None
        self._noise = 0.0
        self._push_left = 0.0
        self._still_for = 0.0
        self._leftover = 0.0

    # ------------------------------------------------------------------ build
    def _build(self, p: SpinProfile):
        space = pymunk.Space()
        space.gravity = (0.0, -GRAVITY)
        space.iterations = 14
        static = space.static_body

        wheel = pymunk.Body(WHEEL_MASS, p.inertia)
        wheel.position = (0.0, 0.0)
        space.add(wheel)
        # Pinned at its centre of mass, so gravity applies no torque to it and
        # the disc is free to rotate and nothing else.
        space.add(pymunk.PivotJoint(static, wheel, (0.0, 0.0), (0.0, 0.0)))

        # Pegs, left at mass 0 so they collide without disturbing the disc's
        # moment of inertia.
        for i in range(p.peg_count):
            a = 2.0 * math.pi * i / p.peg_count + p.peg_phase * _DEG
            peg = pymunk.Circle(wheel, PEG_RADIUS,
                                (math.cos(a) * PEG_RING, math.sin(a) * PEG_RING))
            peg.elasticity = p.elasticity
            peg.friction = 0.30
            space.add(peg)

        pin = (0.0, FLAPPER_PIN_Y)
        flapper = pymunk.Body(FLAPPER_MASS, FLAPPER_MOMENT)
        flapper.position = pin
        space.add(flapper)
        space.add(pymunk.PivotJoint(static, flapper, pin, (0.0, 0.0)))
        arm = pymunk.Segment(flapper, (0.0, 0.0), (0.0, -FLAPPER_LENGTH), 0.005)
        arm.elasticity = p.elasticity
        arm.friction = 0.25
        space.add(arm)
        space.add(pymunk.DampedRotarySpring(
            static, flapper, 0.0, p.flapper_stiffness, p.flapper_damping))
        # Without a travel limit the pegs bat the arm right around its pivot —
        # measured at 21 radians, three and a half full turns — and a
        # windmilling arm presents no barrier to climb.
        space.add(pymunk.RotaryLimitJoint(static, flapper,
                                          -FLAPPER_LIMIT, FLAPPER_LIMIT))

        self.strikes = 0

        def _on_hit(arbiter, spc, data):
            self.strikes += 1
            hits = self.hits
            if hits is None:
                return
            # How hard was it struck? The relative velocity of the two bodies
            # at the contact, along the contact normal — the quantity that
            # actually decides how loud a strike is.
            try:
                points = arbiter.contact_point_set.points
                body_a, body_b = arbiter.bodies
                if points:
                    p = points[0].point_a
                    rel = (body_b.velocity_at_world_point(p)
                           - body_a.velocity_at_world_point(p))
                    n = arbiter.normal
                    speed = abs(rel.x * n.x + rel.y * n.y)
                else:
                    speed = abs(wheel.angular_velocity) * PEG_RING
            except Exception:                              # noqa: BLE001
                speed = abs(wheel.angular_velocity) * PEG_RING
            if len(hits) < 512:
                hits.append((self.elapsed, speed))
        space.on_collision(None, None, begin=_on_hit)

        self.space, self.wheel, self.flapper = space, wheel, flapper

    # ----------------------------------------------------------------- launch
    def launch(self, ws, profile: Optional[SpinProfile] = None,
               stream=None) -> SpinProfile:
        """Start a spin. Always succeeds — anything in flight is discarded."""
        p = profile or draw_profile(ws)
        self.profile = p
        self._build(p)
        self._stream = stream if stream is not None else entropy.spin_stream()
        self.wheel.angle = -self.angle * _DEG        # carry on from where it rests
        self.wheel.angular_velocity = 0.0            # a real wheel starts still
        self.omega = 0.0
        self.elapsed = 0.0
        self.revolutions = 0.0
        self._noise = 0.0
        self._push_left = p.push_time
        self._still_for = 0.0
        self._leftover = 0.0
        self.blew_up = False
        self.settled = False
        if self.hits is not None:
            self.hits.clear()
        return p

    def force_settle(self):
        """Stop, right now, from any state. The public escape hatch."""
        if self.wheel is not None:
            try:
                self.wheel.angular_velocity = 0.0
            except Exception:                              # pragma: no cover
                pass
        self.omega = 0.0
        self.settled = True
        self._push_left = 0.0
        self._leftover = 0.0
        self._stream = None

    # --------------------------------------------------------------- stepping
    def advance(self, dt: float) -> bool:
        """Consume `dt` seconds of wall clock. True the moment it settles."""
        if self.settled or self.space is None:
            return False
        dt = max(0.0, min(1.0, float(dt)))     # ignore a freeze longer than 1 s
        budget = self._leftover + dt
        guard = 0
        while budget > 0.0:
            h = self._pick_step()
            if budget < h:
                self._leftover = budget
                return False
            budget -= h
            guard += 1
            if self._substep(h):
                self._leftover = 0.0
                return True
            # A hard cap so one enormous dt can never block the UI thread. The
            # remainder is dropped: staying inside the time limit matters far
            # more than replaying a stall frame for frame.
            if guard >= 6000:
                self._leftover = 0.0
                return False
        self._leftover = 0.0
        return False

    def _pick_step(self) -> float:
        w = abs(self.wheel.angular_velocity)
        if w > _OMEGA_HI:
            return _STEP_FAST
        if w > _OMEGA_LO:
            return _STEP_MED
        return _STEP_SLOW

    def _substep(self, h: float) -> bool:
        p = self.profile
        wheel = self.wheel
        # Chipmunk's angle grows counter-clockwise; the wheel is drawn with a
        # clockwise-positive angle, so the two are mirrored throughout. Work in
        # Chipmunk's frame here and mirror once at the end.
        w = wheel.angular_velocity                      # rad/s, CCW positive
        speed = w if w >= 0.0 else -w
        self.elapsed += h

        torque = 0.0

        # The hand. A constant push in the chosen direction for push_time,
        # backing off as the wheel catches up so it does not overshoot.
        if self._push_left > 0.0:
            slip = 1.0 - speed / p.target_omega
            if slip > 0.0:
                torque += -p.direction * p.hand_torque * slip
            self._push_left -= h

        torque -= p.viscous * w                          # bearing oil
        torque -= p.quadratic * w * speed                # air

        # Dry friction: constant magnitude, opposing motion. This is what brings
        # a real wheel to rest in finite time; viscous drag alone only ever
        # approaches zero.
        stop_band = p.bearing_torque * h / p.inertia
        if speed > stop_band:
            torque -= p.bearing_torque if w > 0.0 else -p.bearing_torque
        elif speed > 0.0:
            torque -= w * p.inertia / h                  # cancels exactly

        # Bearing noise, scaled by how fast the bearing is turning.
        gain = math.sqrt(speed / 8.0)
        if gain > 1.0:
            gain = 1.0
        self._noise += (-self._noise / p.noise_tau) * h \
            + p.noise_sigma * gain * math.sqrt(h) * self._stream.gauss(0.0, 1.0)
        torque += self._noise

        if self.elapsed > p.brake_after:
            over = self.elapsed - p.brake_after
            torque -= w * p.inertia * over * (0.8 + 0.6 * over)
            self._noise *= 0.985

        wheel.torque = torque
        self.space.step(h)

        w = wheel.angular_velocity
        raw_angle = -wheel.angle * _RAD

        # A solver that has produced a NaN will never satisfy any stop
        # condition, so the wheel would spin until the end of time and the show
        # would sit on SPINNING until someone restarted the app. Checked
        # explicitly rather than hoped away.
        if not (math.isfinite(w) and math.isfinite(raw_angle)):
            self.force_settle()
            self.blew_up = True
            return True

        self.omega = -w * _RAD
        self.angle = raw_angle % 360.0
        self.flapper_angle = self.flapper.angle * _RAD
        self.revolutions += abs(w) * h / (2.0 * math.pi)

        # At rest only after being genuinely still for a continuous window. A
        # wheel rocking back against the flapper passes through zero speed
        # repeatedly, and calling any of those moments "stopped" is how it ends
        # up parked mid-rock with the show already moving on.
        if abs(w) < _REST_OMEGA:
            self._still_for += h
            if self._still_for >= _REST_WINDOW:
                self.force_settle()
                return True
        else:
            self._still_for = 0.0

        if self.elapsed >= p.hard_stop:
            self.force_settle()
            return True
        return False

    def run_to_rest(self, ws, profile=None, stream=None) -> float:
        """Integrate straight to the stop, as fast as Python will go. Used by
        the measurements, which have no interest in animating the spins."""
        self.launch(ws, profile, stream)
        while not self.settled:
            self._substep(self._pick_step())
        return self.angle


class _AnalyticSim:
    """Fallback for machines without pymunk: the same torque model integrated by
    hand, with the peg strikes modelled as an impulse train rather than solved
    as collisions.

    It is a good wheel — uniform, unpredictable, bounded, and it stops the same
    way — but it is less chaotic than the real thing, because an analytic kick
    does not feed back into a flapper that has its own state. The Wheel page
    says so out loud rather than quietly pretending the two are equivalent.
    """

    backend = "builtin"

    def __init__(self):
        self.profile: Optional[SpinProfile] = None
        self.angle = 0.0
        self.omega = 0.0
        self.flapper_angle = 0.0
        self.elapsed = 0.0
        self.revolutions = 0.0
        self.strikes = 0
        self.settled = True
        self.blew_up = False
        self.hits: Optional[list] = None
        self._stream = None
        self._noise = 0.0
        self._push_left = 0.0
        self._still_for = 0.0
        self._leftover = 0.0
        self._w = 0.0               # rad/s, clockwise positive
        self._peg_slot = 0

    def launch(self, ws, profile=None, stream=None) -> SpinProfile:
        p = profile or draw_profile(ws)
        self.profile = p
        self._stream = stream if stream is not None else entropy.spin_stream()
        self._w = 0.0
        self._peg_slot = math.floor((self.angle + p.peg_phase)
                                    / (360.0 / p.peg_count))
        if self.hits is not None:
            self.hits.clear()
        self.omega = 0.0
        self.elapsed = 0.0
        self.revolutions = 0.0
        self.strikes = 0
        self._noise = 0.0
        self._push_left = p.push_time
        self._still_for = 0.0
        self._leftover = 0.0
        self.flapper_angle = 0.0
        self.blew_up = False
        self.settled = False
        return p

    def force_settle(self):
        self._w = 0.0
        self.omega = 0.0
        self.settled = True
        self._push_left = 0.0
        self._leftover = 0.0
        self._stream = None

    def advance(self, dt: float) -> bool:
        if self.settled:
            return False
        dt = max(0.0, min(1.0, float(dt)))
        budget = self._leftover + dt
        n = int(budget / _STEP_SLOW)
        self._leftover = budget - n * _STEP_SLOW
        for _ in range(min(n, 3000)):
            if self._substep(_STEP_SLOW):
                return True
        return False

    def _substep(self, h: float) -> bool:
        p = self.profile
        w = self._w
        speed = w if w >= 0.0 else -w
        self.elapsed += h
        torque = 0.0

        if self._push_left > 0.0:
            slip = 1.0 - speed / p.target_omega
            if slip > 0.0:
                torque += p.direction * p.hand_torque * slip
            self._push_left -= h

        torque -= p.viscous * w
        torque -= p.quadratic * w * speed
        stop_band = p.bearing_torque * h / p.inertia
        if speed > stop_band:
            torque -= p.bearing_torque if w > 0.0 else -p.bearing_torque
        elif speed > 0.0:
            torque -= w * p.inertia / h

        # Peg strikes: a restoring kick each time a peg passes the flapper,
        # scaled against this spin's dry friction. Using the pymunk spring
        # constant here would be three orders of magnitude too strong.
        spacing = 360.0 / p.peg_count
        phase = ((self.angle - p.peg_phase) % spacing) / spacing
        kick = math.sin(phase * 2.0 * math.pi)
        if speed > 0.05:
            torque -= math.copysign(p.bearing_torque * 0.5 * abs(kick), w)
            # one strike per peg crossing, not one per substep near a peg
            crossed = (abs(w) * _RAD * h) / spacing
            if phase < crossed or phase > 1.0 - crossed:
                self.strikes += 1
        self.flapper_angle = 14.0 * kick

        gain = math.sqrt(speed / 8.0)
        if gain > 1.0:
            gain = 1.0
        self._noise += (-self._noise / p.noise_tau) * h \
            + p.noise_sigma * gain * math.sqrt(h) * self._stream.gauss(0.0, 1.0)
        torque += self._noise

        if self.elapsed > p.brake_after:
            over = self.elapsed - p.brake_after
            torque -= w * p.inertia * over * (0.8 + 0.6 * over)
            self._noise *= 0.985

        w += (torque / p.inertia) * h
        self._w = w
        self.omega = w * _RAD
        self.angle = (self.angle + w * _RAD * h) % 360.0
        self.revolutions += abs(w) * h / (2.0 * math.pi)

        # A peg passing under the flapper is a strike, here as in the real
        # solver — counted on the crossing itself rather than estimated.
        slot = math.floor((self.angle + p.peg_phase) / spacing)
        if slot != self._peg_slot:
            self._peg_slot = slot
            if speed > 0.05 and self.hits is not None and len(self.hits) < 512:
                self.hits.append((self.elapsed, speed * PEG_RING * 0.6))

        if abs(w) < _REST_OMEGA:
            self._still_for += h
            if self._still_for >= _REST_WINDOW:
                self.force_settle()
                return True
        else:
            self._still_for = 0.0

        if self.elapsed >= p.hard_stop:
            self.force_settle()
            return True
        return False

    def run_to_rest(self, ws, profile=None, stream=None) -> float:
        self.launch(ws, profile, stream)
        while not self.settled:
            self._substep(_STEP_SLOW)
        return self.angle


def new_sim():
    """The best simulator this machine can run."""
    return _PymunkSim() if HAVE_PYMUNK else _AnalyticSim()


def backend_name() -> str:
    if HAVE_PYMUNK:
        return f"pymunk / Chipmunk2D {PYMUNK_VERSION}"
    return "built-in integrator (pymunk not installed)"


def backend_note() -> str:
    if HAVE_PYMUNK:
        return (f"A 1.5 m, {WHEEL_MASS:.0f} kg wheel "
                f"(I = {WHEEL_MOMENT:.1f} kg&middot;m&sup2;) on a pivot, with a "
                f"ring of steel pegs and a {FLAPPER_MASS * 1000:.0f} g flapper "
                f"hanging on it under gravity. The app sets one torque per "
                f"substep &mdash; hand, bearing, air, dry friction, noise "
                f"&mdash; and Chipmunk2D does the rest. Where it lands is not "
                f"computed anywhere.")
    return ("pymunk is not installed, so the built-in integrator is running "
            "instead. Same torque model and the same kind of stop, but the peg "
            "strikes are modelled rather than solved, so it is less chaotic. "
            "Install it with:  pip install pymunk")


# ================================================== draw mode, physically shaped
class DrawMotion:
    """The animation draw mode plays once the winner is known.

    It used to be a quintic ease-out: maximum speed at t = 0 (a wheel that
    teleports to full speed), and a mathematically smooth tail that no real
    wheel produces. This builds the path the way the physics mode would:

      push      the hand accelerates the wheel over its push time, hardest at
                first and easing off as the rim catches up with the hand
      coast     d(omega)/dt = -(dry + viscous*omega + air*omega^2) / I with this
                spin's own randomly drawn losses — air drag dominates at speed,
                dry friction in the crawl, so it slows quickly at first and then
                lingers, exactly the shape of a real coast-down
      rock      optionally the wheel climbs one more peg, fails, and rolls back
                against the flapper: a damped return from a small overshoot

    The path is integrated once in real units, then stretched in time and angle
    so it starts where the wheel is, takes the chosen duration and finishes on
    the pre-drawn angle exactly. Stretching changes the scale, not the shape.
    """

    SAMPLES = 600

    def __init__(self, start: float, travel: float, duration: float,
                 push_time: float, overshoot: float, rng):
        self.start = float(start)
        self.direction = 1.0 if travel >= 0 else -1.0
        self.travel = abs(float(travel))
        self.overshoot = max(0.0, float(overshoot))

        # damped rock-back: starts at +overshoot with zero velocity, so it joins
        # the coast without a jump in either position or speed
        self._zeta = rng.uniform(0.34, 0.48)
        self._wd = math.pi / rng.uniform(0.30, 0.40)
        self._wn = self._wd / math.sqrt(1.0 - self._zeta ** 2)
        if self.overshoot > 0.0:
            # run until the wobble is below 0.05 degrees, i.e. invisible
            decay = self._zeta * self._wn
            self.rock_time = max(0.4, min(1.8, math.log(
                max(1.0001, self.overshoot / 0.05)) / decay))
        else:
            self.rock_time = 0.0
        self.duration = max(0.6, float(duration))
        self.main_time = max(0.5, self.duration - self.rock_time)

        # ---- integrate one physical coast-down, in SI units ----------------
        inertia = WHEEL_MOMENT
        w0 = rng.uniform(10.0, 14.0)                     # rad/s
        dry = rng.uniform(0.55, 1.25)
        visc = rng.uniform(0.20, 0.42)
        air = rng.uniform(0.013, 0.030)
        t_push = max(0.15, min(1.2, float(push_time)))
        ts, th = [0.0], [0.0]
        t, theta = 0.0, 0.0
        dt = 1.0 / 400.0
        # push: omega = w0 * (1 - (1 - t/tp)^2)  -> hardest at first
        n_push = max(4, int(t_push / dt))
        for i in range(1, n_push + 1):
            tt = i * dt
            u = min(1.0, tt / t_push)
            w = w0 * (1.0 - (1.0 - u) ** 2)
            theta += w * dt
            t = tt
            ts.append(t)
            th.append(theta)
        w = w0
        guard = 0
        while w > 0.0 and guard < 400000:
            guard += 1
            decel = (dry + visc * w + air * w * w) / inertia
            w = max(0.0, w - decel * dt)
            theta += w * dt
            t += dt
            ts.append(t)
            th.append(theta)
        total_t, total_th = max(1e-6, t), max(1e-6, theta)

        # resample onto a uniform grid of normalised time -> normalised angle
        self._table = []
        j = 0
        for k in range(self.SAMPLES + 1):
            target = total_t * k / self.SAMPLES
            while j < len(ts) - 2 and ts[j + 1] < target:
                j += 1
            t0, t1 = ts[j], ts[j + 1]
            f = 0.0 if t1 <= t0 else (target - t0) / (t1 - t0)
            self._table.append((th[j] + (th[j + 1] - th[j]) * f) / total_th)
        self._table[-1] = 1.0

    def _main(self, u: float) -> float:
        u = max(0.0, min(1.0, u))
        x = u * self.SAMPLES
        i = min(self.SAMPLES - 1, int(x))
        f = x - i
        return self._table[i] + (self._table[i + 1] - self._table[i]) * f

    def angle_at(self, t: float) -> float:
        """Unwrapped wheel angle (degrees) at `t` seconds into the spin."""
        span = self.travel + self.overshoot
        if t < self.main_time:
            along = span * self._main(t / self.main_time)
        elif self.rock_time > 0.0 and t < self.main_time + self.rock_time:
            tau = t - self.main_time
            env = math.exp(-self._zeta * self._wn * tau)
            x = self.overshoot * env * (
                math.cos(self._wd * tau)
                + (self._zeta * self._wn / self._wd) * math.sin(self._wd * tau))
            along = self.travel + x
        else:
            along = self.travel
        return self.start + self.direction * along

    def finished(self, t: float) -> bool:
        return t >= self.main_time + self.rock_time


# ============================================================== slice geometry
def slice_bounds(weights: Sequence[float]) -> List[Tuple[float, float]]:
    """[(start, end), ...] in degrees clockwise from the pointer at 12 o'clock.

    Zero-weight entries collapse to zero-width slices, which is deliberate: they
    can never win, and the wheel shows exactly that.
    """
    clean = [max(0.0, float(w)) for w in weights]
    if not clean:
        return []
    total = sum(clean)
    if total <= 0.0:
        clean = [1.0] * len(clean)
        total = float(len(clean))
    out: List[Tuple[float, float]] = []
    cursor = 0.0
    for w in clean:
        span = (w / total) * 360.0
        out.append((cursor, cursor + span))
        cursor += span
    out[-1] = (out[-1][0], 360.0)        # absorb float drift into the last one
    return out


def angle_to_index(angle: float, weights: Sequence[float]) -> int:
    """Which slice sits under the pointer when the wheel rests at `angle`.

    Slices are laid clockwise from the top and the wheel rotates clockwise, so
    the slice at the pointer is the one whose span contains (360 - angle).
    """
    bounds = slice_bounds(weights)
    if not bounds:
        return -1
    a = (360.0 - (float(angle) % 360.0)) % 360.0
    for i, (lo, hi) in enumerate(bounds):
        if hi > lo and lo <= a < hi:
            return i
    for i in range(len(bounds) - 1, -1, -1):          # last non-empty slice
        if bounds[i][1] > bounds[i][0]:
            return i
    return len(bounds) - 1


def index_to_angle(index: int, weights: Sequence[float],
                   inset: float = 0.5) -> float:
    """The wheel rotation that parks `index` under the pointer.

    `inset` is where inside the slice to aim, 0..1. Draw mode uses a random
    value so the wheel does not park on the identical spot every time it picks
    the same answer — which is how someone spots a pre-drawn result.
    """
    bounds = slice_bounds(weights)
    if not bounds:
        return 0.0
    index = max(0, min(len(bounds) - 1, int(index)))
    lo, hi = bounds[index]
    target = lo + (hi - lo) * max(0.02, min(0.98, inset))
    return (360.0 - target) % 360.0


# ================================================================ measurements
def uniformity_test(ws, spins: int = 600, bins: int = 36,
                    progress=None, should_stop=None) -> dict:
    """Chi-square the landing angle against a flat distribution."""
    bins = max(8, int(bins))
    spins = max(bins * 8, int(spins))
    counts = [0] * bins
    sim = new_sim()
    width = 360.0 / bins
    total_seconds = worst_seconds = total_turns = total_strikes = 0.0
    angles: List[float] = []
    done = 0
    for i in range(spins):
        sim.run_to_rest(ws)
        counts[int(sim.angle / width)] += 1
        total_seconds += sim.elapsed
        total_turns += sim.revolutions
        total_strikes += sim.strikes
        worst_seconds = max(worst_seconds, sim.elapsed)
        angles.append(sim.angle)
        done = i + 1
        if (i & 15) == 0:
            if should_stop is not None and should_stop():
                break
            if progress is not None:
                progress(i / spins)
    expected = done / bins if done else 0.0
    chi2 = sum((c - expected) ** 2 / expected for c in counts) if expected else 0.0
    return {
        "spins": done, "bins": bins, "chi2": chi2, "df": bins - 1,
        "p": _chi2_sf(chi2, bins - 1), "expected": expected,
        "min_bin": min(counts), "max_bin": max(counts), "counts": counts,
        "serial_r": _serial_correlation(angles),
        "mean_seconds": total_seconds / done if done else 0.0,
        "max_seconds": worst_seconds,
        "mean_turns": total_turns / done if done else 0.0,
        "mean_strikes": total_strikes / done if done else 0.0,
    }


def weight_test(ws, weights: Sequence[float], spins: int = 600,
                progress=None, should_stop=None) -> dict:
    """Do the slices win as often as their chance weights say?"""
    clean = [max(0.0, float(w)) for w in weights] or [1.0]
    if sum(clean) <= 0:
        clean = [1.0] * len(clean)
    total = sum(clean)
    bounds = slice_bounds(clean)
    hits = [0] * len(clean)
    sim = new_sim()
    spins = max(100, int(spins))
    for i in range(spins):
        sim.run_to_rest(ws)
        a = (360.0 - sim.angle) % 360.0
        for idx, (lo, hi) in enumerate(bounds):
            if hi > lo and lo <= a < hi:
                hits[idx] += 1
                break
        if (i & 15) == 0:
            if should_stop is not None and should_stop():
                break
            if progress is not None:
                progress(i / spins)
    n = sum(hits) or 1
    rows = []
    chi2 = 0.0
    for i, w in enumerate(clean):
        expected = (w / total) * n
        if expected > 0:
            chi2 += (hits[i] - expected) ** 2 / expected
        rows.append({"index": i, "want": 100.0 * w / total,
                     "got": 100.0 * hits[i] / n, "hits": hits[i]})
    df = max(1, len(clean) - 1)
    return {"spins": n, "rows": rows, "chi2": chi2, "df": df,
            "p": _chi2_sf(chi2, df)}


def measure_chaos(ws, trials: int = 24) -> dict:
    """Is the wheel genuinely chaotic, or just noisy? Both are reported.

    Each trial builds one machine and runs it three ways:

      A  the reference spin
      B  identical machine, identical bearing noise, hand torque changed by one
         part in 10^12 — the strict chaos test
      C  identical machine, a fresh draw of bearing noise — how much of the
         outcome is still being decided after the wheel is let go

    90 degrees is the average separation of two unrelated angles, so that is the
    ceiling for both figures.
    """
    lyap, fresh = [], []
    for _ in range(max(4, int(trials))):
        profile = draw_profile(ws)
        seed = entropy.randint(0, 2 ** 62)

        a = new_sim()
        a.run_to_rest(ws, profile, entropy.spin_stream(seed))

        nudged = SpinProfile()
        for slot in SpinProfile.__slots__:
            setattr(nudged, slot, getattr(profile, slot))
        nudged.hand_torque = profile.hand_torque * (1.0 + 1e-12)
        b = new_sim()
        b.run_to_rest(ws, nudged, entropy.spin_stream(seed))
        lyap.append(_gap(a.angle, b.angle))

        c = new_sim()
        c.run_to_rest(ws, profile, entropy.spin_stream())
        fresh.append(_gap(a.angle, c.angle))

    lyap.sort()
    return {
        "trials": len(lyap),
        "backend": new_sim().backend,
        "perturbation_degrees": sum(lyap) / len(lyap),
        "perturbation_median": lyap[len(lyap) // 2],
        "chaotic_fraction": sum(1 for g in lyap if g > 10.0) / len(lyap),
        "fresh_noise_degrees": sum(fresh) / len(fresh),
    }


def _gap(a: float, b: float) -> float:
    d = abs(a - b) % 360.0
    return min(d, 360.0 - d)


# ------------------------------------------------------------------ statistics
def _serial_correlation(values: Sequence[float]) -> float:
    """Lag-1 correlation of successive landing angles, on the unit circle.

    Plain Pearson on degrees is meaningless for an angle — 359 and 1 are
    neighbours — so this correlates the unit vectors instead. Near zero means
    knowing where the last spin stopped tells you nothing about the next.
    """
    n = len(values) - 1
    if n < 2:
        return 0.0
    xs = [math.cos(v * _DEG) for v in values]
    ys = [math.sin(v * _DEG) for v in values]
    mx = sum(xs) / len(xs)
    my = sum(ys) / len(ys)
    num = sum((xs[i] - mx) * (xs[i + 1] - mx) + (ys[i] - my) * (ys[i + 1] - my)
              for i in range(n))
    den = sum((x - mx) ** 2 + (y - my) ** 2 for x, y in zip(xs, ys))
    return num / den if den else 0.0


def _chi2_sf(chi2: float, df: int) -> float:
    """P(X > chi2) for a chi-square with `df` degrees of freedom.

    Wilson-Hilferty cube-root normal approximation, good to about three decimals
    for df >= 8 — all the Wheel page needs, and it avoids pulling in SciPy for a
    single number.
    """
    if df <= 0 or chi2 <= 0:
        return 1.0
    t = (chi2 / df) ** (1.0 / 3.0)
    m = 1.0 - 2.0 / (9.0 * df)
    s = math.sqrt(2.0 / (9.0 * df))
    return 0.5 * math.erfc(((t - m) / s) / math.sqrt(2.0))


def verdict(p: float) -> str:
    if p < 0.001:
        return "BIASED"
    if p < 0.01:
        return "suspicious"
    return "uniform"
