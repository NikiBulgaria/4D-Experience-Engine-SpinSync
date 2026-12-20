"""
main.py — application entry point.

    python main.py            start in fullscreen show mode
    python main.py --windowed start windowed
    python main.py --settings open straight into settings

Wires everything together the way the Unity scene did:
  AppConfig  <->  GameEngine (VideoHardwareController)
             <->  ShowWindow (scene canvas + VideoPlayer + wheel)
             <->  SettingsWindow (all the custom inspectors)
  EspLink (Uduino UDP + TrafficManager) <- RelayBank (DualRelayController)
                                           bound to the engine's relay state.
  AudioRouter  ->  every audio sink (show video, Trigger Tester preview, the
                   wheel's peg clicks), kept on the playback device Windows is
                   using right now -- headphones plugged in mid-show take the
                   sound with no restart.
On exit every relay is commanded OFF before the socket closes; if the app is
killed hard, the firmware's own failsafe (4 s with the new firmware, 1.5 s
with the old) kills them anyway.
"""

from __future__ import annotations

import os
import signal
import sys
import time
import traceback

from PyQt6.QtCore import QTimer
from PyQt6.QtGui import QColor, QPalette
from PyQt6.QtWidgets import QApplication

import wheel_audio
from audio_router import AudioRouter
from config import AppConfig, PRIORITY_CRITICAL
from rng import entropy
from esp_link import EspLink, RelayBank
from game_engine import GameEngine
from settings_window import SettingsWindow
from show_window import ShowWindow

_APP_STYLE = """
QWidget        { background-color: #14161a; color: #d7dbe2; font-size: 13px; }
QGroupBox      { border: 1px solid #2a2e36; border-radius: 8px;
                 margin-top: 12px; padding-top: 10px; font-weight: 700;
                 color: #9adfe6; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; }
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {
                 background: #1d2026; border: 1px solid #2f333c;
                 border-radius: 6px; padding: 4px 6px;
                 selection-background-color: #1d939e; }
QComboBox QAbstractItemView { background: #1d2026; }
QPushButton    { background: #23262d; border: 1px solid #33373f;
                 border-radius: 7px; padding: 6px 12px; }
QPushButton:hover   { background: #2c313a; border-color: #35c5d0; }
QPushButton:pressed { background: #191c21; }
QPushButton:disabled{ color: #5c626d; }
QListWidget, QTableWidget {
                 background: #171a1f; border: 1px solid #2a2e36;
                 border-radius: 7px; }
QListWidget::item:selected { background: #1d939e; color: #ffffff; }
QHeaderView::section { background: #1d2026; border: 0;
                 border-bottom: 1px solid #2a2e36; padding: 4px; }
QTabWidget::pane { border: 1px solid #2a2e36; border-radius: 8px; }
QTabBar::tab   { background: #1a1d22; padding: 8px 16px;
                 border-top-left-radius: 8px; border-top-right-radius: 8px;
                 margin-right: 2px; }
QTabBar::tab:selected { background: #23262d; color: #9adfe6; }
QCheckBox::indicator, QRadioButton::indicator { width: 15px; height: 15px; }
QProgressBar   { background: #1d2026; border: 1px solid #2f333c;
                 border-radius: 6px; text-align: center; }
QProgressBar::chunk { background: #1d939e; border-radius: 5px; }
QScrollBar:vertical { background: #14161a; width: 11px; }
QScrollBar::handle:vertical { background: #2f333c; border-radius: 5px;
                 min-height: 24px; }
QScrollBar:horizontal { background: #14161a; height: 11px; }
QScrollBar::handle:horizontal { background: #2f333c; border-radius: 5px; }
QToolTip       { background: #23262d; color: #d7dbe2;
                 border: 1px solid #35c5d0; }
QSplitter::handle { background: #22252b; }
"""


def _dark_palette() -> QPalette:
    p = QPalette()
    p.setColor(QPalette.ColorRole.Window, QColor("#14161a"))
    p.setColor(QPalette.ColorRole.Base, QColor("#171a1f"))
    p.setColor(QPalette.ColorRole.Text, QColor("#d7dbe2"))
    p.setColor(QPalette.ColorRole.WindowText, QColor("#d7dbe2"))
    p.setColor(QPalette.ColorRole.Button, QColor("#23262d"))
    p.setColor(QPalette.ColorRole.ButtonText, QColor("#d7dbe2"))
    p.setColor(QPalette.ColorRole.Highlight, QColor("#1d939e"))
    p.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    return p


