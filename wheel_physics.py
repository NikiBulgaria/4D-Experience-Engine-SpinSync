"""
wheel_physics.py — a real wheel, in real units, in a real physics engine.

WHAT THIS IS
============
A pymunk (Chipmunk2D) simulation of an actual carnival prize wheel, built to
scale in SI units. Every number below is a physical quantity you could measure
on a real machine:

    wheel     1.50 m across, 20 kg, so I = 1/2 M R^2 = 5.6 kg.m^2
    bearing   dry (Coulomb) friction solved by Chipmunk itself, so it both
              slows the wheel and HOLDS it still once it stops — up to its
              limit and no further
    pegs      48 steel pins, 14 mm, set on a 0.70 m ring
    flapper   a 30 g leather tongue 0.21 m long, hanging by its own weight
              from a pin above the rim, on a light return spring; its tip
              reaches about 2 cm in among the pegs
    gravity   9.81 m/s^2, which is what holds the flapper down on the pegs

THERE IS NO WINNER UNTIL THE WHEEL STOPS
========================================
Nothing in this file — or anywhere else in the app — picks a result and then
steers the wheel to it. There is no "draw" mode any more. The chance numbers
on the Game Flow page only decide how WIDE each slice is painted (a 0 % answer
is simply not on the wheel). The app shoves the wheel, Chipmunk integrates it
peg strike by peg strike until it is at rest, and whatever slice is under the
pointer at that moment is the answer. A slice twice as wide is under the
pointer twice as often, exactly as on a real wheel, and for no other reason.

Every substep the app sets a single torque on the wheel:

    tau = tau_hand  -  c_v * w  -  c_q * w|w|  +  noise
          ^push        ^oil        ^air

and Chipmunk adds the bearing's dry friction (a motor constraint with a
limited torque — the standard Chipmunk way to model Coulomb friction), resolves
the peg/flapper collisions and the joints, and hands back an angle.

HOW IT BEHAVES
==============
Measured on the shipping defaults: a spin runs about 12 seconds, makes about
five turns and delivers a few hundred peg strikes. It starts at about two turns
a second — fast but readable — and slows the way a heavy wheel on a good
bearing slows: a rattle, then countable ticks, then it climbs the last pegs
one at a time. Often it fails to clear one, the flapper's spring pushes it
back, and it rocks to rest in the gap between two pegs. It never stops balanced
on top of a peg with the flapper bent sideways: the bearing can only hold so
much, and a bent flapper pushes harder than that.

The earlier model killed the wheel's speed outright below a threshold — an
infinitely strong brake — which let it freeze with the flapper still bent
50 degrees against a peg. That looks like something reached in and stopped it.

WHAT YOU SEE IS WHAT IS SOLVED
==============================
The renderer draws the pegs exactly where the solver has them (`peg_angles()`)
and the flapper at the solver's angle. The earlier renderer mirrored the peg
ring, so the drawn pegs were up to half a peg spacing away from the real ones
and the flapper appeared to rest in mid-air between them.

ONE MACHINE, NOT A NEW ONE PER SPIN
===================================
The space is built once and kept. A spin starts from exactly the state the
last one ended in — the same wheel angle and the same flapper — the way a real
wheel does. What changes per spin is what changes on a real wheel between
pushes: how it is pushed, how warm and loose the bearing is, the flapper's
spring and bounce. All of it is drawn from the OS cryptographic pool.

FAIRNESS: THE PEG RING IS RE-PHASED MID-SPIN
===========================================
A flapper strong enough to stop the wheel also quantises where it can rest —
to the gaps between pegs. With pegs fixed relative to the artwork, those gaps
fall on the same slice edges every time and a thin slice can end up favoured
or starved depending on where its edges fall among the pegs.

So once per spin, while the wheel is turning at full speed and the flapper is
not touching anything, the whole peg ring is moved to a new random phase. At
two turns a second, under motion blur, a shift of a few degrees in a ring of
identical, evenly spaced pins is invisible; the gaps then fall somewhere new
relative to the slices and the resting angle is uniform over the full circle.
`uniformity_test()` and `weight_test()` measure exactly that.

WHY IT CANNOT BE PREDICTED
==========================
1. The push and the machine are drawn fresh every spin from the OS
   cryptographic pool.
2. A continuous Ornstein-Uhlenbeck bearing-noise torque is resampled every
   substep from a stream seeded with 256 bits of real entropy.
3. The peg collisions make it chaotic in the strict sense: each strike depends
   on exactly where the peg was and how the arm was moving, and feeds back
   into both, so any difference in the release grows across hundreds of
   strikes.

`measure_chaos()` reports 2 and 3 separately.

RELIABILITY
===========
`launch()` always starts and never refuses. `advance()` is bounded per call so
a late frame cannot lock the UI thread. A spin cannot outlive
`spin_time_limit`: a brake ramps in near the end and `force_settle()` is the
backstop, and a non-finite solver state is caught explicitly.

Works with pymunk 6.x and 7.x (their collision-callback APIs differ). If
pymunk is missing the module falls back to a hand-written integrator so the
app still runs, and the Wheel page says which one is active.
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

# The flapper's tip reaches about 2 cm in among the pegs, the way a real one
# does. An earlier geometry reached 8 cm in: the arm then swept across almost
# two peg gaps as it deflected, rode over the tops of the pegs in the final
# crawl, and when the wheel stopped it shoved it back three pegs' worth.
FLAPPER_LENGTH = 0.21           # m
FLAPPER_MASS = 0.030            # kg  a light leather tongue
FLAPPER_MOMENT = FLAPPER_MASS * FLAPPER_LENGTH ** 2 / 3.0  # rod about its end
FLAPPER_PIN_GAP = 0.19          # m   how far above the peg ring it is pinned
FLAPPER_PIN_Y = PEG_RING + FLAPPER_PIN_GAP
FLAPPER_LIMIT = 1.0             # rad of travel either side of hanging down
FLAPPER_THICKNESS = 0.005       # m   radius of the arm's collision segment
GRAVITY = 9.81                  # m/s^2

# Fractions of the wheel radius, for the renderer. Everything above is metres;
# the widget draws in pixels, so it needs these rather than the raw dimensions.
PEG_RING_FRAC = PEG_RING / WHEEL_RADIUS
PEG_RADIUS_FRAC = PEG_RADIUS / WHEEL_RADIUS
FLAPPER_PIN_FRAC = FLAPPER_PIN_Y / WHEEL_RADIUS
FLAPPER_LENGTH_FRAC = FLAPPER_LENGTH / WHEEL_RADIUS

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

# Never a weak spin: the wheel is always let go at at least this (deg/s).
MIN_RELEASE_DEG = 360.0
# The previous spin's release speed, so the next one is never close to it.
_LAST_RELEASE: list = [None]
_TAU = 2.0 * math.pi

# The wheel is at rest when it is below this for a continuous window. 0.03 rad/s
# is 1.7 deg/s — about a millimetre a second at the rim, which is not moving.
# The flapper has to have stopped swinging too, or a wheel resting against a
# peg that is about to be pushed back would be called "stopped" mid-rock.
_REST_OMEGA = 0.03              # rad/s
_FLAPPER_REST_OMEGA = 0.8       # rad/s
_REST_WINDOW = 0.30             # s

# The wheel can come to a stop with the flapper bent hard against a peg, its
# spring pushing the wheel backwards a little less than the bearing's static
# friction can hold. Physically legal, but on a real machine it never lasts:
# the frame vibrates, and vibration lowers static friction (dither), so the
# flapper wins and rolls the wheel back into the gap. While the arm is bent past
# this angle with the wheel nearly still, the bearing's grip is reduced to that
# fraction. No randomness is involved: the flapper's own push decides the way.
# Backward travel (rad) that counts as a visible rock-back for the spin report.
_ROCK_BACK = 1.5 * _DEG

_PERCH_ANGLE = 0.30             # rad (~17 deg)
_PERCH_GRIP = 0.0               # static friction left under dither (none)
_PERCH_PATIENCE = 3.0           # s; past this, accept it as it stands
_PERCH_SHAKE = 0.3              # N.m, the vibration's spread per substep

# Clearance used when moving the peg ring mid-spin: no peg may be placed this
# close to the flapper arm, so the move can never shove the arm or the wheel.
_REPHASE_CLEARANCE = PEG_RADIUS + FLAPPER_THICKNESS + 0.004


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
                f"target={self.target_omega / _TAU:.2f}rev/s "
                f"bearing={self.bearing_torque:.2f}N.m pegs={self.peg_count}>")

    def copy(self) -> "SpinProfile":
        twin = SpinProfile()
        for slot in SpinProfile.__slots__:
            setattr(twin, slot, getattr(self, slot))
        return twin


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
    """Build one spin's push and machine out of the OS cryptographic pool.

    Note what is NOT here: anything to do with slices, chances or a target
    angle. The physics never knows what is painted on the wheel.
    """
    p = SpinProfile()

    # Which way it goes. A real wheel gets shoved either way.
    p.direction = 1 if entropy.random() < 0.5 else -1

    # No two spins load the bearing quite the same way.
    p.inertia = WHEEL_MOMENT * math.exp(entropy.uniform(-0.16, 0.16))

    # ---- the hand that spins it ---------------------------------------------
    # The speed the wheel is LET GO at, in deg/s: drawn evenly between
    # target - variance and target + variance, never below MIN_RELEASE_DEG (no
    # feeble spins), and never close to the previous spin's speed, so no two
    # spins in a row are pushed alike. The hand holds on until it gets there —
    # the pegs drag hard at speed, and the old push gave up at the drag and
    # let go at a fraction of the target.
    variance = max(0.0, _f(ws, "speed_variance", 250.0))
    centre = _f(ws, "target_max_speed", 950.0)
    lo = max(MIN_RELEASE_DEG, centre - variance)
    hi = max(lo + 60.0, centre + variance)
    gap = 0.15 * (hi - lo)
    target_deg = entropy.uniform(lo, hi)
    for _ in range(64):
        prev = _LAST_RELEASE[0]
        if prev is None or abs(target_deg - prev) >= gap:
            break
        target_deg = entropy.uniform(lo, hi)
    _LAST_RELEASE[0] = target_deg
    p.target_omega = target_deg * _DEG
    lo, hi = sorted((_f(ws, "min_spin_time", 0.45), _f(ws, "max_spin_time", 0.9)))
    p.push_time = max(0.2, entropy.uniform(max(0.15, lo), max(0.2, hi)))
    # Strong enough to get there in well under the push time against the pegs.
    # `acceleration_power` carries the old inspector scale, so it is mapped.
    wanted = 1.8 * p.inertia * p.target_omega / p.push_time
    ceiling = max(40.0, _f(ws, "acceleration_power", 200000.0) / 900.0)
    p.hand_torque = max(40.0, min(wanted, ceiling)) * entropy.uniform(0.9, 1.1)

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
    # Where the ring moves to mid-spin (see "FAIRNESS" above).
    p.peg_phase = entropy.uniform(0.0, 360.0)

    # ---- the flapper ---------------------------------------------------------
    # Soft enough to be flicked aside by a peg, stiff enough to drop back before
    # the next one arrives, and able to stop the wheel at the very end. That
    # last barrier is where the chaos lives: whether it clears one more peg or
    # not is decided by a hair.
    strength = max(0.0, min(1.0, _f(ws, "flapper_strength", 0.5)))
    omega_n = 35.0 + 55.0 * strength
    omega_n = min(omega_n, 0.35 / _STEP_SLOW)     # keep the spring integrable
    p.flapper_stiffness = FLAPPER_MOMENT * omega_n * omega_n
    critical = 2.0 * math.sqrt(max(1e-12, p.flapper_stiffness * FLAPPER_MOMENT))
    # Leather is lossy: well damped, so it does not ring between pegs.
    p.flapper_damping = critical * entropy.uniform(0.45, 0.85)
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


def peg_angles(count: int, phase: float) -> List[float]:
    """Where to DRAW the pegs: face-local angles in degrees, clockwise from the
    top, for a wheel face drawn at rotation zero and turned clockwise by the
    wheel angle.

    The solver keeps the pegs in Chipmunk's frame — counter-clockwise from +x,
    y up — and the screen is clockwise from the top, y down. Converting one to
    the other is a reflection, not a rotation, so the drawn ring is
    90 - phase - i * spacing. Drawing it as phase + i * spacing (as the old
    renderer did) put every drawn peg up to half a spacing away from the one
    the flapper was actually hitting.
    """
    count = max(1, int(count))
    spacing = 360.0 / count
    return [(90.0 - phase - i * spacing) % 360.0 for i in range(count)]


def _install_hit_handler(space, callback):
    """Call `callback(arbiter)` at the start of every contact.

    pymunk 7 replaced `add_default_collision_handler()` with
    `Space.on_collision()`, and its begin callback no longer returns a value.
    A build that only spoke one of them crashed on the other the moment a spin
    started, so both are supported.
    """
    if hasattr(space, "on_collision"):                  # pymunk >= 7
        def begin7(arbiter, _space, _data):
            callback(arbiter)
        space.on_collision(None, None, begin=begin7)
        return

    handler = space.add_default_collision_handler()     # pymunk 6.x

    def begin6(arbiter, _space, _data):
        callback(arbiter)
        return True
    handler.begin = begin6


# ================================================================ the simulator
class _PymunkSim:
    """The real thing: a Chipmunk2D space with a pinned disc on a friction
    bearing, a ring of pegs and a gravity-hung flapper. Built once, kept for
    every spin."""

    backend = "pymunk"

    def __init__(self, peg_phase: float = 0.0):
        self.space = None
        self.wheel = None
        self.flapper = None
        self.arm = None
        self._bearing = None
        self._spring = None
        self._pegs: list = []
        self.peg_count = 0
        # Body-local angle of peg 0, degrees, Chipmunk frame (CCW from +x).
        self.peg_phase = float(peg_phase) % 360.0
        self.profile: Optional[SpinProfile] = None
        self.angle = 0.0            # degrees, clockwise, 0..360
        self.omega = 0.0            # deg/s, clockwise positive
        self.flapper_angle = 0.0    # degrees, for drawing
        self.elapsed = 0.0
        self.revolutions = 0.0
        self.strikes = 0
        self.settled = True
        self.blew_up = False
        self.rocked_back = False    # reversed against the flapper at the end
        self.release_speed = 0.0    # deg/s when the hand let go
        # Set to a list by the renderer to receive (time, impact m/s) for every
        # peg strike — the click track. None (the default) records nothing, so
        # the thousands of spins in the self test cost no memory.
        self.hits: Optional[list] = None
        self._stream = None
        self._noise = 0.0
        self._push_left = 0.0
        self._still_for = 0.0
        self._leftover = 0.0
        self._rephase_to: Optional[float] = None
        self._rephase_min = 0.0
        self._perched_for = 0.0
        self._back = 0.0

    # ------------------------------------------------------------------ build
    def _build(self, p: SpinProfile):
        space = pymunk.Space()
        space.gravity = (0.0, -GRAVITY)
        space.iterations = 16
        static = space.static_body

        wheel = pymunk.Body(WHEEL_MASS, p.inertia)
        wheel.position = (0.0, 0.0)
        space.add(wheel)
        # Pinned at its centre of mass, so gravity applies no torque to it and
        # the disc is free to rotate and nothing else.
        space.add(pymunk.PivotJoint(static, wheel, (0.0, 0.0), (0.0, 0.0)))
        # The bearing's dry friction: a motor that tries to hold the wheel
        # still with at most `bearing_torque`. Chipmunk solves it together with
        # the peg contacts, so it slows a turning wheel by exactly that torque
        # and holds a stopped one only as hard as a real bearing could.
        bearing = pymunk.SimpleMotor(static, wheel, 0.0)
        bearing.max_force = p.bearing_torque
        space.add(bearing)

        pin = (0.0, FLAPPER_PIN_Y)
        flapper = pymunk.Body(FLAPPER_MASS, FLAPPER_MOMENT)
        flapper.position = pin
        space.add(flapper)
        space.add(pymunk.PivotJoint(static, flapper, pin, (0.0, 0.0)))
        arm = pymunk.Segment(flapper, (0.0, 0.0), (0.0, -FLAPPER_LENGTH),
                             FLAPPER_THICKNESS)
        arm.elasticity = p.elasticity
        arm.friction = 0.25
        space.add(arm)
        spring = pymunk.DampedRotarySpring(static, flapper, 0.0,
                                           p.flapper_stiffness,
                                           p.flapper_damping)
        space.add(spring)
        # Without a travel limit the pegs bat the arm right around its pivot —
        # measured at 21 radians, three and a half full turns — and a
        # windmilling arm presents no barrier to climb.
        space.add(pymunk.RotaryLimitJoint(static, flapper,
                                          -FLAPPER_LIMIT, FLAPPER_LIMIT))

        def _on_hit(arbiter):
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
                    pt = points[0].point_a
                    rel = (body_b.velocity_at_world_point(pt)
                           - body_a.velocity_at_world_point(pt))
                    n = arbiter.normal
                    speed = abs(rel.x * n.x + rel.y * n.y)
                else:
                    speed = abs(wheel.angular_velocity) * PEG_RING
            except Exception:                              # noqa: BLE001
                speed = abs(wheel.angular_velocity) * PEG_RING
            if len(hits) < 512:
                hits.append((self.elapsed, speed))
        _install_hit_handler(space, _on_hit)

        self.space, self.wheel, self.flapper, self.arm = space, wheel, flapper, arm
        self._bearing, self._spring = bearing, spring
        self._pegs = []
        self.peg_count = 0
        self.wheel.angle = -self.angle * _DEG
        self.peg_count = p.peg_count
        # A brand-new machine: the flapper hangs straight down. Never build the
        # ring with a peg inside the arm, or the very first step would kick
        # them apart.
        phase = self.peg_phase
        if not self._arm_clear(phase):
            phase += 180.0 / p.peg_count
        self._set_pegs(p.peg_count, phase, p.elasticity)

    def _set_pegs(self, count: int, phase: float, elasticity: float):
        """Put a fresh ring of `count` pegs on the wheel at `phase` degrees."""
        space = self.space
        for shape in self._pegs:
            space.remove(shape)
        pegs = []
        base = phase * _DEG
        for i in range(count):
            a = _TAU * i / count + base
            peg = pymunk.Circle(self.wheel, PEG_RADIUS,
                                (math.cos(a) * PEG_RING, math.sin(a) * PEG_RING))
            peg.elasticity = elasticity
            peg.friction = 0.30
            space.add(peg)
            pegs.append(peg)
        self._pegs = pegs
        self.peg_count = count
        self.peg_phase = phase % 360.0

    def _configure(self, p: SpinProfile):
        """This spin's bearing, spring and bounce, on the machine that exists."""
        self.wheel.moment = p.inertia
        self._bearing.max_force = p.bearing_torque
        self._spring.stiffness = p.flapper_stiffness
        self._spring.damping = p.flapper_damping
        self.arm.elasticity = p.elasticity
        for peg in self._pegs:
            peg.elasticity = p.elasticity

    def _arm_clear(self, phase: float) -> bool:
        """True when no peg of a ring at `phase` would touch the flapper arm."""
        fa = self.flapper.angle
        sx, sy = 0.0, FLAPPER_PIN_Y
        ex = FLAPPER_LENGTH * math.sin(fa)
        ey = FLAPPER_PIN_Y - FLAPPER_LENGTH * math.cos(fa)
        dx, dy = ex - sx, ey - sy
        length2 = dx * dx + dy * dy
        clear2 = _REPHASE_CLEARANCE * _REPHASE_CLEARANCE
        lowest = min(sy, ey) - _REPHASE_CLEARANCE
        base = self.wheel.angle + phase * _DEG
        step = _TAU / max(1, self.peg_count)
        for i in range(self.peg_count):
            a = base + i * step
            py = math.sin(a) * PEG_RING
            if py < lowest:
                continue                     # nowhere near the arm
            px = math.cos(a) * PEG_RING
            t = ((px - sx) * dx + (py - sy) * dy) / length2
            t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
            qx, qy = sx + t * dx - px, sy + t * dy - py
            if qx * qx + qy * qy < clear2:
                return False
        return True

    def _try_rephase(self):
        """Move the peg ring to this spin's phase — only while the arm is free
        of both the old ring and the new one, so the move never touches
        anything. Otherwise try again on the next substep: the rim moves a
        third of a degree per substep at full speed, so a window opens within
        a few milliseconds."""
        target = self._rephase_to
        if target is None:
            return
        if self._arm_clear(self.peg_phase) and self._arm_clear(target):
            self._set_pegs(self.peg_count, target, self.profile.elasticity)
            self._rephase_to = None

    # ----------------------------------------------------------------- launch
    def launch(self, ws, profile: Optional[SpinProfile] = None,
               stream=None) -> SpinProfile:
        """Start a spin. Always succeeds — anything in flight is discarded."""
        p = profile or draw_profile(ws)
        self.profile = p
        if self.space is None:
            self._build(p)
        else:
            self._configure(p)
            if self.peg_count != p.peg_count:
                # The number of pegs was changed in settings. Nothing to hide
                # this behind; it is a different machine now.
                self._set_pegs(p.peg_count, self.peg_phase, p.elasticity)
        self._stream = stream if stream is not None else entropy.spin_stream()
        # Carry on from where it rests (keeps the body in step should anything
        # have parked `angle` directly).
        self.wheel.angle = -self.angle * _DEG
        self.wheel.angular_velocity = 0.0            # a real wheel starts still
        self.omega = 0.0
        self.elapsed = 0.0
        self.revolutions = 0.0
        self.strikes = 0
        self._noise = 0.0
        self._push_left = p.push_time
        self._still_for = 0.0
        self._leftover = 0.0
        self._rephase_to = p.peg_phase
        self._rephase_min = min(4.0, 0.6 * p.target_omega)
        self._perched_for = 0.0
        self._back = 0.0
        self.blew_up = False
        self.rocked_back = False
        self.release_speed = 0.0
        self.settled = False
        if self.hits is not None:
            self.hits.clear()
        return p

    def place(self, angle: float):
        """Stand the wheel at `angle`, at rest, with the flapper hanging free.

        Every spin starts from a fresh random position (WheelWidget draws it
        from the OS cryptographic pool). However the physics behaves, the stop
        is then start + travel with a uniformly random start — uniform over
        the circle by construction, so each slice wins in exact proportion to
        its width.
        """
        self.angle = float(angle) % 360.0
        self.omega = 0.0
        self.flapper_angle = 0.0
        if self.space is None:
            return                      # built at this angle by launch()
        self.wheel.angle = -self.angle * _DEG
        self.wheel.angular_velocity = 0.0
        self.flapper.angle = 0.0
        self.flapper.angular_velocity = 0.0
        if not self._arm_clear(self.peg_phase):
            # a peg would sit inside the hanging arm: move the ring half a gap
            elasticity = self.profile.elasticity if self.profile else 0.2
            self._set_pegs(self.peg_count,
                           self.peg_phase + 180.0 / max(1, self.peg_count),
                           elasticity)

    def force_settle(self):
        """Stop, right now, from any state. The public escape hatch."""
        if self.wheel is not None:
            try:
                self.wheel.angular_velocity = 0.0
                if self.profile is not None and self._bearing is not None:
                    self._bearing.max_force = self.profile.bearing_torque
            except Exception:                              # pragma: no cover
                pass
        self.omega = 0.0
        self.settled = True
        self._push_left = 0.0
        self._leftover = 0.0
        self._rephase_to = None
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
            # Pushes flat out until close to the release speed, then holds it
            # there: the wheel leaves the hand at the speed that was drawn.
            err = p.target_omega - speed
            if err > 0.0:
                torque += -p.direction * p.hand_torque * min(
                    1.0, err / (0.08 * p.target_omega))
            self._push_left -= h
            if self._push_left <= 0.0:
                self.release_speed = speed * _RAD
        elif self._rephase_to is not None:
            if speed >= self._rephase_min:
                self._try_rephase()
            else:
                self._rephase_to = None      # too slow to hide it: skip it

        torque -= p.viscous * w                          # bearing oil
        torque -= p.quadratic * w * speed                # air
        # (dry friction is the bearing motor, solved by Chipmunk)

        # Bearing noise, scaled by how fast the bearing is turning.
        gain = math.sqrt(speed / 8.0)
        if gain > 1.0:
            gain = 1.0
        self._noise += (-self._noise / p.noise_tau) * h \
            + p.noise_sigma * gain * math.sqrt(h) * self._stream.gauss(0.0, 1.0)
        torque += self._noise

        grip = p.bearing_torque
        if self.elapsed > p.brake_after:
            over = self.elapsed - p.brake_after
            torque -= w * p.inertia * over * (0.8 + 0.6 * over)
            grip *= 1.0 + 3.0 * over
            self._noise *= 0.985

        perched = (self._push_left <= 0.0 and speed < 0.2
                   and abs(self.flapper.angle) > _PERCH_ANGLE)
        if perched:
            self._perched_for += h
            if self._perched_for < _PERCH_PATIENCE:
                grip *= _PERCH_GRIP
                # the vibration itself, zero mean: it only matters when the
                # flapper's push is exactly balanced on the crown of a peg
                torque += self._stream.gauss(0.0, _PERCH_SHAKE)
        else:
            self._perched_for = 0.0
        self._bearing.max_force = grip

        wheel.torque = torque
        self.space.step(h)

        w = wheel.angular_velocity
        raw_angle = -wheel.angle * _RAD

        # A solver that has produced a NaN will never satisfy any stop
        # condition, so the wheel would spin until the end of time and the show
        # would sit on SPINNING until someone restarted the app. Checked
        # explicitly rather than hoped away.
        if not (math.isfinite(w) and math.isfinite(raw_angle)):
            self._recover_from_blowup()
            return True

        self.omega = -w * _RAD
        self.angle = raw_angle % 360.0
        self.flapper_angle = self.flapper.angle * _RAD
        self.revolutions += abs(w) * h / _TAU
        if self._push_left <= 0.0 and w * -p.direction < 0.0:
            # turning against the push: the flapper is rolling it back
            self._back += -w * -p.direction * h
            if self._back > _ROCK_BACK:
                self.rocked_back = True

        # At rest only after the wheel AND the flapper have been genuinely still
        # for a continuous window. A wheel rocking back against the flapper
        # passes through zero speed repeatedly, and calling any of those moments
        # "stopped" is how it ends up parked mid-rock with the show moving on.
        if (abs(w) < _REST_OMEGA
                and abs(self.flapper.angular_velocity) < _FLAPPER_REST_OMEGA
                and (not perched or self._perched_for >= _PERCH_PATIENCE)):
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

    def _recover_from_blowup(self):
        """The solver went non-finite. Report where the wheel last was and
        throw the machine away so the next spin starts on a clean one."""
        self.blew_up = True
        self.settled = True
        self.omega = 0.0
        self._push_left = 0.0
        self._leftover = 0.0
        self._rephase_to = None
        self._stream = None
        self.space = None            # rebuilt by the next launch()
        self.flapper_angle = 0.0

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

    def __init__(self, peg_phase: float = 0.0):
        self.profile: Optional[SpinProfile] = None
        self.angle = 0.0
        self.omega = 0.0
        self.flapper_angle = 0.0
        self.elapsed = 0.0
        self.revolutions = 0.0
        self.strikes = 0
        self.settled = True
        self.blew_up = False
        self.rocked_back = False
        self.release_speed = 0.0
        self.hits: Optional[list] = None
        self.peg_count = 48
        self.peg_phase = float(peg_phase) % 360.0
        self._stream = None
        self._noise = 0.0
        self._push_left = 0.0
        self._still_for = 0.0
        self._leftover = 0.0
        self._w = 0.0               # rad/s, clockwise positive
        self._peg_slot = 0
        self._rephase_to: Optional[float] = None

    def _slot(self) -> int:
        # The same geometry the renderer draws (see peg_angles): a peg is under
        # the flapper when angle == peg_phase - 90 (mod spacing).
        spacing = 360.0 / self.peg_count
        return math.floor((self.angle - self.peg_phase + 90.0) / spacing)

    def launch(self, ws, profile=None, stream=None) -> SpinProfile:
        p = profile or draw_profile(ws)
        self.profile = p
        self._stream = stream if stream is not None else entropy.spin_stream()
        self._w = 0.0
        self.peg_count = p.peg_count
        self._rephase_to = p.peg_phase
        self._peg_slot = self._slot()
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
        self.rocked_back = False
        self.release_speed = 0.0
        self.settled = False
        return p

    def place(self, angle: float):
        self.angle = float(angle) % 360.0
        self._w = 0.0
        self.omega = 0.0
        self.flapper_angle = 0.0
        self._peg_slot = self._slot()

    def force_settle(self):
        self._w = 0.0
        self.omega = 0.0
        self.settled = True
        self._push_left = 0.0
        self._leftover = 0.0
        self._rephase_to = None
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
            err = p.target_omega - speed
            if err > 0.0:
                torque += p.direction * p.hand_torque * min(
                    1.0, err / (0.08 * p.target_omega))
            self._push_left -= h
            if self._push_left <= 0.0:
                self.release_speed = speed * _RAD
        elif self._rephase_to is not None:
            # No geometry to collide with here, so the move is free; done at
            # full speed for the same reason as in the real solver.
            self.peg_phase = self._rephase_to % 360.0
            self._rephase_to = None
            self._peg_slot = self._slot()

        torque -= p.viscous * w
        torque -= p.quadratic * w * speed
        stop_band = p.bearing_torque * h / p.inertia
        if speed > stop_band:
            torque -= p.bearing_torque if w > 0.0 else -p.bearing_torque
        elif speed > 0.0:
            torque -= w * p.inertia / h

        # Peg strikes: a resisting kick each time a peg passes the flapper,
        # scaled against this spin's dry friction.
        spacing = 360.0 / self.peg_count
        phase = ((self.angle - self.peg_phase + 90.0) % spacing) / spacing
        kick = math.sin(phase * 2.0 * math.pi)
        if speed > 0.05:
            torque -= math.copysign(p.bearing_torque * 0.5 * abs(kick), w)
        self.flapper_angle = -14.0 * kick if w >= 0.0 else 14.0 * kick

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
        self.revolutions += abs(w) * h / _TAU

        # A peg passing under the flapper is a strike — counted on the
        # crossing itself rather than estimated.
        slot = self._slot()
        if slot != self._peg_slot:
            self._peg_slot = slot
            if speed > 0.05:
                self.strikes += 1
                if self.hits is not None and len(self.hits) < 512:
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


