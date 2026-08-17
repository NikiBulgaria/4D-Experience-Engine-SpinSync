"""
rng.py — where the unpredictability comes from.

TWO KINDS OF RANDOM, AND WHY BOTH ARE HERE
==========================================

  random.Random        Mersenne Twister. About 40 ns a draw, statistically
                       excellent, but fully deterministic: recover the internal
                       state and every future value is known.

  random.SystemRandom  Reads os.urandom() — the OS cryptographic pool
                       (BCryptGenRandom on Windows, getrandom() on Linux),
                       continuously re-seeded from hardware entropy: interrupt
                       timings, ring-oscillator jitter, RDSEED. There is no
                       seed to recover and no sequence to extrapolate. Costs
                       roughly 1-2 us a draw, which is 30x slower.

Everything that decides an *outcome* comes from SystemRandom: the winner in
draw mode, and every physical constant of a spin — direction, inertia, push
torque and duration, bearing drag, air drag, dry friction, flapper stiffness,
peg phase. That is a few dozen draws per spin, so the cost is invisible and the
unpredictability is absolute.

The wheel's bearing-noise process is different. It needs a fresh number every
substep — thousands per spin — and paying 1-2 us for each of them would make
the fairness self-test take hours.

`spin_stream()` is the answer, and it is the same construction a stream cipher
uses: take 32 bytes (256 bits) of real entropy from the OS pool, use them to
seed a fast generator, then throw that generator away when the spin ends.
Predicting the noise would mean guessing a 256-bit seed, which is not a thing
anyone can do; meanwhile the draws themselves cost 40 ns. Seed from a
cryptographic pool, expand quickly, never reuse.

MODES
=====
  "system"  (default)  as described above — unpredictable.
  "fast"               Mersenne Twister everywhere, and `spin_stream()` becomes
                       reproducible. Only for making a test rig repeatable on
                       purpose; it is NOT unpredictable, and the Wheel page
                       says so out loud.
"""

from __future__ import annotations

import os
import random
from typing import List, Optional, Sequence


class Entropy:
    """Thin facade so the whole app pulls randomness from one place."""

    def __init__(self, mode: str = "system"):
        self._mode = ""
        self._rng: random.Random = random.SystemRandom()
        self._test_seed = 0
        self.set_mode(mode)

    # ---------------------------------------------------------------- mode
    def set_mode(self, mode: str):
        mode = (mode or "system").lower()
        if mode not in ("system", "fast"):
            mode = "system"
        if mode == self._mode:
            return
        self._mode = mode
        self._rng = random.Random() if mode == "fast" else random.SystemRandom()
        self._test_seed = 0

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def is_cryptographic(self) -> bool:
        return isinstance(self._rng, random.SystemRandom)

    def describe(self) -> str:
        if self.is_cryptographic:
            return ("OS cryptographic pool (os.urandom) — unpredictable, "
                    "re-seeded from hardware entropy")
        return "Mersenne Twister — fast and repeatable, NOT unpredictable"

    # ---------------------------------------------------------------- draws
    def uniform(self, a: float, b: float) -> float:
        if b < a:
            a, b = b, a
        return self._rng.uniform(a, b)

    def randint(self, a: int, b: int) -> int:
        if b < a:
            a, b = b, a
        return self._rng.randint(a, b)

    def random(self) -> float:
        return self._rng.random()

    def gauss(self, mu: float = 0.0, sigma: float = 1.0) -> float:
        return self._rng.gauss(mu, sigma)

    def choice(self, seq: Sequence):
        return self._rng.choice(seq)

    def chance(self, percent: float) -> bool:
        return self._rng.random() * 100.0 < percent

    def weighted_index(self, weights: List[float]) -> int:
        """Pick an index with probability proportional to its weight.

        Used by the wheel's "draw" outcome mode, where the odds must be exactly
        the configured percentages rather than whatever the geometry produces.
        """
        clean = [max(0.0, float(w)) for w in weights]
        if not clean:
            return 0
        total = sum(clean)
        if total <= 0:
            return self._rng.randrange(len(clean))
        # random() * total is drawn from the CSPRNG when mode == "system"
        target = self._rng.random() * total
        cumulative = 0.0
        for i, w in enumerate(clean):
            cumulative += w
            if target < cumulative:
                return i
        return len(clean) - 1

    # ------------------------------------------------------- fast sub-stream
    def spin_stream(self, seed: Optional[int] = None) -> random.Random:
        """A throwaway fast generator, seeded from real entropy.

        Returns a plain random.Random seeded with 256 bits of os.urandom, so
        its output is unpredictable but costs 40 ns a draw instead of 1-2 us.
        One is made per spin and discarded when the wheel stops, so no sequence
        is ever reused.

        Pass `seed` to reproduce a stream exactly — the chaos measurement needs
        to run the identical spin twice and change exactly one thing. In "fast"
        mode the seed is a counter, which makes a whole run reproducible.
        """
        if seed is not None:
            return random.Random(seed)
        if self._mode == "fast":
            self._test_seed += 1
            return random.Random(self._test_seed)
        return random.Random(int.from_bytes(os.urandom(32), "big"))


# One shared instance; the Wheel tab re-points it when the mode changes.
entropy = Entropy("system")
