# x32-soundcheck (prototype)

Setup check and undo for the church's Behringer X32, built from the
*Autonomous X32 Setup & Soundcheck Spec*. This is **Phase 0 + Phase 1**:

* **Phase 0:** connects to the X32 over OSC (UDP 10023), keeps the link alive
  (`/xremote`), reads the input meters, saves a snapshot and restores it.
* **Phase 1:** one button runs a setup check: snapshot → (optional) load the
  Sunday scene → mute mains and stream → check every input for signal with
  plain-language prompts → compare phantom, names and patching with a saved
  "known good" → a few yes/no questions → unmute → **green or red** page with a
  fix list. **Undo** puts back everything the check changed; **STOP** reloads
  the Sunday scene.

Not in this version: auto gain, loudness, room EQ, ring-out, in-service alerts
(Phases 2-5).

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
* The only things it writes are: main/stream mute (and back), a scene recall
  if configured, and Undo/restore of a snapshot. Gain, EQ and faders are only
  read.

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

## Files

```
config.example.toml   template for config.toml (inputs, stream, thresholds)
run-check.bat         double-click launcher for Windows
x32check/osc.py       tiny OSC encoder/decoder
x32check/mixer.py     X32 connection, keepalive, meters, save-blocking guard
x32check/snapshot.py  snapshot / restore / known-good
x32check/checks.py    the Phase 1 setup check
x32check/web.py       local web server; page.html is the volunteer page
x32check/mock.py      fake X32 for testing
tests/                unit and end-to-end tests against the fake board
```
