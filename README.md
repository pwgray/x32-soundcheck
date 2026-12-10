# x32-soundcheck (prototype)

Setup check and undo for the church's Behringer X32, built from the
*Autonomous X32 Setup & Soundcheck Spec*. This is **Phase 0, 1 and 2**:

* **Phase 0:** connects to the X32 over OSC (UDP 10023), keeps the link alive
  (`/xremote`), reads the input meters, saves a snapshot and restores it.
* **Phase 1:** one button runs a setup check: snapshot → (optional) load the
  Sunday scene → mute mains and stream → check every input for signal with
  plain-language prompts → compare phantom, names and patching with a saved
  "known good" → a few yes/no questions → unmute → **green or red** page with a
  fix list. **Undo** puts back everything the check changed; **STOP** reloads
  the Sunday scene.

* **Phase 2:** auto gain (each mic trimmed toward a target level on the X32
  meter, at most 10 dB from the saved gain) and a loudness check (room level
  in dBA from a measurement mic, stream loudness in LUFS / true peak from the
  X32 USB card, main and stream faders nudged at most 3 dB). See
  [Phase 2](#phase-2-auto-gain-and-loudness) below. Phase 2 is **tested only
  against the fake board and a simulated room**.

Not in this version: room EQ, ring-out, in-service alerts (Phases 3-5).

## Safety rules built into the code

* It never saves anything on the board. Any `/save`, `/delete`, `/copy` or
  `/rename` command is refused inside the program (see `x32check/mixer.py`).
  It only *recalls* a scene, and only if you set `sunday_scene`.
* It saves a snapshot before it changes anything (`snapshots/`), and Undo
  writes back only the settings that differ from that snapshot.
* Mains (and the stream, once configured) are muted during the check and put
  back the way the scene had them at the end, or if the check is stopped.
* The board never depends on the laptop. Close the program at any time and
  the X32 keeps running as it is.
* The setup check (Phase 1) only writes main/stream mute (and back), a scene
  recall if configured, and Undo/restore of a snapshot.
* Phase 2 writes go through one guard (`x32check/limits.py`) that refuses
  anything not on the job's list or outside its limit: preamp gain within
  10 dB of the saved value, main/stream bus fader within 3 dB of where the run
  found it. `config.toml` can tighten these, never loosen them.

## What you need

* The booth laptop, wired to the X32's network port (or the same switch).
* **Python 3.11 or newer** from <https://www.python.org/downloads/>. On
  Windows tick **"Add python.exe to PATH"** in the installer. Nothing else to
  install: the program uses only Python's standard library.
* The X32's IP address: on the board, **Setup → Network**. Give the board a
  fixed IP if it isn't already.

## First-time setup (about 15 minutes, Paul)

1. Get the code onto the booth laptop (`git clone` the repo, or download the
   ZIP from GitHub and unzip it, e.g. to `Documents\x32-soundcheck`).
2. Copy `config.example.toml` to `config.toml` and edit it in Notepad:
   * `[mixer] ip` = the board's IP.
   * `[stream]` = which bus or matrix feeds the stream (e.g. `type = "bus"`,
     `number = 12`). Until you set this, the stream is **not** muted during
     checks, and the result page says so.
   * One `[[input]]` block for each channel used on Sunday. Channels 33-40
     are Aux In 1-8.
   * `sunday_scene` only if you want the check to load your base scene first.
     Use the number shown on the board.
3. Open a Command Prompt in that folder (in Explorer, type `cmd` in the
   address bar and press Enter) and run:

   ```
   py -m x32check probe
   ```

   You should see the board's name and firmware, `Meter values received: 70`,
   and a table of your inputs. Talk into a mic and run it again: its meter
   number should rise. **Write down the firmware version** (spec open question).
   If it can't connect, the message lists what to check. Windows may ask
   whether Python can use the network: allow **Private networks**.
4. With the board set up the way it should be on a Sunday, save the reference:

   ```
   py -m x32check save-known-good
   ```

   This writes `known_good.json`: each listed channel's name, input source,
   48V and preamp gain. Run it again whenever you change the patch on purpose.

## Running the check (volunteer)

Double-click **`run-check.bat`** (or run `py -m x32check check`). A browser
page opens at <http://localhost:8032>. Press **Start setup check** and follow
the prompts. A tablet on the same network can open
`http://<laptop-ip>:8032` instead.

* Each input shows a prompt ("Turn on the pastor's beltpack...") and a live
  meter. It passes as soon as it hears signal; after 20 s it is flagged.
  **Skip** marks an input as not used today.
* At the end: **green** = ready for soundcheck, **red** = a list of what to fix.
* **Undo** puts every setting the check touched back how it was.
* **STOP** stops the check and reloads the Sunday scene (or, with no scene
  set, unmutes mains/stream back to how they were).

Every run leaves a report in `reports/`, a snapshot in `snapshots/` and a log
in `logs/`.

## Other commands

```
py -m x32check snapshot                 save the board's current settings
py -m x32check restore snapshots\FILE   put the board back to a snapshot (asks first)
py -m x32check mock --dead 3            fake X32 on this computer (channel 3 silent)
py -m x32check --ip 127.0.0.1 check     run the check against the fake board
py -m unittest -v                       run the tests (no board needed)
```

To practise at home: run `py -m x32check mock --dead 3` in one window and
`py -m x32check --ip 127.0.0.1 check` in another. The fake board gives every
channel signal except the ones after `--dead`.

For a fuller simulation, Patrick-Gilles Maillot's X32 emulator
(<https://sites.google.com/site/patrickmaillot/x32>) also works: start it and
point `--ip` at it.

## Weekend test plan (Saturday at the board)

1. `py -m x32check probe`: board info, 70 meter values, meters move when you
   talk. Note the firmware.
2. `py -m x32check snapshot`, change a fader and a 48V on a **spare**
   channel listed in the config, then `restore` that snapshot: both come back.
   (This is the Phase 0 gate.)
3. `save-known-good`, then run the check with everything on: it should be green.
4. Stage a fault (turn one wireless pack off) and run it again: it should be
   red and name that mic (the Phase 1 gate). Try Undo and STOP.
5. Hand it to a volunteer with no help and watch where they get stuck.

## Things to confirm on the real board

These come from the unofficial X32 OSC protocol and were tested only against
the fake board. `probe` shows whether they work on yours:

* **Meters:** `/meters/0` gives 70 values: 32 channels, 8 aux in, 8 FX
  returns, 16 buses, 6 matrices. If the numbers don't move with signal, tell
  Claude what `probe` shows.
* **Preamp lookup:** the program asks the board which preamp feeds each channel
  (`/-ha/NN/index`), so it works with stage boxes on AES50. If `probe` shows
  `nan` gain for a mic channel, that lookup failed.
* **Aux In source path** (`/auxin/NN/config/source`): if it can't be read, it's
  listed under "Could not read" and simply not compared.

## Phase 2: auto gain and loudness

Open **`http://<pi-or-laptop>:8032/soundcheck`** (or the Gain / Loudness links
at the top of the setup page). Run the setup check first, then Gain, then
Loudness. Each has its own Undo and STOP.

### Auto gain (every Sunday)

* Mains and stream are muted while it runs (stage monitors stay live, and
  gain changes reach them, so keep wedge levels sensible).
* One prompt per input: *"Speak or sing into Pastor lav as loud as you will
  during the service."* It measures 8 s of real signal on the X32 channel
  meter, then moves the preamp in 1 dB steps toward an average of
  **-18 dBFS**, without letting peaks go above **-6 dBFS**, then listens 4 s
  more to confirm.
* Limit: at most **10 dB** from the gain in `known_good.json` (or from the
  starting gain if there is none). If it needs more, it stops at the limit and
  says to check the source (receiver level, mic position).
* Inputs within 2 dB of the target are left alone. Aux In and other inputs
  with no X32 preamp get a recommendation only ("turn the source up 6 dB").
  Wireless: set the receiver's level first; the script only trims the X32.
* `autogain = false` on an `[[input]]` keeps it out; `gain_target` sets a
  different target for one input.
* Every run adds rows to `history/gain.csv` (before, after, saved value), so
  the spec's gate ("within 3 dB of what Paul would set, two weeks running")
  can be checked against Paul's own settings.

### Loudness check (when someone presses Start; it is loud)

It never starts on its own: the code refuses to start it unless a person
pressed Start, and then asks them to confirm the room is warned. It asks
whether the stream is off-air; if not, the stream bus stays muted and stream
loudness is skipped.

1. Mutes every listed input, sends only the **test channel** to the mains
   (and to the stream bus), with its other bus sends off so nothing goes to
   the monitors.
2. Measures room background noise.
3. Pink noise at -20 dBFS, test channel fader ramped up from -30 dB in 3 dB
   steps. If the room passes the **95 dBA ceiling** at any point it mutes the
   test channel at once and stops. The pink-noise reading is logged; if it is
   more than 3 dB away from last time, it warns (a speaker, amp or main level
   changed).
4. A speech clip (your WAV, or built-in speech-like noise). Room level in dBA
   and stream loudness in LUFS / dBTP. These are corrected to mean "a speech
   mic set by auto gain, fader at 0 dB", using the test channel's own meter.
5. Moves the **main fader** toward the middle of **75-80 dBA** and the
   **stream bus fader** toward **-16 LUFS** (never letting true peak go above
   -1 dBTP), each **at most 3 dB**, then plays the speech again to confirm.
6. Optional music clip: measured against 85-90 dBA, report only.
7. Puts every mute and the test channel back. The main and stream fader
   moves stay live but are **not saved in the scene**: save the scene by hand
   to keep them (the script never saves).

Every run adds a row to `history/loudness.csv`.

### What Phase 2 needs (Pi setup)

* The Pi (or any Linux box) with `alsa-utils` (`arecord`, `aplay`); it is on
  Raspberry Pi OS already. Audio does not work on Windows; auto gain does
  (it only uses the X32 meters).
* **Measurement mic**: Dayton iMM-6C on the Pi's USB (or an ECM8000 through
  the Scarlett 2i2). `python3 -m x32check audio-devices` lists names for
  `[audio] mic_device`.
* **Test channel**: a cable from the mic's (or 2i2's) line out to a spare
  X32 line input. Put its number in `[loudness] test_channel` and the output
  device in `[audio] play_device`.
