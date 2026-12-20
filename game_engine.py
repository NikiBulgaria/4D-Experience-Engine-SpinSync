"""
game_engine.py — the show's brain.

Direct port of VideoHardwareController.cs:

  Idle -> (START) -> question wheel spins -> answer effects
       (SetBreakTime / SetLoopCount / PlayVideoFromPlaylist / sub-questions)
  -> GET READY countdown -> wheel fades out -> video plays, firing
     HardwareTriggers at their timestamps -> trim OUT (or clip end)
  -> relays forced OFF -> loops / break cooldown -> Idle.

Unity's coroutines become epoch-guarded QTimer.singleShot chains: StopAll()
bumps the epoch, which silently cancels every pending step — the same effect
as StopAllCoroutines().

The engine owns its QMediaPlayer; the show window only supplies the video
output item (QGraphicsVideoItem).
"""

from __future__ import annotations

import math
import os
import time
from typing import List, Optional, Tuple

from PyQt6.QtCore import QObject, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtMultimedia import QAudioOutput, QMediaPlayer

from rng import entropy
from config import AppConfig, GameAnswer, GameQuestion, VideoScenario
from wheel_physics import angle_to_index

# PlayerState port
S_IDLE = "Idle"
S_QUESTION_WAIT = "Game_QuestionWait"
S_SPINNING = "Game_Spinning"
S_PROCESSING = "Game_Processing"
S_COUNTDOWN = "Countdown"
S_TRANSITION = "Transitioning"
S_PLAYING = "Playing"
S_BREAK = "BreakCooldown"

_LOADED = (QMediaPlayer.MediaStatus.LoadedMedia,
           QMediaPlayer.MediaStatus.BufferedMedia)
# Ready to play again without a reload: Qt keeps the media open after stop().
_REUSABLE = _LOADED + (QMediaPlayer.MediaStatus.EndOfMedia,)

PLAY_TICK_MS = 10          # trigger resolution; see _playing_tick
# "One More Spin" can land several times in a row; after this many in a row the
# question is spun without that slice so the show always moves on.
SPIN_AGAIN_CAP = 8
TIMECODE_EVERY = 0.066     # s; the on-screen clock does not need 100 Hz
INTERP_CAP = 0.12          # s; never extrapolate the decoder clock further