def _safe_console():
    """Never let a log line crash the show.

    The logs use characters such as an arrow or a play symbol. Printed to a
    console that is redirected to a file or a pipe, Python encodes with the
    Windows ANSI code page, which has no such characters, and print() raises.
    Inside a Qt slot that exception is fatal (see _install_crash_guard), so
    an innocent log line could take the whole show down.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def _install_crash_guard(report):
    """Keep the show running through an unexpected Python error.

    PyQt6 answers an exception that escapes a slot by calling qFatal(), which
    aborts the process: one bug in one button handler would end a live show
    mid-video (the board then drops every relay a few seconds later). Instead the
    error is written to errors.log beside the settings, reported in the
    settings status line, and the event loop carries on. The engine's own
    watchdogs and STOP recover the flow from there.
    """
    log_path = os.path.join(os.path.dirname(AppConfig.default_path()),
                            "errors.log")

    def hook(exc_type, exc, tb):
        if issubclass(exc_type, KeyboardInterrupt):
            QApplication.quit()
            return
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        try:
            sys.__stderr__.write(text)
        except Exception:                                 # noqa: BLE001
            pass
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"---- {time.strftime('%Y-%m-%d %H:%M:%S')}\n{text}\n")
        except OSError:
            pass
        try:
            report(f"[Error] {exc_type.__name__}: {exc} — the show keeps "
                   f"running; details in {log_path}")
        except Exception:                                 # noqa: BLE001
            pass

    sys.excepthook = hook


def main() -> int:
    _safe_console()
    app = QApplication(sys.argv)
    app.setApplicationName("ESP32-S3 Show Controller")
    app.setStyle("Fusion")
    app.setPalette(_dark_palette())
    app.setStyleSheet(_APP_STYLE)

    cfg = AppConfig.load()
    entropy.set_mode(cfg.wheel.entropy)

    link = EspLink(cfg.esp)
    bank = RelayBank(link, cfg.esp)
    engine = GameEngine(cfg)
    bank.game_source = engine.relay_states           # BindToGame
    # push a fired trigger to the board at once, not on the next bank poll
    engine.relays_changed.connect(lambda _states: bank.poke())

    # Sound follows the device in use. Created before anything that plays, so
    # every sink starts on the right device and is moved with the rest.
    router = AudioRouter(cfg.ui, app)
    router.attach(engine.audio)
    wheel_audio.install(cfg, router, app)

    show = ShowWindow(cfg, engine, link)
    show.attach_router(router)
    settings = SettingsWindow(cfg, engine, link, bank, router=router)

    # console mirror of every subsystem log
    for sig in (engine.log, link.log, router.log):
        sig.connect(lambda m: print(m))
        sig.connect(settings.show_log)
    _install_crash_guard(settings.show_log)
    router.device_changed.connect(show.show_audio_device)
    print(f"[Audio] Output → {router.current_description()}  "
          f"({'Windows default' if router.follows_system else 'pinned'})")
    if cfg.load_error:
        msg = (f"[Config] settings.json could not be read ({cfg.load_error}). "
               f"Running on defaults; the file was kept and backed up.")
        print(msg)
        settings.show_log(msg)

    def open_settings():
        # The show keeps running underneath — nothing is paused or reset.
        if show.isFullScreen() and not cfg.ui.settings_keeps_fullscreen:
            show.ensure_windowed()      # keep the title bar when leaving fullscreen
        settings.show()
        settings.raise_()
        settings.activateWindow()

    def back_to_show():
        settings.hide()
        show.enter_show_mode()

    show.request_settings.connect(open_settings)
    # the restart count is set on the show screen; saved with Save Settings
    show.settings_touched.connect(settings.mark_dirty)
    settings.return_to_show.connect(back_to_show)
    # live edits repaint the show immediately, mid-video
    settings.ui_changed.connect(show.apply_ui_settings)
    settings.ui_changed.connect(lambda: entropy.set_mode(cfg.wheel.entropy))
    # an undo / load / reset may have changed the device choice or the volume
    settings.ui_changed.connect(lambda: router.refresh(announce=True))
    settings.ui_changed.connect(engine.apply_audio_settings)

    # boot ----------------------------------------------------------------
    engine.stop_all()                                # paints READY state
    if cfg.esp.auto_connect:
        link.start()

    if "--settings" in sys.argv:
        show.showNormal()
        show.resize(1100, 680)
        open_settings()
    elif "--windowed" in sys.argv:
        cfg.ui.fullscreen_on_start = False
        show.enter_show_mode()
    else:
        show.enter_show_mode()

    # shutdown ---------------------------------------------------------------
    def cleanup():
        """Nothing here may raise: this is the last chance to de-energise the
        hardware, so each step is protected on its own rather than letting the
        first failure skip the rest."""
        for step in (engine.stop_all, bank.all_off):
            try:
                step()
            except Exception as ex:                       # noqa: BLE001
                print(f"[Shutdown] {step.__name__} failed: {ex}")
        try:
            # An explicit OFF per relay, at CRITICAL, so it jumps the queue and
            # goes out even if a sequence was mid-flight.
            for relay in cfg.esp.relays:
                link.request_command("SetRelay", PRIORITY_CRITICAL,
                                     relay.pin, 0)
            link.flush()          # every packet, not the first eight
        except Exception as ex:                           # noqa: BLE001
            print(f"[Shutdown] Could not push the OFF commands: {ex}")
        try:
            link.stop()
        except Exception as ex:                           # noqa: BLE001
            print(f"[Shutdown] Could not close the link: {ex}")

    app.aboutToQuit.connect(cleanup)
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    # let the interpreter notice Ctrl+C in the terminal
    keepalive = QTimer()
    keepalive.timeout.connect(lambda: None)
    keepalive.start(300)

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