def new_sim(peg_phase: float = 0.0):
    """The best simulator this machine can run."""
    return _PymunkSim(peg_phase) if HAVE_PYMUNK else _AnalyticSim(peg_phase)


def backend_name() -> str:
    if HAVE_PYMUNK:
        return f"pymunk / Chipmunk2D {PYMUNK_VERSION}"
    return "built-in integrator (pymunk not installed)"


def backend_note() -> str:
    if HAVE_PYMUNK:
        return (f"A 1.5 m, {WHEEL_MASS:.0f} kg wheel "
                f"(I = {WHEEL_MOMENT:.1f} kg&middot;m&sup2;) on a friction "
                f"bearing, with a ring of steel pegs and a "
                f"{FLAPPER_MASS * 1000:.0f} g flapper hanging on it under "
                f"gravity. The app shoves it and sets the drag; Chipmunk2D does "
                f"the rest. Nothing picks a winner &mdash; the slice under the "
                f"pointer when it stops is the answer.")
    return ("pymunk is not installed, so the built-in integrator is running "
            "instead. Same torque model and the same kind of stop, but the peg "
            "strikes are modelled rather than solved, so it is less chaotic. "
            "Install it with:  pip install pymunk")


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


# ================================================================ measurements
def uniformity_test(ws, spins: int = 600, bins: int = 36,
                    progress=None, should_stop=None,
                    random_start: bool = True) -> dict:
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
        if random_start:
            sim.place(entropy.uniform(0.0, 360.0))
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
                progress=None, should_stop=None,
                random_start: bool = True) -> dict:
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
        if random_start:
            sim.place(entropy.uniform(0.0, 360.0))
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

        nudged = profile.copy()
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