* **Stream capture**: on the X32, *Routing > Card Output*, put the stream bus
  on two USB channels (default 31/32), plug the X32's USB into the Pi, and set
  `[loudness] usb_device`. Or set `stream_source = "meters"` for a rough
  estimate with no changes.
* **One-time calibration** with a handheld SPL meter (A-weighting, slow):
  `python3 -m x32check calibrate-mic`. It plays pink noise, you bring the test
  channel up by hand until the meter reads 80-85 dBA, press Enter, type the
  reading. This command changes nothing on the board. Saved in
  `mic_calibration.json`; redo it if the mic or its position changes.
* `python3 -m x32check audio-test` records 3 s and prints the mic's dBA and
  the stream bus LUFS: a quick check that the cabling and routing are right.

### Try it at home (any computer, no board, no mic)

```
py -m x32check demo
```

Starts a fake X32, a simulated room and the web page together. Run the setup
check, then Gain, then Loudness. Files go to `demo-data/`.

### Phase 2 things to confirm on the real board

Tested only against the fake board. In addition to the Phase 1 list below:

* **Channel meters are pre-fader.** Auto gain assumes the `/meters/0` channel
  values show the level after the preamp and before the fader. Check: talk
  into a mic and run `probe` twice, once with its fader down. The meter number
  should not change. If it does, tell Claude.