class GameEngine(QObject):
    state_changed = pyqtSignal(str)
    question_text = pyqtSignal(str)
    countdown_text = pyqtSignal(str)
    status_updated = pyqtSignal(dict)
    timecode_updated = pyqtSignal(float, float)   # elapsed, total (trim-relative)
    volume_changed = pyqtSignal(float, bool)      # volume 0-1, muted
    speed_changed = pyqtSignal(float)             # playback rate
    playing_changed = pyqtSignal(bool)            # True while actually playing
    wheel_rebuild = pyqtSignal(list)          # [(label, weight), ...]
    spin_requested = pyqtSignal()
    wheel_reset = pyqtSignal()
    fade_wheel = pyqtSignal(bool)             # FadeCanvas(show)
    start_button_text = pyqtSignal(str)
    relays_changed = pyqtSignal(dict)
    restarts_changed = pyqtSignal(int, int)   # restarts left, batch total
    log = pyqtSignal(str)

    def __init__(self, cfg: AppConfig, parent=None):
        super().__init__(parent)
        self.cfg = cfg

        # --- media -----------------------------------------------------------
        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.audio.setVolume(max(0.0, min(1.0, cfg.ui.volume)))
        self.audio.setMuted(bool(cfg.ui.muted))
        self.player.setAudioOutput(self.audio)
        self.player.mediaStatusChanged.connect(self._on_media_status)
        self.player.errorOccurred.connect(self._on_media_error)

        # --- state (VideoHardwareController private fields) -------------------
        self.state = S_IDLE
        self.current_video: Optional[VideoScenario] = None
        self.session_break_time = 0.0
        self.loops_remaining = 1
        self.total_loops = 1
        self.saved_loop_question: Optional[GameQuestion] = None
        self.current_question: Optional[GameQuestion] = None
        self.active_root_index = 0
        self.break_label = "..."
        self.relays: dict = {r.id: False for r in cfg.esp.relays}

        self._epoch = 0                       # bump == StopAllCoroutines()
        self._current_pieces: List[Tuple[str, float]] = []
        self._current_answers: List[GameAnswer] = []
        # A root question is "pending" from the moment it is asked until the
        # chain that started at it finishes -- which may be several
        # sub-questions later. active_root_index advances exactly once, when
        # that chain completes.
        #
        # Getting this wrong is easy in both directions. Advancing on every
        # answer meant a sub-question swallowed the root question after it;
        # never advancing for sub-answers meant the flow re-asked the SAME root
        # question forever, because the index was still pointing at it.
        self._root_pending = False
        # Bumped for every question. A spin that was already in flight when the
        # flow moved on can no longer deliver its result to the wrong question.
        self._spin_serial = 0
        self._skips = 0
        self._playback_rate = 1.0
        self._seek_guard = 0.0
        self._preparing = False
        self._spin_rescued = False
        self._respins = 0
        self._current_is_root = True
        self._spin_again_streak = 0
        # automatic restarts (UiSettings.auto_restarts)
        self._restarts_left = 0
        self._restarts_total = 0
        self._restart_pending = False
        self._prepare_attempt = 0
        self._tried_paths: set = set()
        # The picture-less cue runs on a wall clock kept as an anchor: "at
        # monotonic time T the cue was at clip second P". Position is
        # P + (now - T) * rate, or just P while paused. Every change of rate,
        # seek, pause or resume re-anchors, so the clock can never jump.
        self._virtual = False            # running the cue without a decoder
        self._v_pos = 0.0                # clip seconds at the anchor
        self._v_t = 0.0                  # monotonic seconds at the anchor
        self._v_paused = False
        self._virtual_length = 0.0
        # Decoder position interpolation (see _decoder_position).
        self._raw_pos = -1.0
        self._raw_t = 0.0
        self._last_timecode = 0.0
        # Paused with the relays released; relay_states() reports all OFF.
        self._suspended = False
        self._break_deadline = 0.0
        self._last_pos = -1.0
        self._stall_since = 0.0
        self._stall_fixes = 0
        self._break_left = 0.0

        # Update() while Playing. A coarse 33 ms timer on Windows is really
        # 31-47 ms, so a trigger could go out most of a video frame late, and
        # the error changed from run to run. 10 ms on a precise timer, plus
        # position interpolation, keeps every cue within a few milliseconds.
        self._play_timer = QTimer(self)
        self._play_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._play_timer.setInterval(PLAY_TICK_MS)
        self._play_timer.timeout.connect(self._playing_tick)

        self._break_timer = QTimer(self)
        self._break_timer.setInterval(100)
        self._break_timer.timeout.connect(self._break_tick)

    # ---------------------------------------------------------------- helpers
    def attach_video_output(self, video_item):
        self.player.setVideoOutput(video_item)

    def sync_relay_list(self):
        """Keep the state map in step when relays are added or removed."""
        ids = [r.id for r in self.cfg.esp.relays]
        for rid in ids:
            self.relays.setdefault(rid, False)
        for stale in [k for k in self.relays if k not in ids]:
            self.relays.pop(stale, None)

    def relay_states(self) -> dict:
        """RelayBank.game_source — the 'True State' the hardware must match.

        While the clip is paused with "pause releases relays" on, everything
        reads OFF: a fan or a motor should not keep running on a frozen frame.
        The cue's own state is kept, and comes back the moment play resumes.
        """
        if self._suspended:
            return {rid: False for rid in self.relays}
        return dict(self.relays)

    def _emit_relays(self):
        self.relays_changed.emit(self.relay_states())
        self._update_status()

    # ------------------------------------------------------------ clocks
    def _vclock(self) -> float:
        if self._v_paused:
            return self._v_pos
        return self._v_pos + (time.monotonic() - self._v_t) * self._playback_rate

    def _vclock_set(self, pos: float, paused: Optional[bool] = None):
        self._v_pos = float(pos)
        self._v_t = time.monotonic()
        if paused is not None:
            self._v_paused = bool(paused)

    def _decoder_position(self) -> Tuple[float, float]:
        """(raw, interpolated) decoder position in seconds.

        QMediaPlayer.position() advances in steps — roughly once per decoded
        frame or audio buffer — so sampling it every 10 ms sees the same value
        several times and then a jump. Between steps the true position keeps
        moving at the playback rate, so it is extrapolated from the moment the
        raw value last changed, never by more than INTERP_CAP (a frozen decoder
        must still look frozen to the stall detector, which uses the raw value).
        """
        raw = self.player.position() / 1000.0
        now = time.monotonic()
        if raw != self._raw_pos:
            self._raw_pos = raw
            self._raw_t = now
            return raw, raw
        ahead = min(INTERP_CAP, (now - self._raw_t)) * self._playback_rate
        return raw, raw + ahead

    def _reset_interp(self):
        self._raw_pos = -1.0
        self._raw_t = time.monotonic()

    def _later(self, delay_s: float, fn):
        ep = self._epoch
        QTimer.singleShot(max(0, int(delay_s * 1000)),
                          lambda: fn() if ep == self._epoch else None)

    def _set_state(self, new_state: str):
        self.state = new_state
        self.state_changed.emit(new_state)
        self._update_status()
        # UpdateCenterText port
        if new_state == S_IDLE:
            self.countdown_text.emit("READY")
            self.question_text.emit("PRESS START")
        elif new_state in (S_SPINNING, S_PROCESSING):
            self.countdown_text.emit("SPINNING...")

    # ---------------------------------------------------------------- status bar
    def _update_status(self):
        self.status_updated.emit({
            "video": self.current_video.wheel_label if self.current_video else "...",
            "relays": self.relay_states(),
            "break_label": self.break_label,
            "loops_done": self.total_loops - self.loops_remaining,
            "loops_total": self.total_loops,
            "state": self.state,
        })

    # ================================================================= START / STOP
    def handle_button_press(self):
        if self._restart_pending:
            # pressed during the pause before an automatic restart: cancel it
            self._cancel_restarts()
            self.log.emit("Automatic restarts cancelled.")
            self._set_state(S_IDLE)
            self.start_button_text.emit(self.cfg.ui.start_button_text)
            return
        if self.state == S_IDLE:
            # START arms a fresh batch of automatic restarts
            self._restarts_total = max(0, int(getattr(self.cfg.ui,
                                                      "auto_restarts", 0)))
            self._restarts_left = self._restarts_total
            self.restarts_changed.emit(self._restarts_left,
                                       self._restarts_total)
            self.start_sequence()
        else:
            self.stop_all()

    # ------------------------------------------------------ automatic restarts
    def _cancel_restarts(self):
        self._restart_pending = False
        if self._restarts_left or self._restarts_total:
            self._restarts_left = 0
            self._restarts_total = 0
            self.restarts_changed.emit(0, 0)

    def _finish_run(self):
        """The show reached its natural end. Restart it if a batch of
        automatic restarts is still running; a RESET never comes here."""
        self.stop_all(keep_restarts=True)
        if self._restarts_left <= 0:
            self._cancel_restarts()
            return
        self._restarts_left -= 1
        done = self._restarts_total - self._restarts_left
        self.restarts_changed.emit(self._restarts_left, self._restarts_total)
        self.log.emit(f"Automatic restart {done} of {self._restarts_total}.")
        self.question_text.emit(f"RESTART {done} / {self._restarts_total}")
        self.start_button_text.emit(self.cfg.ui.stop_button_text)
        self._restart_pending = True
        ep = self._epoch

        def _go():
            if (ep != self._epoch or not self._restart_pending
                    or self.state != S_IDLE):
                return
            self._restart_pending = False
            self.start_sequence()
        QTimer.singleShot(3000, _go)

    def start_sequence(self):
        if self.state != S_IDLE:
            return
        if not self.cfg.root_questions:
            self.log.emit("No Root Questions defined!")
            self.question_text.emit("CONFIG ERROR")
            return

        self.start_button_text.emit(self.cfg.ui.stop_button_text)

        self.session_break_time = 0.0
        self.loops_remaining = 1
        self.total_loops = 1
        self.saved_loop_question = None
        self.break_label = "..."
        self.current_video = None

        self._reset_answer_counts(self.cfg.root_questions)
        self.active_root_index = 0
        self.load_question(self.cfg.root_questions[0])

    def _reset_answer_counts(self, questions: List[GameQuestion]):
        for q in questions:
            if q is None:
                continue
            for a in q.answers:
                a.times_picked = 0
                if a.sub_question is not None:
                    self._reset_answer_counts([a.sub_question])

    def stop_all(self, keep_restarts: bool = False):
        """StopAll port — cancels every pending sequence step.

        Any stop other than the show's natural end (RESET, S, an error that
        recovers here) also cancels the remaining automatic restarts, so a
        broken flow can never restart itself in a loop.

        This is also the recovery path for anything unexpected, so it has to
        clear EVERY piece of per-run state. Anything left behind here shows up
        later as a show that behaves strangely until the app is restarted.
        """
        self._epoch += 1
        self._spin_serial += 1                 # invalidate any pending spin
        if not keep_restarts:
            self._cancel_restarts()
        self._preparing = False
        self._virtual = False
        self._v_paused = False
        self._suspended = False
        self._reset_interp()
        self._prepare_attempt = 0
        self._tried_paths = set()
        self._last_pos = -1.0
        self._stall_since = 0.0
        self._stall_fixes = 0
        self._seek_guard = 0.0
        self._root_pending = False
        self._skips = 0
        self.current_question = None
        self._current_answers = []
        self._current_pieces = []
        self._play_timer.stop()
        self._break_timer.stop()
        self.player.stop()
        self.timecode_updated.emit(0.0, 0.0)
        self.playing_changed.emit(False)
        self.set_speed(1.0)                       # StopSystem also reset speed
        self.wheel_reset.emit()                   # WheelController.ResetSpinState
        self.current_video = None
        self._force_relays_off()
        self.fade_wheel.emit(True)
        self.start_button_text.emit(self.cfg.ui.start_button_text)
        self._set_state(S_IDLE)

    # ================================================================= QUESTIONS
    def load_question(self, q: Optional[GameQuestion], is_root: bool = True,
                      respin: bool = False):
        """Put a question on the wheel and spin it.

        `is_root` is what keeps the skip mechanics honest: only answering a
        ROOT question may advance `active_root_index`. Sub-question answers
        used to advance it too, so a flow with sub-questions quietly skipped
        root questions that should have been asked.
        """
        if q is None:
            self.stop_all()
            return
        if not respin:
            self._spin_again_streak = 0
        self._current_is_root = is_root

        # Claim the root BEFORE deciding whether the question is usable. If an
        # empty root question is skipped while the index still points at it, the
        # skip loads the same empty question again, forever.
        if is_root:
            self._root_pending = True

        answers = self._usable_answers(q)
        if not answers:
            # A wheel with no slices can never report a winner. The old build
            # spun it anyway and sat on SPINNING until the watchdog gave up:
            # twenty seconds of dead air in front of an audience because a
            # question had been left empty.
            self.log.emit(f"'{q.text}' has no usable answers — skipping it. "
                          f"Give it at least one answer with a chance above "
                          f"zero on the Game Flow page.")
            self._skip_to_next_root()
            return

        self.current_question = q
        if is_root:
            self._root_pending = True
        self._set_state(S_QUESTION_WAIT)
        self.question_text.emit(q.text)

        # Slice text follows the playlist entry's CURRENT name, so renaming a
        # video updates the wheel instead of leaving a stale "Demo Video A".
        self._skips = 0                  # a question was asked: reset the guard
        self._current_answers = answers
        weights = [max(0.0, a.chance_weight) for a in answers]
        if sum(weights) <= 0.0:
            # Every answer is zeroed. Rather than refuse, treat them as equal --
            # without writing that back into the question, which used to turn
            # a deliberate 0 into a saved 100 the next time settings were saved.
            weights = [1.0] * len(answers)
            self.log.emit(f"Every answer on '{q.text}' has a zero chance — "
                          f"treating them as equal for this spin.")
        self._current_pieces = [(a.resolve_label(self.cfg.playlist), w)
                                for a, w in zip(answers, weights)]
        self.wheel_reset.emit()          # never spin a wheel that is still going
        self.wheel_rebuild.emit(list(self._current_pieces))

        self._spin_serial += 1
        serial = self._spin_serial

        def _spin():
            if serial != self._spin_serial:
                return                   # a newer question got there first
            self._set_state(S_SPINNING)
            self._spin_rescued = False
            self._respins = 0
            self.spin_requested.emit()
            self._arm_spin_watchdog()
        self._later(1.0, _spin)

    def _usable_answers(self, q: GameQuestion) -> List[GameAnswer]:
        """The answers this question can actually offer right now.

        Zero-weight answers are dropped: they draw a zero-width slice that the
        pointer can never land on, so leaving them in produced a wheel whose
        visible options did not match the ones that could win.
        """
        if q is None or not q.answers:
            return []
        pool = [a for a in q.answers if a.chance_weight > 0.0]
        if not pool:
            # Everything is zeroed: offer them all, equally (see load_question).
            pool = list(q.answers)
        if q.mode == "RemoveOptionAfterUse" and q.max_picks > 0:
            fresh = [a for a in pool if a.times_picked < q.max_picks]
            if fresh:
                pool = fresh
            else:
                for a in pool:                    # all used up -> start again
                    a.times_picked = 0
        real = [a for a in pool if a.effect != "SpinAgain"]
        if not real:
            # Nothing but "One More Spin": it would spin forever.
            return []
        if self._spin_again_streak >= SPIN_AGAIN_CAP:
            return real
        return pool

    def on_wheel_result(self, winner_index: int):
        if self.state != S_SPINNING:
            return
        if not (0 <= winner_index < len(self._current_answers)):
            # The wheel could not say where it stopped. Never choose for it:
            # spin it again, which is what anyone would do with a real wheel.
            if self._respins < 2 and self._current_answers:
                self._respins += 1
                self.log.emit(f"The wheel gave no result \u2014 spinning it "
                              f"again ({self._respins} of 2).")
                self._spin_serial += 1
                self.spin_requested.emit()
                self._arm_spin_watchdog()
                return
        self._process_game_answer(winner_index)

    def note_spin(self, report: dict):
        """One log line per spin, so every answer can be traced back to the
        physical spin that produced it."""
        try:
            how = ("stopped by its time limit" if report.get("forced")
                   else ("rocked back and settled" if report.get("rocked_back")
                         else "settled"))
            self.log.emit(
                f"[Wheel] from {report.get('start_angle', 0.0):.0f}\u00b0, "
                f"{'clockwise' if report.get('clockwise') else 'anticlockwise'}"
                f" at {report.get('release', 0.0) / 360.0:.1f} turns/s, "
                f"{report.get('turns', 0.0):.1f} turns in "
                f"{report.get('seconds', 0.0):.1f} s, "
                f"{report.get('strikes', 0)} peg strikes, {how} at "
                f"{report.get('angle', 0.0):.1f}\u00b0 \u2192 "
                f"'{report.get('label', '?')}'")
        except Exception:                                 # noqa: BLE001
            pass

    def _process_game_answer(self, index: int):
        self._set_state(S_PROCESSING)
        q = self.current_question
        if q is None or not self._current_answers:
            self.log.emit("A result arrived with no question loaded — resetting.")
            self.stop_all()
            return

        if index < 0 or index >= len(self._current_answers):
            # Three spins in a row produced nothing — the wheel itself is
            # broken. Last resort, so the show does not hang: a virtual wheel
            # with the same slices stops at a random angle and the slice under
            # the pointer wins, exactly as the real one would have.
            weights = [max(0.0, w) for _lbl, w in self._current_pieces]
            index = (angle_to_index(entropy.uniform(0.0, 360.0), weights)
                     if any(weights) else 0)
            label = (self._current_pieces[index][0]
                     if 0 <= index < len(self._current_pieces) else "?")
            self.log.emit(f"The wheel failed three times \u2014 a virtual "
                          f"spin landed on '{label}'.")

        # index straight into the answers this wheel was built from — labels
        # may repeat or be playlist-derived, so never match on text
        if 0 <= index < len(self._current_answers):
            choice = self._current_answers[index]
        else:
            choice = q.answers[0]
        choice.times_picked += 1
        self.log.emit(f"[{q.log_name}] -> {choice.label}")

        if choice.effect == "SpinAgain":
            # Same question, same slices, a fresh random start and push.
            self._spin_again_streak += 1
            self.question_text.emit("ONE MORE SPIN!")
            self._update_status()
            is_root = self._current_is_root
            self._later(1.8, lambda: self.load_question(q, is_root=is_root,
                                                        respin=True))
            return

        if choice.effect == "SetBreakTime":
            self.session_break_time = max(0.0, float(choice.float_value))
            self.break_label = choice.label
        elif choice.effect == "SetLoopCount":
            # At least one play. A 0 here used to drive the counter negative and
            # the status bar read "1 of 0".
            self.loops_remaining = max(1, int(round(choice.float_value)))
            self.total_loops = self.loops_remaining
        elif choice.effect == "PlayVideoFromPlaylist":
            self.saved_loop_question = q
            if 0 <= choice.playlist_index < len(self.cfg.playlist):
                self.current_video = self.cfg.playlist[choice.playlist_index]
        else:
            # quirk preserved: a literal "no" on root question #2 labels the break
            if (choice.label.strip().lower() == "no"
                    and self.active_root_index == 1):
                self.break_label = "No"

        self._update_status()
        self._later(1.5, lambda: self._after_answer(choice))

    def _after_answer(self, choice: GameAnswer):
        if choice.sub_question is not None:
            # A sub-question is asked *inside* the current root question, so the
            # root index must not move. It used to, which meant every
            # sub-question silently swallowed the root question after it.
            self.load_question(choice.sub_question, is_root=False)
            return

        if self._root_pending:
            # The chain that began at the current root question is over.
            self._root_pending = False
            self.active_root_index += 1
            if choice.skip_next_root:
                nxt = self.active_root_index
                if nxt < len(self.cfg.root_questions):
                    self.log.emit(
                        f"[GameFlow] '{choice.label}' skips the next root "
                        f"question ('{self.cfg.root_questions[nxt].text}').")
                    self.active_root_index += 1
                else:
                    # Nothing left to skip. Saying so beats silently stepping
                    # the index past the end of the list, which is how a skip on
                    # the last question ended the show early with no reason
                    # given.
                    self.log.emit(f"[GameFlow] '{choice.label}' asks to skip "
                                  f"the next root question, but this was the "
                                  f"last one \u2014 nothing to skip.")

        self._advance_flow()

    def _advance_flow(self):
        """Whatever comes next: the video, the next question, or a clean stop."""
        if self.current_video is not None:
            # Straight into the countdown whatever the state of the file. The
            # recovery ladder lives in _countdown_sequence / _prepare_failed and
            # already knows how to fall back to another clip and, failing that,
            # to run the cue on a wall clock so the relays still fire on
            # schedule. Short-circuiting to "NO FILE ON THIS VIDEO" here meant a
            # playlist with no files at all just stopped the show, which for a
            # hardware rig is the worst possible answer.
            self._countdown_sequence()
            return
        if self.active_root_index < len(self.cfg.root_questions):
            self.load_question(self.cfg.root_questions[self.active_root_index],
                               is_root=True)
            return
        # Dead end: never leave the machine parked in Processing, or the START
        # button needs two presses and the screen keeps stale text.
        self.question_text.emit("END OF FLOW \u2014 NO VIDEO CHOSEN")
        self.log.emit(
            "The flow ended without picking a video. Give one question an "
            "answer whose effect is 'Play Video From Playlist'.")
        self._later(2.5, self.stop_all)

    def _skip_to_next_root(self):
        """Step past a question that cannot be asked, without stalling.

        The consecutive-skip counter is a deliberate backstop. Every individual
        path here is meant to advance the index, but a flow where nothing can be
        asked must end in a message rather than in a loop that pins a CPU core
        and needs the app killed.
        """
        self._set_state(S_PROCESSING)
        if self._root_pending:
            self._root_pending = False
            self.active_root_index += 1
        self._skips += 1
        if self._skips > len(self.cfg.root_questions) + 2:
            self.log.emit("Every question was skipped — nothing in this flow "
                          "can be asked. Check the Game Flow page.")
            self.question_text.emit("NO USABLE QUESTIONS")
            self._later(2.5, self.stop_all)
            return
        if self.active_root_index < len(self.cfg.root_questions):
            self._later(0.15, lambda: self.load_question(
                self.cfg.root_questions[self.active_root_index], is_root=True))
        else:
            self.question_text.emit("NOTHING LEFT TO ASK")
            self._later(2.0, self.stop_all)

    # ================================================================= COUNTDOWN + PLAYBACK
    def _countdown_sequence(self):
        """Begin the clip. Nothing in here is allowed to end the show: every
        failure escalates through the recovery ladder in `_prepare_failed`."""
        self._set_state(S_COUNTDOWN)
        self._prepare_attempt = 0
        self._tried_paths = set()
        v = self.current_video

        if v is None or not v.path or not os.path.isfile(v.path):
            missing = (v.path if v is not None else "")
            self.log.emit(f"'{v.wheel_label if v else '?'}' has no playable file"
                          + (f" ({missing})" if missing else "")
                          + " — looking for another clip.")
            replacement = self._fallback_video()
            if replacement is not None:
                self.current_video = replacement
                self.log.emit(f"Falling back to '{replacement.wheel_label}'.")
                v = replacement
            else:
                self.log.emit("No playable file anywhere in the playlist — "
                              "running the cue without picture so the hardware "
                              "still fires.")
                self._begin_virtual_playback()
                return

        self._begin_prepare(v)

    # ------------------------------------------------------------ preparation
    def _begin_prepare(self, v):
        self.question_text.emit("GET READY")
        self._preparing = True
        self._tried_paths.add(os.path.abspath(v.path))
        url = QUrl.fromLocalFile(os.path.abspath(v.path))
        reuse = (self._prepare_attempt == 0 and self.player.source() == url
                 and self.player.mediaStatus() in _REUSABLE)
        self.player.stop()
        self._reset_interp()
        if reuse:
            # The same clip again -- a repeat, or the wheel picking it twice.
            # Qt ignores setSource() with the URL it already has, so no status
            # change ever arrives and the old build sat on GET READY for its
            # full eight-second timeout before retrying. It is already open:
            # carry straight on.
            ep = self._epoch

            def _ready():
                if ep == self._epoch and self._preparing:
                    self._preparing = False
                    self._on_prepared()
            QTimer.singleShot(0, _ready)
            return
        if self._prepare_attempt > 0:
            # a re-set of the source shakes loose a backend that stalled
            self.player.setSource(QUrl())
        self.player.setSource(url)
        if self._prepare_attempt >= 2:
            # some backends only decode headers once playback is requested
            self.player.play()
            self.player.pause()

        ep = self._epoch
        patience = 8.0 + 4.0 * self._prepare_attempt

        def _timeout():
            if ep == self._epoch and self._preparing:
                self._prepare_failed(f"no response after {patience:.0f}s")
        self._later(patience, _timeout)

    def _prepare_failed(self, reason: str):
        """Escalate rather than stop. The show always goes on."""
        if not self._preparing:
            return
        self._preparing = False
        v = self.current_video
        name = v.wheel_label if v is not None else "?"
        self._prepare_attempt += 1

        if self._prepare_attempt <= 3 and v is not None and v.path:
            self.log.emit(f"'{name}' did not open ({reason}) — retry "
                          f"{self._prepare_attempt} of 3.")
            self.question_text.emit("LOADING\u2026")
            self._later(0.4, lambda: self._begin_prepare(v))
            return

        replacement = self._fallback_video()
        if replacement is not None:
            self.log.emit(f"[Video] '{name}' WILL NOT PLAY ({reason}) — "
                          f"playing '{replacement.wheel_label}' instead so the "
                          f"show continues. The wheel chose '{name}': fix or "
                          f"re-pick its file on the EDITOR page.")
            self.current_video = replacement
            self._prepare_attempt = 0
            self._later(0.2, lambda: self._begin_prepare(replacement))
            return

        self.log.emit(f"No clip would open. Running '{name}' as a timed cue so "
                      f"the relays still fire on schedule.")
        self._begin_virtual_playback()

    def _fallback_video(self):
        """Another playlist entry with a real file that we have not tried.

        Chosen at random among them. It used to be the FIRST working entry,
        so a clip that would not open silently turned into "the first clip
        plays every time", whatever the wheel had landed on — which looks
        exactly like a wheel that is not random. The log says plainly which
        clip failed and what played instead.
        """
        pool = []
        for candidate in self.cfg.playlist:
            if not candidate.path:
                continue
            full = os.path.abspath(candidate.path)
            if full in self._tried_paths or not os.path.isfile(full):
                continue
            pool.append(candidate)
        return entropy.choice(pool) if pool else None

    # ------------------------------------------------- picture-less fallback
    def _begin_virtual_playback(self):
        """Run the cue on a clock instead of a decoder.

        The screen shows a notice, but triggers fire at their timestamps, the
        countdown, loops and breaks all behave normally, and the show never
        halts because of a file or codec problem.
        """
        v = self.current_video
        if v is None:
            self._later(0.5, self.stop_all)
            return
        length = v.end_time if v.end_time > 0 else 0.0
        if length <= 0:
            length = max((t.timestamp for t in v.triggers), default=10.0) + 3.0
        self._virtual_length = max(1.0, length - v.start_time)
        self._virtual = True
        self._preparing = False
        self.question_text.emit("NO PICTURE \u2014 CUE RUNNING")
        trim_start = v.start_time
        trim_end = v.end_time if v.end_time > 0 else float("inf")
        for t in v.triggers:
            t.has_fired = not (trim_start <= t.timestamp < trim_end)
        self._run_countdown_then(self._start_virtual_playback)

    def _start_virtual_playback(self):
        v = self.current_video
        self._vclock_set(v.start_time if v is not None else 0.0, paused=False)
        self._suspended = False
        self._last_timecode = 0.0
        self.playing_changed.emit(True)
        self._set_state(S_PLAYING)
        self._play_timer.start()
        self._update_status()

    def _on_media_status(self, status):
        if self._preparing and status in _LOADED:
            self._preparing = False
            self._on_prepared()
        elif (status == QMediaPlayer.MediaStatus.EndOfMedia
                and self.state == S_PLAYING):
            self.finish_video()
        elif (status == QMediaPlayer.MediaStatus.InvalidMedia
                and self._preparing):
            self._prepare_failed("the decoder rejected the file")

    def _check_stall(self, pos: float, dur: float = 0.0) -> bool:
        """Playback claims to be running but the clock is frozen.

        Nudge it back to life, and if it stays stuck hand the rest of the cue
        to the wall clock so the triggers still fire on time.
        """
        now = time.monotonic()
        # A seek or a rate change legitimately makes the clock jump or crawl, so
        # give the player a moment before deciding it has died. Slow playback is
        # not a stall either: at 0.25x the position moves a quarter as far per
        # tick, and the old fixed 0.02 s threshold called that frozen.
        if now < self._seek_guard:
            self._last_pos = pos
            self._stall_since = 0.0
            return True
        moved = abs(pos - self._last_pos) > 0.02 * max(0.1, self._playback_rate)
        self._last_pos = pos
        if moved:
            self._stall_since = 0.0
            self._stall_fixes = 0
            return True

        if self._stall_since <= 0.0:
            self._stall_since = now
            return True

        stalled = now - self._stall_since
        if stalled < 2.5:
            return True

        self._stall_since = now
        self._stall_fixes += 1
        v = self.current_video
        if self._stall_fixes == 1:
            self.log.emit("Playback stalled — nudging the player.")
            self.player.pause()
            self.player.play()
            return False
        if self._stall_fixes == 2:
            self.log.emit("Still stalled — seeking forward slightly.")
            self.player.setPosition(int((pos + 0.25) * 1000))
            self.player.play()
            return False

        self.log.emit("Player will not recover — finishing this cue on the "
                      "clock so the show keeps running.")
        start = v.start_time if v is not None else 0.0
        if v is not None and v.end_time > 0:
            end = v.end_time
        elif dur > pos:
            end = dur                    # the container knows how long it is
        else:
            end = pos + 5.0
        remaining = max(1.0, end - pos)
        self._virtual = True
        self._virtual_length = (pos - start) + remaining
        # Carry on from exactly here, at the current rate. The old conversion
        # forgot the rate, so a stall at 2x jumped the cue forward.
        self._vclock_set(pos, paused=False)
        self.player.stop()
        return False

    def _on_media_error(self, _error, message: str):
        self.log.emit(f"Media error: {message}")
        if self._preparing:
            self._prepare_failed(message or "player error")

    def _on_prepared(self):
        """videoPlayer.isPrepared reached — seek trim IN, arm triggers, count."""
        v = self.current_video
        if v is None or self.state != S_COUNTDOWN:
            return
        self._virtual = False
        self._prepare_attempt = 0
        trim_start = v.start_time
        trim_end = v.end_time if v.end_time > 0 else float("inf")
        # Always: a reused player may not be sitting at zero.
        self.player.setPosition(int(max(0.0, trim_start) * 1000))
        for t in v.triggers:
            t.has_fired = not (trim_start <= t.timestamp < trim_end)
        self._run_countdown_then(self._start_video_playback)

    def _run_countdown_then(self, go_callback):
        seconds = max(0, int(self.cfg.ui.countdown_seconds))

        def step(i: int):
            if i > 0:
                self.countdown_text.emit(str(i))
                self._later(1.0, lambda: step(i - 1))
            else:
                self.countdown_text.emit("GO!")
                self._later(0.5, _go)

        def _go():
            self.countdown_text.emit("")
            self._set_state(S_TRANSITION)
            self.fade_wheel.emit(False)
            self._later(self.cfg.ui.fade_duration, go_callback)

        if seconds > 0:
            step(seconds)
        else:
            _go()

    def _start_video_playback(self):
        v = self.current_video
        trim_start = v.start_time if v is not None else 0.0
        self.player.play()
        # Some backends drop a seek issued before the first play(); the clip
        # then opened on frame 0 with the trim-IN triggers already armed.
        if (trim_start > 0.05
                and abs(self.player.position() / 1000.0 - trim_start) > 0.25):
            self.player.setPosition(int(trim_start * 1000))
        self._suspended = False
        self._reset_interp()
        self._arm_seek_guard()
        self._last_timecode = 0.0
        self.playing_changed.emit(True)
        self._set_state(S_PLAYING)
        self._play_timer.start()
        self._update_status()

    def _playing_tick(self):
        """Update() port — trigger firing + trim enforcement."""
        if self.state != S_PLAYING:
            self._play_timer.stop()
            return
        v = self.current_video
        if v is None:
            return

        if self._virtual:
            if self._v_paused:
                return                             # paused -> clock frozen
            # No decoder involved: the cue runs on a wall clock, scaled by the
            # playback rate so 2x really is twice as fast here too.
            pos = self._vclock()
            dur = v.start_time + self._virtual_length
        else:
            if self.player.playbackState() != \
                    QMediaPlayer.PlaybackState.PlayingState:
                return                             # paused -> no triggers
            raw, pos = self._decoder_position()
            dur = self.player.duration() / 1000.0
            if not self._check_stall(raw, dur):
                return

        # IN TIMESTAMP ORDER. The list is stored in whatever order the user
        # typed it, and iterating it raw meant that any tick covering more than
        # one trigger -- which is every tick at 2x or 4x playback, and every
        # seek -- fired them in list order. A clip with "relay ON at 2 s, OFF at
        # 8 s" typed the other way round therefore left the relay ON after
        # jumping past both. On real hardware that is a motor that does not stop.
        #
        # Each trigger goes out at its timestamp minus its relay's lead time,
        # so a slow actuator (a fog machine heating up, a valve, a motor
        # spinning up) can be started early and still land on the frame.
        relays = self.cfg.esp.relays
        for trig in self._firing_order(v):
            if not trig.has_fired and pos >= trig.fire_time(relays):
                trig.has_fired = True
                self.execute_trigger(trig)

        trim_start = v.start_time
        trim_end = v.end_time if v.end_time > 0 else (dur if dur > 0 else 0.0)
        now = time.monotonic()
        if now - self._last_timecode >= TIMECODE_EVERY:
            self._last_timecode = now
            self.timecode_updated.emit(max(0.0, pos - trim_start),
                                       max(0.0, trim_end - trim_start))

        reached_trim = v.end_time > 0 and pos >= v.end_time
        # A wall clock knows exactly where the end is; a decoder may stop a
        # hair short of its reported duration and never say EndOfMedia.
        reached_end = dur > 0 and pos >= (dur if self._virtual else dur - 0.12)
        if reached_trim or reached_end:
            self.finish_video()

    def _firing_order(self, v) -> List:
        """Triggers in the order they must go out: by fire time (timestamp
        minus lead), ties broken by timestamp, then by the order typed."""
        relays = self.cfg.esp.relays
        return sorted(v.sorted_triggers(), key=lambda t: t.fire_time(relays))

    def execute_trigger(self, trigger):
        """ExecuteTrigger port — updates the 'True State' the RelayBank mirrors."""
        if trigger.relay_id not in self.relays:
            self.log.emit(f"[Trigger] unknown relay '{trigger.relay_id}' — "
                          f"it may have been deleted.")
            return
        self.relays[trigger.relay_id] = bool(trigger.state)
        self.log.emit(f"[Trigger] {trigger.label(self.cfg.esp.relays)}")
        self._emit_relays()

    def finish_video(self):
        if self.state != S_PLAYING:                # double-decrement guard
            return
        # Leave PLAYING immediately. finish_video can be reached from the tick,
        # from EndOfMedia, from SKIP and from a scrub to the end, and two of
        # those arriving in the same instant used to decrement the repeat
        # counter twice.
        self._set_state(S_TRANSITION)
        self.timecode_updated.emit(0.0, 0.0)
        self.playing_changed.emit(False)
        self._play_timer.stop()
        self.player.stop()
        self._virtual = False
        self._v_paused = False
        self._suspended = False
        self.set_speed(1.0)
        self._force_relays_off()

        self.loops_remaining -= 1
        if self.loops_remaining > 0:
            # A break belongs BETWEEN videos. Running one after the last
            # repeat left the audience staring at a countdown for a round
            # that never comes.
            self._break_sequence()
        else:
            self.log.emit("Last repeat finished — no closing break.")
            self._finish_run()

    # ================================================================= BREAK / LOOP
    def _break_sequence(self):
        self._set_state(S_BREAK)
        self.fade_wheel.emit(True)
        if self.session_break_time > 0:
            self.question_text.emit("BREAK TIME")
            # Against a deadline, not by adding up timer intervals: Windows
            # stretches the timers of a window that is not in front, and a
            # sixty-second break counted by intervals could run for minutes.
            self._break_deadline = time.monotonic() + self.session_break_time
            self._break_left = self.session_break_time
            self.countdown_text.emit(str(int(math.ceil(self._break_left))))
            self._break_timer.start()
        else:
            self._after_break()

    def _break_tick(self):
        self._break_left = self._break_deadline - time.monotonic()
        if self._break_left > 0:
            # Rounded up, so the last second reads "1" rather than "0".
            self.countdown_text.emit(str(int(math.ceil(self._break_left))))
        else:
            self._break_timer.stop()
            self._after_break()

    def _after_break(self):
        if self.loops_remaining <= 0:
            self.stop_all()
            return
        if not self.cfg.root_questions:
            self.stop_all()
            return
        # Clear the pick from the previous round. Leaving it set meant that if
        # the next spin failed to choose a video for any reason, the old one
        # quietly played again and the repeat counter still went down.
        self.current_video = None
        self.active_root_index = 0
        question = self.saved_loop_question
        if question is not None and self._usable_answers(question):
            # Re-ask the question that chose the video, and remember that it is
            # not necessarily root #0 so the flow continues from the right place.
            # By identity. list.index() compares with ==, and two questions
            # with the same text and answers compare equal, so a duplicated
            # question sent the flow back to the first copy.
            self.active_root_index = next(
                (i for i, rq in enumerate(self.cfg.root_questions)
                 if rq is question), 0)
            self.load_question(question, is_root=True)
        else:
            self.load_question(self.cfg.root_questions[0], is_root=True)

    # ================================================================= misc controls
    def _arm_spin_watchdog(self):
        """The show must never sit forever on SPINNING.

        This has to be sized against what the wheel can ACTUALLY do. The old
        version used max(max_spin_time, draw_max_time) + 8 — seventeen seconds
        with the stock settings — while a physics spin could legitimately run
        to 18.8 s. About one spin in a hundred was therefore cut off by its own
        watchdog, and because the wheel was still turning it refused the next
        spin request, so the show waited on a result that could never arrive.
        That is the failure that ended with the app being restarted.

        Both the wheel and this watchdog now derive from the same published
        ceiling, so they cannot disagree.
        """
        ws = self.cfg.wheel
        longest = float(getattr(ws, "spin_time_limit", 35.0))
        # The wheel holds still for settle_hold before it announces, and that
        # hold (up to 5 s) used to be missing here -- with a long hold the
        # watchdog fired while the wheel was sitting on its answer.
        hold = max(0.0, min(5.0, float(getattr(ws, "settle_hold", 0.7))))
        ep = self._epoch
        serial = self._spin_serial

        def _rescue():
            if (ep != self._epoch or self.state != S_SPINNING
                    or serial != self._spin_serial):
                return
            self.log.emit("The wheel never reported a result.")
            self._spin_rescued = True
            self.on_wheel_result(-1)

        # The wheel's own deadline is limit + hold + 2 s; this sits comfortably
        # after it, so in practice the wheel always answers first.
        self._later(longest + hold + 8.0, _rescue)

    def _force_relays_off(self):
        for rid in self.relays:
            self.relays[rid] = False
        self._emit_relays()

    # ------------------------------------------------- audio
    def set_volume(self, volume: float):
        volume = max(0.0, min(1.0, float(volume)))
        self.cfg.ui.volume = volume
        self.audio.setVolume(volume)
        self.volume_changed.emit(volume, self.audio.isMuted())

    def set_muted(self, muted: bool):
        self.cfg.ui.muted = bool(muted)
        self.audio.setMuted(bool(muted))
        self.volume_changed.emit(self.audio.volume(), bool(muted))
        self.log.emit("Audio muted." if muted else "Audio unmuted.")

    def toggle_mute(self):
        self.set_muted(not self.audio.isMuted())

    def apply_audio_settings(self):
        """Re-read volume / mute from the config (after an undo, a load or a
        page reset replaced it underneath us). Silent when nothing changed."""
        u = self.cfg.ui
        volume = max(0.0, min(1.0, float(u.volume)))
        if abs(self.audio.volume() - volume) > 1e-3:
            self.set_volume(volume)
        if bool(u.muted) != self.audio.isMuted():
            self.set_muted(bool(u.muted))

    @property
    def is_muted(self) -> bool:
        return self.audio.isMuted()

    @property
    def volume(self) -> float:
        return self.audio.volume()

    # ------------------------------------------------- transport
    def is_playing(self) -> bool:
        return (self.state == S_PLAYING and self.player.playbackState()
                == QMediaPlayer.PlaybackState.PlayingState)

    def position(self) -> float:
        """Where the cue is, in clip seconds — decoder or wall clock.

        The transport used to read self.player.position() directly, which sits
        frozen at zero during a picture-less cue, so restart and seek did
        nothing there (or worse, re-fired every trigger at once).
        """
        if self._virtual:
            return self._vclock()
        return self.player.position() / 1000.0

    def duration(self) -> float:
        """Clip length in seconds, from whichever clock is running."""
        if self._virtual:
            v = self.current_video
            return (v.start_time if v is not None else 0.0) + self._virtual_length
        return self.player.duration() / 1000.0

    def trim_window(self) -> Tuple[float, float]:
        """(in, out) for the current clip, with a real number for the out point
        even when the container has not reported a duration yet."""
        v = self.current_video
        if v is None:
            return 0.0, 0.0
        start = max(0.0, v.start_time)
        if v.end_time > 0:
            return start, max(start, v.end_time)
        dur = self.duration()
        return start, (max(start, dur) if dur > 0 else float("inf"))

    def restart_video(self):
        """Jump back to the trim IN point and re-arm every trigger — a clean
        restart of the current clip without touching loops or the game flow."""
        if self.state != S_PLAYING or self.current_video is None:
            self.log.emit("Restart ignored: no video is playing.")
            return
        v = self.current_video
        trim_start, trim_end = self.trim_window()
        for t in v.triggers:
            t.has_fired = not (trim_start <= t.timestamp < trim_end)
        self._force_relays_off()
        if self._virtual:
            self._vclock_set(trim_start, paused=False)
        else:
            self.player.setPosition(int(trim_start * 1000))
            self.player.play()
        self._reset_interp()
        self._arm_seek_guard()
        self._set_suspended(False)
        self.countdown_text.emit("")
        self.playing_changed.emit(True)
        self.log.emit(f"Restarted '{v.wheel_label}' from {trim_start:.2f}s.")

    def seek_to(self, seconds: float):
        """Scrub during the show; relay state is recomputed for that moment.

        Dragging the scrubber to the very end must END the clip properly --
        decrementing the repeat count and running the break -- not just park the
        playhead on the last frame and wait for a tick that may never come.
        """
        if self.state != S_PLAYING or self.current_video is None:
            return
        v = self.current_video
        trim_start, trim_end = self.trim_window()
        finite_end = trim_end if trim_end != float("inf") else None

        if finite_end is not None and float(seconds) >= finite_end - 0.05:
            self.log.emit("Scrubbed to the end — finishing this clip.")
            self.finish_video()
            return

        target = max(trim_start, float(seconds))
        if finite_end is not None:
            target = min(target, finite_end - 0.05)

        if self._virtual:
            self._vclock_set(target)
        else:
            self.player.setPosition(int(target * 1000))
        self._reset_interp()
        self._arm_seek_guard()

        # The state the cue would be in at `target`, using the same fire times
        # (timestamp minus lead) that live playback uses.
        relays = self.cfg.esp.relays
        rebuilt = {rid: False for rid in self.relays}
        for t in self._firing_order(v):
            inside = trim_start <= t.timestamp < trim_end
            fired = inside and t.fire_time(relays) <= target
            t.has_fired = fired or not inside
            if fired and t.relay_id in rebuilt:
                rebuilt[t.relay_id] = bool(t.state)
        if rebuilt != self.relays:
            self.relays = rebuilt
            self._emit_relays()

    def seek_by(self, delta_seconds: float):
        if self.state == S_PLAYING:
            self.seek_to(self.position() + delta_seconds)

    def _arm_seek_guard(self, seconds: float = 1.2):
        """Suppress the stall detector for a moment after a deliberate jump."""
        self._seek_guard = time.monotonic() + seconds
        self._last_pos = -1.0
        self._stall_since = 0.0
        self._stall_fixes = 0

    def toggle_pause(self):
        """AdvancedVideoControls.TogglePlayPause."""
        if self.state != S_PLAYING:
            return
        if self._virtual:
            # picture-less cue: freeze or resume the wall clock
            pausing = not self._v_paused
            self._vclock_set(self._vclock(), paused=pausing)
        else:
            pausing = (self.player.playbackState()
                       == QMediaPlayer.PlaybackState.PlayingState)
            if pausing:
                self.player.pause()
            else:
                self.player.play()
            self._reset_interp()
            self._arm_seek_guard()
        self._set_suspended(pausing)
        self.countdown_text.emit("PAUSED" if pausing else "")
        self.playing_changed.emit(not pausing)

    def is_paused(self) -> bool:
        if self.state != S_PLAYING:
            return False
        if self._virtual:
            return self._v_paused
        return (self.player.playbackState()
                != QMediaPlayer.PlaybackState.PlayingState)

    def _set_suspended(self, paused: bool):
        """Release (or restore) the relays for a pause, if configured to."""
        want = bool(paused) and bool(getattr(self.cfg.ui,
                                             "pause_releases_relays", True))
        if want == self._suspended:
            return
        self._suspended = want
        if want:
            self.log.emit("[Pause] Relays released while paused.")
        elif any(self.relays.values()):
            self.log.emit("[Pause] Relays restored to the cue.")
        self._emit_relays()

    def skip_to_end(self):
        """Finish this clip now, respecting loops and breaks.

        Every trigger inside the trim window is fired first, in order, so the
        hardware ends up in the state the clip would have left it in. Skipping
        used to jump straight to the end with the relays wherever they happened
        to be, which could strand a motor ON.
        """
        if self.state != S_PLAYING:
            self.log.emit("Cannot skip: no clip is playing.")
            return
        v = self.current_video
        if v is not None:
            trim_start, trim_end = self.trim_window()
            for t in v.sorted_triggers():
                if not t.has_fired and trim_start <= t.timestamp < trim_end:
                    t.has_fired = True
                    self.execute_trigger(t)
        self.finish_video()

    def set_speed(self, speed: float):
        """Change playback rate, and keep everything that depends on it honest.

        The rate is remembered because two other things need it: the picture-less
        cue runs on a wall clock and has to advance at the same rate, and the
        stall detector compares distance travelled per tick, which scales with
        it. Without that, selecting 0.25x looked exactly like a frozen decoder
        and the recovery ladder started "fixing" a perfectly healthy clip.
        """
        rate = max(0.1, min(8.0, float(speed)))
        if self._virtual and self.state == S_PLAYING:
            # Re-anchor the wall clock so the position does not jump.
            self._vclock_set(self._vclock())
        self._reset_interp()
        self._playback_rate = rate
        self.player.setPlaybackRate(rate)
        self._arm_seek_guard(0.8)
        self.speed_changed.emit(rate)

    @property
    def playback_rate(self) -> float:
        return self._playback_rate
