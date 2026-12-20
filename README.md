# 🎡 SpinSync: Hardware-Synchronized Prize Wheel & Video Trigger System

**SpinSync** is a custom PyQt6 desktop application designed to bridge the gap between interactive digital interfaces and real-world hardware. Originally conceptualized in Unity, this Python port features a fully physics-driven prize wheel and an advanced video synchronization panel that triggers live ESP32-controlled relays.

Whether you are building custom arcade cabinets, interactive restaurant displays, or hardware-linked video experiences, SpinSync guarantees precise hardware responses (motors and voltage switches) synced perfectly to specific video timestamps.

![UI Showcase](https://img.shields.io/badge/UI-PyQt6-blue?style=flat-square)
![Hardware](https://img.shields.io/badge/Hardware-ESP32--S3-success?style=flat-square)
![Physics](https://img.shields.io/badge/Physics-Chipmunk2D_rigid_body-blueviolet?style=flat-square)
![Randomness](https://img.shields.io/badge/RNG-CSPRNG-orange?style=flat-square)
![Fairness](https://img.shields.io/badge/Fairness-%CF%87%C2%B2_verified-brightgreen?style=flat-square)

<img width="3640" height="664" alt="new" src="https://github.com/user-attachments/assets/652831a6-1ba2-4ac9-b341-1e530f65ba91" />

---

## ✨ Key Features

### 🎧 Sound follows your headphones — no restart

Plug headphones in, connect a Bluetooth headset, or switch the default device in
Windows, and the show moves to it **immediately, mid-video**. Unplug them and it
moves back. Every sound in the app follows: the show's video, the Trigger
Tester preview and the wheel's peg clicks.

`audio_router.py` owns the decision. It listens for Windows device
notifications (add, remove, default changed), looks again a moment later
because a Bluetooth headset appears before Windows promotes it to default, and
polls every 1.5 s as a backstop so a missed notification can never leave the
show on the wrong device for long. Switching is live — playback does not stop
or restart. A device that vanishes and comes back with the same id (a USB DAC
being re-enumerated, a driver reset) is re-opened rather than left holding a
dead stream.

* **Automatic** (the default) — whatever Windows is using right now.
* **Pinned** — pick a device under **🎛 SHOW → SOUND OUTPUT**. If it is
  unplugged the show falls back to the Windows default and returns to the
  pinned device the moment it is back.
* A toast on the show screen says where the sound went (`🔊 Sound →
  Headphones`), and **`D`** shows which device is in use at any time.

### 🎡 The wheel is a real rigid body in a real physics engine

`wheel_physics.py` builds an actual machine in **pymunk (Chipmunk2D)** — the same class of 2D solver Unity's 2D physics is built on — **to scale, in SI units**. Every number is a quantity you could measure on a real machine:

| Part | What it is |
|---|---|
| **wheel** | 1.50 m across, 20 kg, so I = ½MR² = **5.6 kg·m²**, on a `PivotJoint` |
| **bearing** | dry (Coulomb) friction, solved by Chipmunk as a torque-limited motor: it slows the wheel and holds it once stopped — but only as hard as a real bearing could |
| **pegs** | 48 steel pins, 14 mm, on a 0.70 m ring, turning with the wheel |
| **flapper** | a 30 g leather tongue 0.21 m long whose tip reaches ~2 cm in among the pegs, hanging **under gravity** on a light, well-damped return spring with a travel limit |
| **torque** | every substep the app sets one number: `τ = τ_hand − c_v·ω − c_q·ω|ω| + noise` (the bearing's friction is solved by the engine) |

Chipmunk integrates it, resolves the collisions and the joints, and hands back an angle. **Where it lands is not computed, chosen, drawn or nudged anywhere** — it is where the machine ended up.

### 🎲 Every spin: a random start, a hard push, a new speed

* **Random start.** Before every spin the wheel is stood at a fresh angle drawn
  from the OS cryptographic pool (a new question appears already turned; a
  re-spin crossfades to its new position, so nothing visibly jumps). This is
  the strongest fairness guarantee there is: the stop is *start + travel*, and
  with a uniformly random start that is uniform round the whole circle
  whatever the physics does — each slice wins in exact proportion to its width,
  and where the last spin stopped cannot influence the next.
* **Hard push, always different.** The wheel is let go at a speed drawn evenly
  between **Spin Speed ± Speed Variance** (default 700–1200 °/s, 1.9–3.3 turns a
  second), never below 360 °/s and never within 15 % of that range of the
  previous spin's speed. The hand holds on until the wheel actually reaches it
  — the old push let go at a fraction of the target because the pegs drag hard
  at speed. A spin now makes 9–26 turns and lasts about 17 s.
* Every spin's log line says where it started and how hard it was pushed:
  `[Wheel] from 155°, anticlockwise at 3.1 turns/s, 17.2 turns in 17.5 s, 573 peg strikes, rocked back and settled at 94.2° → '15 sec'`

### ↻ Automatic restarts

Next to **START SYSTEM** on the show screen is a **↻ RESTARTS** box. Set how many
times the show should start over by itself, then press START: after each
natural finish it waits three seconds (`RESTART 1 / 3` on screen) and runs
again, and the box counts down what is left. **RESET**, `S`, or pressing the
button during the three-second pause cancels the rest; a show that stops on an
error never restarts itself. The number is saved with **Save Settings**.

### 🔁 One More Spin

An answer's effect can be **One More Spin** (Game Flow page). If the wheel lands
on it, the same question is spun again — same slices, new random start, new
push — so you see what else could have come up. Its chance sets the width of
its slice like any other answer. After eight in a row the question is spun
once without it, so the show always moves on, and a question made of nothing
but One More Spin is skipped. It is currently on **WHICH VIDEO?** only
(chance 25 against 100 + 100, i.e. about 11 %).

### 🎯 Nothing picks the winner

There is **one** way a result is produced: the wheel is shoved, it turns until it
stops, and the slice under the pointer wins. The old *Draw* mode — pick a
winner from the chances first, then animate the wheel onto it — has been
**removed**, along with every other code path that chose an answer:

* The **chance** numbers on the Game Flow page only decide **how wide each
  slice is painted**. 0 % means the answer is not on the wheel at all. A slice
  that is twice as wide wins twice as often for exactly the reason it would on
  a real wheel: twice as much of the circle is that colour.
* If the wheel ever fails to report (it never should), the show **spins it
  again** instead of choosing for it.
* There is no "repeatable" random mode any more; every push comes from the OS
  cryptographic pool.
* The machine persists between spins like a real one: each spin starts exactly
  where the last one stopped.
* **Every spin is logged** with what physically happened, so any answer can be
  traced to the spin that produced it:
  `[Wheel] clockwise, 5.1 turns in 11.2 s, 292 peg strikes, rocked back and settled at 217.6° → 'Horror Clip 1'`

**About streaks.** Real randomness repeats more than people expect. With two
equal options the same one comes up **four times in a row in one of every
eight** runs of four spins; a slice set to 50 % (like *1 Round*) wins half of
all spins. Measured on this wheel, the chance that a spin lands on the same
answer as the one before is exactly what the slice sizes predict (for 50/50:
0.49–0.50; for 50/35/15: 0.38–0.40 against 0.395 expected) and the
spin-to-spin correlation is **−0.006**, i.e. none. If one particular clip keeps
*playing* regardless of what the wheel shows, check the log for
`WILL NOT PLAY`: that is a video file that fails to open, not the wheel.

### What a spin actually looks like

Measured: **~17 seconds, ~15 revolutions, ~550 peg strikes.** It decelerates the way a heavy thing with a good bearing does, and the last few seconds are the interesting part:

```
t= 1.0s   2.69 rev/s   just let go, a rattle of strikes
t= 3.0s   1.97 rev/s
t= 6.0s   1.17 rev/s   the ticks become countable
t= 9.0s   0.61 rev/s
t=12.0s   0.21 rev/s   the last revolution takes several seconds
t=14.0s   0.03 rev/s   it fails to climb a peg...
t=14.8s  -0.02 rev/s   ...and the flapper rolls it BACK
t=16.3s   stopped      settled in the gap between two pegs
```

That rock-back is not scripted. The flapper's spring pushes on the last peg it
could not clear, the bearing's friction can only resist so much, and the wheel
rolls back until the flapper hangs in a gap. It never stops balanced on top of a
peg with the flapper bent sideways — the earlier model could, because its
friction stopped the wheel outright below a threshold, which looked as if
something had reached in and stopped it.

**What you see is what is solved.** The pegs are drawn exactly where the solver
has them and the flapper at the solver's angle. The earlier renderer mirrored
the peg ring, so the drawn pegs were up to half a spacing off and the flapper
appeared to rest in mid-air between them.

### What a spin sounds like

Every collision of the flapper with a peg **clicks — at the moment the solver
resolved it, as loud as the impact was hard** (the relative normal velocity at
the contact, from ~8 m/s at full speed down to a couple of cm/s in the crawl).
Nothing is looped or put on a timer, so the rhythm *is* the physics: a rattle
that slows into countable ticks, then single heavy clicks, then the one it fails
to clear. The click is synthesised at start-up (no audio files ship with the
app) from a leather snap, a ringing steel pin and the wheel's wooden body, in
five variants played through a small polyphonic voice pool so a fast spin does
not sound like a machine gun. **◎ WHEEL → LOOK & SOUND** turns it on or off and
sets its loudness relative to the show volume; mute silences it too.

### What a spin looks like

* **Motion blur.** A camera or an eye integrates over time, so a fast wheel
  smears. Several sub-frame positions spanning a 234° film shutter are
  averaged, so speed reads as speed instead of as a strobe. The sample count
  adapts to the wheel's pixel size so a 4K screen stays inside the frame budget.
* **Lighting that does not rotate:** a key light and a rim vignette over a face
  that does, lacquer-shaded slices, a brushed metal frame, a drop shadow and a
  specular hub — the cues that make a flat disc read as an object.
* **Marquee bulbs** that shimmer when idle, chase at the wheel's own speed while
  it spins, and flash in the winner's colour.
* **A precise frame timer.** Windows snaps ordinary timers to its 15.6 ms tick,
  so a "16 ms" frame alternated between 15.6 and 31.2 ms and the wheel juddered.
* The static layers (frame, lighting, hub) are painted once per size, which
  halved the cost of a frame.

### Why the old wheel felt like it was shuffling

It launched at up to **7.8 revolutions a second** and was over in four. At that speed a 60 Hz display advances the wheel **30° per frame** — you are not seeing rotation, you are seeing eight unrelated positions a second, which looks exactly like slices being reshuffled. This one is let go at 1.9–3.3 turns a second — up to about 20° per frame at 60 Hz — and motion blur averages several sub-frame positions per frame, so it reads as a fast spinning wheel rather than a strobe; it then slows smoothly through every speed down to the crawl.

### The result is announced *after* the wheel stops

The winner used to go out the instant the solver settled, so the next question appeared while the wheel still looked like it was coming to rest — which reads as the answer having been decided in advance. The wheel now sits visibly still for a configurable beat (**Hold Before Result**, default 0.7 s) before anything is announced: it stops, the slice lights up, then the show moves on.

* **Unpredictable.** Every push is drawn fresh from the OS cryptographic pool — direction, speed, how long the hand stays on, inertia, bearing drag, air drag, dry friction, flapper stiffness — which alone spreads the stop over several whole turns; bearing noise during the spin moves it a further ~40° on average. Measured below.
* **Bounded, always.** A closing brake ramps in and a hard settle backstops it, so a spin can never outlive the configured **Spin Time Limit** — which is also what the show's watchdog is sized from.
* **Self-testing.** A **RUN SELF TEST** button on the Wheel page runs the real solver thousands of times off the UI thread and reports uniformity, per-slice hit rates and how much is decided after the push.
* **Works with pymunk 6 and 7.** Their collision APIs differ; the old build crashed on pymunk 6 the moment a spin started.
* **Graceful fallback.** If pymunk is not installed, or ever throws, the app carries on with a built-in integrator from the same resting angle, and the Wheel page says which one is active.

### 🎬 Advanced Trigger Tester (`test_panel.py`)
A robust video playback and hardware testing environment (ported from `AdvancedVideoControls.cs`):
* **Scrubbable Timeline:** Visually shaded trim windows with active playback playheads.
* **Live Hardware Execution:** "Live Mode" routes triggers directly to physical ESP32 relay banks in real-time.
* **State-Aware Testing:** Scrubbing backwards or forwards instantly re-evaluates the relay states (Motor/Voltage On/Off) to match the exact video timestamp.
* **Resizable Preview:** Drag the divider to grow the picture, with Fit / Fill / Stretch scaling.
* **Variable Playback:** Quick-select playback speeds (0.25x to 4.0x) for precise timing adjustments.

### 🎛 Full Live Control (`show_window.py`)
* **Never interrupts the show:** open settings mid-video, change anything, and playback picks it up immediately.
* **Transport bar** that appears only while a clip is running — restart, seek, skip, stop, mute, volume, scrub.
* **Corner timecode** on a gradient "bookmark" strip that fades toward the middle of the screen so it never boxes off the picture.

### 🧩 Custom PyQt6 Widgets (`widgets.py`)
* **LedBlock:** Glowing UI indicators for real-time relay state feedback (e.g., `Motor: ON`).
* **TriggerTimeline:** A custom clip timeline visualizing `FIRED`, `NEXT`, and `PENDING` states for every hardware trigger.
* **PaletteEditor:** An intuitive UI for adding and managing wheel slice colors.

<img width="2560" height="1440" alt="New Project (4)" src="https://github.com/user-attachments/assets/e8762110-94c7-4c77-a8ce-2ec378f6e516" />

---

## 🏗️ Architecture & Core Components

```text
├── firmware/
│   ├── old/           # Source code and libraries used to make it work for the Unity application
│   └── new/           # Optimized files for the current Python application
├── main.py            # Entry point: theme, wiring, clean shutdown.
├── show_window.py     # Fullscreen kiosk screen: video, wheel overlay, timecode, transport.
├── settings_window.py # Six-page control room (Editor / Game Flow / Wheel / ESP / Show / General).
├── game_engine.py     # Show state machine: questions, countdown, triggers, loops, breaks.
├── wheel_physics.py   # The pymunk machine + the fairness and chaos tests (no Qt).
├── wheel_widget.py    # Wheel rendering, frame timing, and the winner call.
├── test_panel.py      # Video playback, trim editing, and live hardware test mode.
├── question_editor.py # Game flow: questions, answers, effects, sub-questions.
├── widgets.py         # Custom UI elements (LEDs, Timelines, Palette Editors).
├── config.py          # Data models: WheelSettings, HardwareTrigger, VideoScenario.
├── esp_link.py        # Hardware communication bridge for the ESP32 RelayBank.
├── audio_router.py    # Keeps every sound on the playback device in use (headphones!).
├── wheel_audio.py     # Synthesised peg clicks, driven by the solver's collisions.
├── rng.py             # Entropy service (OS CSPRNG).
└── start.bat          # Windows launcher.
```

### Hardware Integration
The system expects an active connection to an ESP32 managing a `RelayBank`. Triggers defined in the video scenario (e.g., `MotorOn`, `VoltageRelayOff`) are dispatched to the hardware, allowing instantaneous physical feedback alongside the on-screen video.

---

## 🚀 Setup & Installation

1. **Prerequisite:** Install **Python 3.10+**.
2. **Run:** Double-click `start.bat`. It checks Python, upgrades `pip`, installs **PyQt6** (required) and **pymunk** (the physics engine — strongly recommended, but the app falls back to a built-in integrator if it will not install), and launches the app.
3. **Connect the board:** press `Esc` → **⚡ ESP** → type the IP shown on the OLED (or press **SCAN NETWORK**) → **CONNECT**.
4. **Add your videos:** **▶ EDITOR** → point each entry at a file, set trims and triggers.

For the microcontroller side see **[ARDUINO_SETUP.md](ARDUINO_SETUP.md)**.

---

## 🎚 Relays — as many as you need

The two hardcoded outputs are gone. The **⚡ ESP** page now has a full relay
manager: add, rename, re-pin, reorder and remove any number of relays. Defaults
are **Relay 1**, **Relay 2** and **Voltage** on safe GPIOs 4, 5 and 6.

* **Every relay owns its test timer.** Testing one no longer cancels another —
  each row has its own hold duration, its own ON / OFF / HOLD buttons, its own
  indicator and its own countdown bar.
* **Duplicate or reserved pins are flagged** live, with the safe GPIO list.
* **Deleting a relay warns you** how many video triggers point at it, and
  prunes it from the test sequence.
* Video triggers are chosen from a dropdown of *relay × ON/OFF*, so they follow
  renames automatically.

### Programmable test sequence
Underneath the relay list is a scripted bench run: set a length (up to three
minutes, with 30 s / 1 min / 3 min presets), then add steps — each step
switches one relay at one moment. Press **RUN SEQUENCE** and the timeline plays
back with a live playhead and progress bar, so you can rehearse a whole cue
without a video. Steps can be re-timed, re-targeted, sorted or cleared.

## 🪟 Layout

* **Detach the preview.** The editor's preview has a **DETACH** button that pops
  it into a real top-level window — drag it to a screen edge for Windows Snap,
  size it freely, or move it to a second monitor. Closing it or pressing
  **RE-ATTACH** puts it back.
* **Controls adapt.** Everything under the preview lives in its own scroll area,
  so however large you make the picture the panel below stays usable — a
  scrollbar appears and the trigger table and timeline compact themselves.
* **Everything is a divider.** The preview/controls split, and the ESP page's
  console split, are draggable. The console now opens at a sensible height
  instead of covering the page.

## 📂 Loading settings from another file

**⚙ GENERAL → Load…** makes the chosen file the app's own settings: it is
written into the `settings.json` next to the app, so every later launch starts
with it. (It used to switch saving over to the loaded file, so the next launch
quietly came back up on the old settings.)

* The first time, it says these are new settings that will replace the current
  ones and asks whether to continue, with **Back up the current settings
  first** ticked. The backup goes to a new file beside the app,
  `settings.backup-<date>-<time>.json`.
* Once a backup file exists it does not ask again: it backs the current
  settings up to a new file on its own every time (so nothing is ever lost),
  loads the new ones and tells you where the backup went.
* A file that cannot be read is refused and nothing changes.
* **Export Copy…** (formerly *Save As…*) writes a copy wherever you like; the
  app keeps using its own `settings.json`.

Backups are listed in `.gitignore`, so they never show up as changes in Git.

## ↩️ Undo, redo and per-page reset

Next to **Save Settings** are **RESET PAGE**, **UNDO** and **REDO**. The undo
buttons name what they will roll back (`UNDO playlist`, `REDO wheel`), and a
burst of typing collapses into one step rather than fifty. **RESET PAGE**
restores just the page you are on — resetting the wheel never touches your
playlist — and is itself undoable. The ESP page keeps your board IP and port
when reset.

## 🎮 Controls

| Key | Action |
|---|---|
| `Space` / `Enter` | Start · Reset |
| `P` | Pause / resume |
| `R` | Restart the clip from its IN point (re-arms every trigger) |
| `N` | Skip video |
| `S` | Stop everything and force relays off |
| `M` | Mute · `↑` `↓` volume |
| `←` `→` | Seek 5 s (relay state recomputed for that moment) |
| `F` | Video fit: fit / fill / stretch |
| `T` | Toggle transport bar · `H` help |
| `D` | Show which sound device is playing (and whether it is automatic or pinned) |
| `Esc` | Settings · `F11` fullscreen |

Kiosk touch: five taps in the top-left corner also opens settings.

---

## 📡 The ESP32 Link

### Wire protocol
Plain-text UDP on port **4222**, identical to Uduino so the Unity project keeps working:

```
SetRelay 26 1<CR><LF>     relay pin + state (1 = ON, firmware drives the pin LOW)
Heartbeat<CR><LF>         keep-alive, every 0.5 s from its own thread
Ping<CR><LF>              status probe (new firmware) — see below
Failsafe 4000<CR><LF>     relays OFF after this many ms of silence (new firmware)
AllOff<CR><LF>            emergency stop (new firmware)
identity<CR><LF>          handshake; board answers "uduinoIdentity <name>"
connected<CR><LF>         sets Uduino::init = true, as Unity does on discovery
```

The new firmware answers `Ping` with its health and the real state of every
relay pin:

```
uduinoPing b=3fa91c07 up=5123456 rst=BROWNOUT fs=2 wd=1 to=4000 rl=38:1,39:0,6:1
           boot id    uptime ms  reset reason  trips wifi drops failsafe  pin:state
```

Older app builds only look for the word `uduinoPing`, so the extra fields are
invisible to them, and Unity never sends `Ping`.

### 🔌 Relays that switched off by themselves

**Symptom:** during a show a relay drops out and comes back a moment later,
while the app keeps showing it ON and nothing says it was ever off — even after
moving the relays to other pins.

**Cause:** the board's failsafe. It switches every relay OFF when it stops
hearing from the PC, which is right if the PC dies. But its window was
**1.5 s**, it only counted `Heartbeat`/`SetRelay`, the ESP32's WiFi power save
held packets back between beacons (an iPhone hotspot makes gaps like that
routine), and the heartbeat was a Qt timer on the GUI thread, so anything that
held the screen for a second — opening a video, a sound-device switch, a big
repaint — silenced it. The board then turned everything off, the app never
knew, and the relays only came back when the slow refresh happened to re-send
them. A pin change could not help, because nothing was wrong with any pin.

**Fix, in three places:**

* **Firmware** — WiFi power save off; the failsafe is **4 s** by default and
  **any** packet counts; the app sets its own value with `Failsafe <ms>`
  (**⚡ ESP → Relay failsafe**, 1–30 s). Every trip, every WiFi drop and every
  reboot is counted and reported with the reset reason, and right after a trip
  the board tells the app on its own the moment the link is back.
* **App** — the heartbeat runs on its **own thread**, so a busy screen cannot
  stop it (it is withheld only if the GUI is frozen for 3 s, so a truly hung
  app still lets the board switch the relays off). A reboot or a trip shows a
  toast on the show screen and a plain-language log line with the cause
  (brownout, crash, watchdog, power loss, network gap), and **every relay is
  re-sent at once**. The real pin states in each `Ping` reply are compared with
  what the show wants, and any relay that disagrees is corrected within about a
  second and logged.
* **Wiring** — if the log says **BROWNOUT**, the board's supply is dipping when
  the relays or the load switch: give the relay board its own 5 V supply, join
  the grounds, and put 470 µF or more across the relay supply.

The **⚡ ESP** page shows a *Board health* line: uptime, last reset reason,
failsafe trips and WiFi drops since boot, and this session's reboots, trips and
relay corrections.

### Connection states
The link is not just "connected or not". Five states, each with its own colour and button:

| State | Meaning | Button |
|---|---|---|
| **OFFLINE** (grey) | Not connected and not trying. | CONNECT |
| **CONNECTING** (amber) | Sending, waiting for the first reply. | CANCEL |
| **RECONNECTING** (orange) | Was connected, replies stopped, still sending and retrying. The socket is rebuilt every 20 s. | DISCONNECT |
| **CONNECTED** (green) | The board is answering. | DISCONNECT |
| **SENDING** (teal) | Verification switched off, commands go out unchecked. | DISCONNECT |

A **RETRY** button rebuilds the socket without touching settings. The same wording appears on the show screen's status bar.

---

## 🐛 Bugs Found & Fixed

Everything below came from reading the actual Uduino sources (`Uduino.cpp`, `Uduino_Wifi.cpp`) and the ESP32-S3 datasheet.

### The board replies to a fixed port
`Custom_Esp32_S3.cpp` sends every reply with `beginPacket(remote, port)` — always to `<PC ip>:4222`, never to the source port of the packet that asked. A client bound to an ephemeral port therefore never hears a reply, no matter how healthy the link is. **SpinSync binds to 4222.**

### Commands need a carriage return
`Uduino.cpp` sets `term='\r'` and discards non-printable characters, so a command is executed **only** when a carriage return arrives — `\n` alone or no terminator means the text is buffered forever and **the relays never move**. Default is now CRLF, and the app warns if you pick a line ending without `\r`.

### GPIO 26 / 27 reboot an ESP32-S3
`DualRelayController.cs` ships with `PinRelay1 = 26`, `PinRelay2 = 27`. On a classic ESP32 those are ordinary pins. On the **S3** they are bonded to the in-package SPI flash (26 = CS1, 27 = HOLD), and on an **N16R8** GPIO 33–37 are octal PSRAM as well. Driving them stops the CPU fetching code and the chip panics.

**Safe GPIOs:** 1–7, 10–18, 21, 38–42, 47, 48 (avoid 8/9 if the OLED uses them).
The app shows a red warning if a reserved pin is selected, and the new firmware **refuses** the pin and prints `BAD PIN 27` on the OLED instead of crashing.

### A 32-byte leak on every identity probe
`Uduino::getPrintedIdentity()` `malloc`s the reply string and never frees it. Probing every 2.5 s leaks ~56 KB/hour — free heap on an S3 is ~200–250 KB, so a long show dies of heap exhaustion. The new firmware adds a **`Ping`** command that answers from a static string, and the app uses `identity` only once to learn the board name.

### A short command could panic the parser
`OnSetRelay` called `charToInt(uduino.next())` twice with no null check. Any truncated datagram makes `next()` return `NULL` and the dereference is an instant `LoadProhibited` panic. Both arguments are validated now.

### Relays switched off mid-show without the app knowing
See **🔌 Relays that switched off by themselves** above: a 1.5 s failsafe fed only by `Heartbeat`, WiFi power save, and a heartbeat on the GUI thread. Fixed in the firmware (4 s, any packet counts, power save off, every trip/reboot reported) and in the app (heartbeat thread, immediate re-sync, pin-state reconciliation).

### Replies were never read
The receive thread stripped each datagram's `\r\n`, and the line reassembler only completes a line on a line ending — so every reply except `identity` (special-cased) sat in the buffer and was never parsed. Datagrams now keep their line endings.

### Commands without a carriage return
Uduino only runs a command on `\r`, so a datagram ending in `\n` (or nothing) sat in the buffer and corrupted the next command. One datagram is one command, so the firmware now terminates an unterminated datagram itself.

### One packet per loop
`parsePacket()` was called once per `update()`, so the board consumed at most one datagram per `loop()` — while the OLED refresh blocked that loop ~90 ms in every 250 ms. Roughly a third of the time the board was deaf, and the small lwIP queue discarded the overflow. Simulated over ten minutes, ~4 % of probes are lost on a *healthy* link; a four-second watchdog turned that into eight false disconnects per ten minutes. The new firmware drains every queued packet, only redraws the OLED when the text changes and bounds every I2C transfer to 20 ms, so a display disturbed by relay noise cannot stall the network loop.

### ⚠️ The brownout trick does not work on the S3
An earlier revision of this firmware called `WRITE_PERI_REG(RTC_CNTL_BROWN_OUT_REG, 0)` to disable the brownout detector. That is a classic **ESP32** trick; on the **ESP32-S3** it misconfigures the detector instead, which fires immediately and produces an endless

```
rst:0x3 (RTC_SW_SYS_RST) ... E BOD: Brownout detector was triggered
```

boot loop. **It has been removed.** If you see genuine brownouts when relays switch, fix the power rather than the detector: give the relay board its own supply, share grounds, and add a bulk capacitor (470 µF+) across the relay module's supply. The new firmware reports a brownout reset by name (`rst=BROWNOUT`), on the OLED and in the app, so you know when this is the problem. WiFi power save is now **off** (`WIFI_POWER_SAVE false`): it saved a few mA but held packets back long enough to trip the relay failsafe.

---

## 🎲 Randomness — and how to check it yourself

### Upgrading from an older settings.json

The physics numbers changed units, not just values — a "speed" of 1600 meant nothing in particular under the old model and means four and a half turns a second under this one. Rescaling would be guesswork, so on first load the **physics block is reset to the new physical defaults** and everything you actually chose — colours, odds, trims, triggers, relays — is kept untouched. The keys of the removed *Draw* mode (`outcome_mode`, `draw_*`) and the removed repeatable RNG (`entropy: "fast"`) are ignored and dropped on the next save. A `physics_version` marker means it happens exactly once.

### Where the entropy comes from

`rng.py` draws from `random.SystemRandom`, which reads `os.urandom()` — the OS cryptographic pool (BCryptGenRandom on Windows, `getrandom()` on Linux), continuously re-seeded from hardware entropy. There is no seed to recover and no sequence to extrapolate. It is the same generator `secrets` uses for passwords.

Every physical constant of a spin comes from there. The bearing-noise process needs a number every substep — thousands per spin — so it uses `spin_stream()`: 32 bytes (256 bits) of real entropy seeding a throwaway fast generator that is discarded when the wheel stops. That is the construction a stream cipher uses. Seed cryptographically, expand quickly, never reuse.

### Why the old wheel was not actually random

It looked random, but only two of its four "randomised" parameters ever reached the result:

> The motor accelerated at 200000/60 = 3333 °/s² and needed at most **0.6 s** to reach its target speed — but the motor phase ran for **1.5–4.0 s**. The launch kick and the motor duration were washed out before the coast began. **Every single spin entered the coast with `ω == target_speed` exactly.**

What was left was a smooth closed-form curve of two numbers. Nudge one by a millionth and the wheel landed a millionth of a degree away. That is shuffled, not unguessable.

### Measured on the shipping defaults

900 spins of the real solver for each test, on a 50/35/15/5/60/20 wheel:

| | Result |
|---|---|
| Landing angle, 36 sectors | χ² = 39.2, df 35, **p = 0.29** → uniform |
| Per-slice hit rate vs slice size | χ² = 5.93, df 5, **p = 0.31** → each slice wins in proportion to its width |
| Spin-to-spin correlation | **−0.006** — where the last one stopped tells you nothing about the next |
| Same answer as the previous spin | exactly the rate the slice sizes predict (50/50 → 0.49–0.50) |
| Peg strikes per spin | ~580 (measured before the stronger push: ~330) |
| Spin duration | about 17 s, longest seen 24.4 s (hard limit 45 s) |
| Flapper at rest | in or near a gap (median 2° off vertical) |
| Solver failures | 0 |

Press **RUN SELF TEST** on the **◎ WHEEL** page to reproduce all of it on your own machine with your own settings.

### How much is decided after the push?

The self test re-runs the identical wheel and push with a fresh draw of bearing
noise: it stops **~40°** away on average (90° would mean completely unrelated).
On top of that every push is new — speed ±220 deg/s, push time, direction,
friction — which on its own spreads the stop over several whole turns. That is
what the spin-to-spin correlation above measures.

Earlier versions of this README claimed the solver amplifies a change of one
part in a million million into several degrees. Measured honestly, that is not
true of this wheel (the peg gaps absorb tiny differences), and it does not need
to be: the push itself is drawn fresh from the OS cryptographic pool every spin.

### Why the peg ring is moved mid-spin

A flapper strong enough to hold the wheel quantises the resting angle to the gaps between pegs. On a real wheel, where the pegs are bolted in fixed positions relative to the artwork, that quantisation lands on the same slice edges every time and quietly distorts the odds — a thin slice can be favoured or starved depending on where its edges fall among the pegs. So once per spin, while the wheel is turning at full speed and the flapper is touching nothing, the whole ring moves to a new random phase. At two turns a second under motion blur a shift of a few degrees in a ring of identical, evenly spaced pins is invisible, and the move is only made when no peg of the old or the new ring is near the arm, so it never nudges anything. The renderer follows the solver's ring exactly.

---

## 🛠️ Development & Extending

Since the core logic is ported from C#/Unity, Unity developers will find familiar paradigms here, especially regarding the `Rigidbody2D` torque approximations (`UNITY_TORQUE_DIVISOR = 60.0`). Extend the `ACTION_COLORS` dictionary in `widgets.py` to wire up additional relays (pneumatics, LEDs, secondary motors).

Configuration lives in a single readable `settings.json`. Old config files are migrated automatically on load.

---

## 🎯 Chances behave like the Unity inspector

Type a chance and the others rescale so the set adds up to 100 — enter 2 % on
the first of two options and the second becomes 98 %. With more than two the
remainder is shared in proportion, so their relative odds survive: 20 / 30 / 60
with the first set to 20 % becomes 20 / 26.67 / 53.33.

Beside every number is the **effective odds** the wheel will really use
(`→ 26.7%`), because raw weights of 3 : 1 : 1 : 1 mean 50 / 16.7 / 16.7 / 16.7
whether or not they add to 100. Untick **Auto-balance to 100%** to enter raw
weights instead; the arrow keeps telling the truth. **Normalise now** rewrites
every chance as its real percentage.

## ⏱ Times are timecodes

Trigger and sequence times are entered as **mm:ss** or **hh:mm:ss**, not raw
seconds. `1:03`, `01:03`, `1:02:03`, `1:02:03.5` and plain `63` all work, and
the field reformats itself when you leave it. Up and Down nudge by a second,
Shift for a tenth. Hours only appear once a time passes an hour.

## 🔁 Relay commands are self-healing

UDP guarantees nothing, and this board drops packets while its OLED blocks the
loop — measured at roughly 4 % on a healthy link. Sending a state change once
and assuming it landed is how a relay ends up **ON in the app and OFF on the
bench, with the board never even trying**.

Every change is now sent, then **repeated three times** at 200 ms spacing, and
the complete relay state is **re-asserted on a slow rotation** (one relay every
1.5 s, at the lowest priority so it never delays a real change or the
heartbeat). `SetRelay` is idempotent, so repeating it costs nothing. If the
link drops, the record of what the board knows is cleared, so reconnecting
re-states everything.

With the new firmware the app no longer has to assume: every `Ping` reply
(once a second) carries the real state of each relay pin, and a relay that
disagrees with the show is corrected at the highest priority and logged
(`Relay 1 (GPIO 38) was OFF on the board but should be ON — corrected`).

Simulated over 3000 runs of "press ON, leave it for two minutes" at 4 % loss:

| | relay stuck wrong | average time wrong |
|---|---|---|
| Send once | **3.7 % of the time, permanently** | 4.36 s |
| Confirm + refresh | 0 % over 5 s | 0.008 s |

Cost: about 1.6 extra packets per second, against a heartbeat that already
sends 2 per second.

## 🎡 The wheel keeps its own time

Windows throttles timers for windows that are not in front. The wheel added a
clamped delta each tick, so a six-second spin stretched to thirty or sixty
seconds of wall clock when the show window lost focus — it looked frozen on
SPINNING and then "caught up". It now advances by **real elapsed time in fixed
sub-steps**, so a spin takes the same time whether or not the window has focus.

There is also a **spin watchdog**: if the wheel has not reported a winner well
after the longest possible spin, the engine draws one itself using the real
weights and carries on. A stuck wheel can no longer hang the show, and the
rescued pick is still fair — 40,000 rescued draws on a 3:1:1:1 wheel gave
49.9 / 16.5 / 16.9 / 16.7 %.

## 🛡 The show does not stop

A video failing to open used to end the run. It no longer can. Every failure
walks a recovery ladder instead:

1. **Retry the clip up to three times**, with growing patience (8 s, 12 s, 16 s).
   Each retry clears and re-sets the source, and the third also pokes the
   decoder with a play/pause, which shakes loose a backend that stalled on the
   file it had just finished playing.
2. **Fall back to another playlist entry** that has a real file, and say so in
   the log.
3. **Run the cue without a picture.** The screen shows `NO PICTURE — CUE
   RUNNING`, but the triggers still fire at their timestamps on a wall clock,
   and the countdown, loops and breaks all behave normally. Pause still works.

A missing file no longer aborts either — it looks for the next playable entry
first. There is also a **stall watchdog**: if playback claims to be running but
the position stops advancing for 2.5 s, it nudges the player, then seeks, and
if it still will not move it hands the remainder of the cue to the wall clock.

The hardware is the point of the show, so it keeps firing even when the picture
cannot.

An unexpected Python error inside a button handler or timer no longer ends the
show either. PyQt6 normally answers one by aborting the whole process; the app
now writes it to `errors.log` beside `settings.json`, reports it in the settings
status line, and keeps running.

## ⏱ Triggers land on the frame

* **Per-relay lead time.** Real actuators are late: a fog machine heats, a
  valve opens, a motor spins up. Each relay on the **⚡ ESP** page has a
  **LEAD** time (ms); every trigger for that relay goes out that much *before*
  its timestamp, so the effect lands on the frame instead of after it. Seeking,
  skipping, the picture-less cue and the Trigger Tester all use the same
  lead-adjusted time, and the tester's table shows the lead next to each
  trigger.
* **10 ms precise trigger clock** with decoder-position interpolation.
  `QMediaPlayer.position()` advances in steps, and the old 33 ms coarse timer
  (really 31–47 ms on Windows) let a trigger go out most of a video frame late,
  by a different amount every run. Between position steps the clock is now
  extrapolated at the playback rate (never more than 120 ms, so a frozen decoder
  still looks frozen to the stall detector).
* **Straight to the board.** A fired trigger is pushed to the relay bank
  immediately instead of waiting for its next 40 ms poll.
* **Pausing releases the relays** (🎛 SHOW, on by default): a paused clip no
  longer leaves fans, motors or lights running on a frozen frame. The cue's
  state is kept, and comes back the instant you resume.

## 🐛 Fixed in the realism & reliability pass

| Problem | What happened | Now |
|---|---|---|
| Headphones ignored | Audio bound to the default device at launch; restart needed | Follows the device live (see top) |
| Same clip twice stalled | Qt ignores `setSource()` with the URL it already has, so a repeat sat on GET READY for its full 8 s timeout | Re-uses the open clip at once |
| Zero chances rewritten | A question whose answers were all 0 had them saved back as 100 | Equal for that spin only; config untouched |
| Watchdog fired on a still wheel | Sized without the *Hold Before Result* time; with a long hold it rescued a wheel that was sitting on its answer | Includes the hold |
| Break ran long, showed "0" | Counted down by summing timer ticks (stretched in the background) and rounded | Monotonic deadline, rounded up |
| Pause at 2× jumped the cue | Picture-less clock ignored the rate while paused and after a stall hand-over | One anchored clock for every pause, seek and rate change |
| Loop count 0 | Counter went negative, status read "1 of 0" | At least one play |
| Duplicate question | `list.index()` matched an equal copy and sent the flow back | Matched by identity |
| Lost wheel result | A rebuild held during a failed spin swallowed the result | Exactly one result, always |
| Tester left relays on | A clip running off its real end missed the OUT check | `EndOfMedia` handled like trim OUT |
| Tester ignored volume changes | Volume/mute were read once | Follows the show live |
| Speed box stale | Stayed at 2.00× after the engine reset to 1× | Synced from the engine |
| Bench sequence drifted | Summed clamped ticks; steps typed out of order fired out of order | Monotonic start, time order |
| Hand holds stretched | Same clamped-tick counting | Deadlines |
| Heartbeat could exceed the firmware timeout | Up to 5 s allowed against a 1.5 s board watchdog | Capped at 1.2 s, in the UI and when loading |
| Corrupt settings wiped | A bad `settings.json` was replaced by defaults | Kept and backed up; Settings → Load refuses to apply an unreadable file |
| Fragile config values | A text or NaN in a number field crashed the load | Each value validated and clamped on its own |

## 🐞 Fixed: the trigger dropdown lied

Every trigger row displayed *Relay 1 — ON* regardless of what was stored, while
the Trigger Tester and the hardware used the correct relay. Nothing was hidden
and nothing was silently changed: the rows were built with a Python tuple as the
combo box's item data, and `QComboBox.findData()` cannot match a tuple through
QVariant. It returned -1 every time, `setCurrentIndex(max(0, -1))` fell back to
row 0, and the first entry was shown. The keys are plain strings now
(`r3:1`), so the dropdown shows what is actually stored. A trigger pointing at a
deleted relay shows `(missing relay r4)` instead of silently reading as
something else.

## 📐 Adaptive layout

Every panel now shrinks instead of running off the edge:

* **Tables use resize modes.** Trigger and sequence tables stretch the relay
  column and hold the rest to what they need. A stale line was setting the
  State column to 40 px right after setting it to 96, which is why it only ever
  showed `O` instead of `ON` / `OFF`.
* **Text fields yield first.** Answer labels and effect dropdowns have an
  *Ignored* width policy, so the controls to their right stay on screen rather
  than being pushed past the window edge.
* **Every page scrolls.** Editor, Game Flow, Wheel, ESP, Show and General are
  all inside scroll areas with scrollbars on demand, so nothing is unreachable
  at any window size.
* **Nothing sits flush against a frame.** The flow editor had zero margins,
  which is why *ADD ANSWER* and the answers header touched the panel border.

Minimum window width is now roughly **546 px**, down from the 2081 px that
Windows complained about on a 1786 px screen.

`python3 ui_audit.py` re-runs this audit: it lists widgets that still cannot
shrink, tables without resize policies, and which modules have scroll areas.

## 🧪 verify.py

`python3 verify.py` statically checks the whole codebase without needing a
display or PyQt installed. It catches the failures that otherwise only appear
on launch:

* `self._something` referenced but never defined
* `pyqtSignal(...)` emitted with the wrong number of arguments
* attribute access on a project class that has no such member

It exists because an edit once removed six `EspTab` methods at once and the app
died on startup with `AttributeError: '_ip_edited'`. Deleting that method again
makes `verify.py` report it immediately.

## 🔧 Troubleshooting

| Symptom | Cause |
|---|---|
| Status stuck on CONNECTING | Different networks, Windows Firewall blocking inbound UDP, or something else holding port 4222. |
| Board reacts but app says disconnected | Normal probe loss — raise *Call it lost after* on the ESP page. |
| Board resets when a command arrives | Relay pin is a reserved GPIO (26/27 on an S3). Check the red pin warning. |
| Board resets after hours of running | Old firmware's identity leak — flash `firmware/new/`. |
| Relays never move | Line ending without a carriage return, or wrong pins. |
| Boot loop with `E BOD` | A brownout register write (removed), or genuinely insufficient power. |
| Black video | Prefer H.264 MP4 and run `pip install -U PyQt6`; the FFmpeg backend arrived in Qt 6.5. |
| Sound stays on the speakers when headphones connect | The output is pinned: **🎛 SHOW → SOUND OUTPUT → Automatic**. Press `D` on the show screen to see the device in use. |
| No peg clicks | **◎ WHEEL → LOOK & SOUND → Peg clicks**, its volume slider, and the show's mute. |
| An effect fires late on the bench | Measure the actuator's delay and enter it as the relay's **LEAD** time on the ⚡ ESP page. |
| `[Error] ... the show keeps running` | A bug was caught instead of crashing the show; the traceback is in `errors.log` next to `settings.json`. |