* **Bus meter positions** (`/meters/0` index 48-63 for buses, 64-69 for
  matrices) are only used by `stream_source = "meters"`.
* **Send paths** `/ch/NN/mix/MM/on` and `/ch/NN/mix/MM/level` (the test
  channel's bus sends). If the loudness check reports no stream audio, this is
  the first thing to check.
* The X32 USB card's ALSA name and format (`S32_LE` assumed) on the Pi.

## Files

```
config.example.toml   template for config.toml (inputs, stream, thresholds)
run-check.bat         double-click launcher for Windows
x32check/osc.py       tiny OSC encoder/decoder
x32check/mixer.py     X32 connection, keepalive, meters, save-blocking guard
x32check/snapshot.py  snapshot / restore / known-good
x32check/checks.py    the Phase 1 setup check
x32check/phase2.py    Phase 2 base (guarded writes, history) and auto gain
x32check/loudness.py  Phase 2 loudness check
x32check/limits.py    hard limits every Phase 2 write passes through
x32check/dsp.py       A-weighting, LUFS, true peak, pink noise (stdlib only)
x32check/audio.py     measurement mic / USB capture / playback via ALSA, calibration
x32check/web.py       local web server; page.html (setup), soundcheck.html (gain, loudness)
x32check/mock.py      fake X32 and simulated room (MockAudio) for testing
tests/                unit and end-to-end tests against the fake board
```
