"""
audio_router.py — every sound in the app follows the playback device you are
actually using.

THE PROBLEM
===========
`QAudioOutput()` with no argument binds to whatever Windows called the default
device *at the moment it was constructed* and stays there. Plug headphones in
after launch, or let a Bluetooth headset connect, and the show keeps playing out
of the speakers (or into a device that no longer exists, which is silence) until
the app is restarted.

WHAT THIS DOES
==============
One `AudioRouter` owns the decision "which device should sound come out of" and
pushes it into every audio sink the app has: the show's video player, the
Trigger Tester's preview player, and the wheel's peg-click voices.

  * Follow mode (the default, `ui.audio_device == ""`): whatever Windows
    currently calls the default playback device. Headphones connect and become
    the default -> the show moves to them, mid-video, without a restart.
    They disconnect -> it moves back.
  * Pinned mode: a specific device chosen on the SHOW page. If that device is
    unplugged the router falls back to the system default and moves back to it
    automatically the moment it reappears.

Two independent triggers keep it honest:

  1. `QMediaDevices.audioOutputsChanged`, which Qt raises from the Windows
     IMMNotificationClient on device add / remove / default change. A short
     settle delay follows it, because a Bluetooth headset typically appears a
     moment before Windows promotes it to default.
  2. A slow poll (every 1.5 s) as a backstop, so a missed or coalesced
     notification can never leave the show on the wrong device for long.

Switching is done with `QAudioOutput.setDevice()` / `QSoundEffect
.setAudioDevice()`, which Qt applies live: playback continues, it only changes
where the sound goes.
"""

from __future__ import annotations

from typing import List, Tuple

from PyQt6 import sip
from PyQt6.QtCore import QObject, QTimer, pyqtSignal
from PyQt6.QtMultimedia import QAudioDevice, QAudioOutput, QMediaDevices

POLL_MS = 1500          # backstop poll
SETTLE_MS = 350         # after a device notification, look again a bit later


def device_key(device) -> str:
    """A stable string id for a QAudioDevice ('' for a null device)."""
    try:
        if device is None or device.isNull():
            return ""
        return bytes(device.id()).decode("utf-8", errors="replace")
    except Exception:                                    # noqa: BLE001
        return ""


def device_label(device) -> str:
    try:
        if device is None or device.isNull():
            return "no audio device"
        return device.description() or "audio device"
    except Exception:                                    # noqa: BLE001
        return "audio device"


class AudioRouter(QObject):
    """Keeps every registered audio sink on the right playback device."""

    device_changed = pyqtSignal(str)      # description of the device now in use
    devices_changed = pyqtSignal()        # the list of outputs changed
    log = pyqtSignal(str)

    def __init__(self, ui_settings, parent=None):
        super().__init__(parent)
        self.ui = ui_settings
        self._sinks: list = []
        self._current = QAudioDevice()
        self._current_key = ""
        self._current_missing = False     # current device vanished from the list
        self._known: dict = {}            # key -> description, last snapshot

        # QMediaDevices only emits its change signals while an instance exists,
        # so this one lives as long as the router does.
        self._media = QMediaDevices(self)
        self._media.audioOutputsChanged.connect(self._on_outputs_changed)

        self._settle = QTimer(self)
        self._settle.setSingleShot(True)
        self._settle.setInterval(SETTLE_MS)
        self._settle.timeout.connect(self.refresh)

        self._poll = QTimer(self)
        self._poll.setInterval(POLL_MS)
        self._poll.timeout.connect(self.refresh)
        self._poll.start()

        self._known = self._snapshot()
        self.refresh(announce=False)

    # ------------------------------------------------------------ public API
    def attach(self, sink) -> None:
        """Register a QAudioOutput or QSoundEffect and put it on the current
        device straight away. Deleted sinks are pruned automatically."""
        if sink is None:
            return
        self._sinks.append(sink)
        self._apply_to(sink, self._current)

    def detach(self, sink) -> None:
        self._sinks = [s for s in self._sinks if s is not sink]

    @property
    def follows_system(self) -> bool:
        return not getattr(self.ui, "audio_device", "")

    def current_device(self) -> QAudioDevice:
        return self._current

    def current_description(self) -> str:
        return device_label(self._current)

    def outputs(self) -> List[Tuple[str, str, bool]]:
        """[(key, description, is_system_default), ...] right now."""
        default_key = device_key(QMediaDevices.defaultAudioOutput())
        out = []
        for dev in QMediaDevices.audioOutputs():
            key = device_key(dev)
            if key:
                out.append((key, device_label(dev), key == default_key))
        return out

    def set_preferred(self, key: str, name: str = "") -> None:
        """'' = follow the Windows default; otherwise pin that device."""
        self.ui.audio_device = key or ""
        self.ui.audio_device_name = name if key else ""
        self.refresh(announce=True, force=True)

    def preferred_available(self) -> bool:
        key = getattr(self.ui, "audio_device", "")
        return (not key) or any(k == key for k, _n, _d in self.outputs())

    # ------------------------------------------------------------ internals
    def _snapshot(self) -> dict:
        try:
            return {device_key(d): device_label(d)
                    for d in QMediaDevices.audioOutputs() if device_key(d)}
        except Exception:                                # noqa: BLE001
            return dict(self._known)

    def _on_outputs_changed(self):
        # Look now, and again once Windows has finished re-arranging things.
        self.refresh()
        self._settle.start()

    def _target(self) -> QAudioDevice:
        outputs = QMediaDevices.audioOutputs()
        wanted = getattr(self.ui, "audio_device", "")
        if wanted:
            for dev in outputs:
                if device_key(dev) == wanted:
                    return dev
        default = QMediaDevices.defaultAudioOutput()
        if default.isNull() and outputs:
            return outputs[0]
        return default

    def refresh(self, announce: bool = True, force: bool = False) -> None:
        """Re-evaluate the device and move every sink if it changed."""
        snapshot = self._snapshot()
        if snapshot != self._known:
            added = [n for k, n in snapshot.items() if k not in self._known]
            removed = [n for k, n in self._known.items() if k not in snapshot]
            self._known = snapshot
            for name in added:
                self.log.emit(f"[Audio] Device connected: {name}")
            for name in removed:
                self.log.emit(f"[Audio] Device disconnected: {name}")
            self.devices_changed.emit()

        if self._current_key and self._current_key not in snapshot:
            # The device we are playing into has gone. Remember it, so that if
            # the same device (same id) comes straight back the sinks are
            # re-opened on it rather than left holding a dead stream.
            self._current_missing = True

        target = self._target()
        key = device_key(target)
        if not key:
            return                       # no output at all: keep what we have

        reopen = self._current_missing and key == self._current_key
        if key == self._current_key and not force and not reopen:
            return

        was = self._current_key
        self._current = target
        self._current_key = key
        self._current_missing = False
        self._prune()
        for sink in self._sinks:
            if reopen:
                self._apply_to(sink, QAudioDevice())     # force a fresh stream
            self._apply_to(sink, target)

        if was == key and not reopen:
            if force and not self.follows_system and not self.preferred_available():
                # The user just pinned a device that is not plugged in. Say so,
                # or the choice looks like it did nothing.
                name = getattr(self.ui, "audio_device_name", "") or "that device"
                self.log.emit(f"[Audio] {name} is not connected — staying on "
                              f"{device_label(target)} (fallback) until it is.")
            return
        how = ("pinned" if not self.follows_system and
               key == getattr(self.ui, "audio_device", "")
               else "Windows default")
        if not self.follows_system and key != getattr(self.ui, "audio_device", ""):
            how = "fallback - the chosen device is not connected"
        self.log.emit(f"[Audio] Output → {device_label(target)}  ({how})")
        if announce or was:
            self.device_changed.emit(device_label(target))

    def _prune(self):
        alive = []
        for sink in self._sinks:
            try:
                if not sip.isdeleted(sink):
                    alive.append(sink)
            except Exception:                            # noqa: BLE001
                pass
        self._sinks = alive

    @staticmethod
    def _apply_to(sink, device: QAudioDevice):
        try:
            if sip.isdeleted(sink):
                return
            if isinstance(sink, QAudioOutput):
                sink.setDevice(device)
            elif hasattr(sink, "setAudioDevice"):
                sink.setAudioDevice(device)
        except RuntimeError:
            pass                         # deleted between the check and the call
