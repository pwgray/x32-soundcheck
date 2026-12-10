"""Phase 2 tests: DSP maths, limits, auto gain and loudness against the fake board and room."""
import csv
import json
import math
import tempfile
import threading
import time
import unittest
from pathlib import Path

from x32check import dsp, snapshot as snapmod
from x32check.audio import Calibration, calibrate
from x32check.config import ConfigError, from_dict
from x32check.limits import GuardedWriter, LimitExceeded
from x32check.loudness import LoudnessCheck
from x32check.mixer import X32
from x32check.mock import MockAudio, MockX32
from x32check.phase2 import AutoGain, power_avg_db
from x32check.units import db_to_fader, db_to_headamp_gain, fader_to_db, headamp_gain_to_db

RATE = 16000
TEST_CH = 24
STREAM_BUS = 12


def make_cfg(port, **over):
    raw = {
        "mixer": {"ip": "127.0.0.1", "port": port},
        "stream": {"type": "bus", "number": STREAM_BUS},
        "checks": {"listen_seconds": 3, "confirm": []},
        "gain": {"listen_seconds": 1.2, "verify_seconds": 0.8},
        "audio": {"rate": RATE},
        "loudness": {"test_channel": TEST_CH, "measure_seconds": 3},
        "input": [
            {"ch": 1, "name": "Pastor lav", "kind": "wireless"},
            {"ch": 2, "name": "Pulpit", "kind": "wired"},
            {"ch": 3, "name": "Vocal", "kind": "wired"},
            {"ch": 33, "name": "Playback", "kind": "playback", "required": False},
        ],
    }
    for k, v in over.items():
        raw.setdefault(k, {}).update(v) if isinstance(v, dict) else raw.__setitem__(k, v)
    return from_dict(raw)


class DspTests(unittest.TestCase):
    def test_a_weighting_reference_points(self):
        a = dsp.a_weighting(48000)
        self.assertAlmostEqual(dsp.response_db(a, 1000, 48000), 0.0, delta=0.05)
        self.assertAlmostEqual(dsp.response_db(a, 100, 48000), -19.1, delta=0.3)
        self.assertAlmostEqual(dsp.response_db(a, 31.5, 48000), -39.4, delta=0.5)
        self.assertAlmostEqual(dsp.response_db(a, 4000, 48000), 1.0, delta=0.5)
        self.assertAlmostEqual(dsp.response_db(a, 10000, 48000), -2.5, delta=1.0)

    def test_k_weighting_matches_bs1770_at_48k(self):
        (b, a), (b2, a2) = dsp.k_weighting(48000)
        for got, want in zip(b + a[1:], (1.53512485958697, -2.69169618940638, 1.19839281085285,
                                          -1.69065929318241, 0.73248077421585)):
            self.assertAlmostEqual(got, want, places=8)
        self.assertAlmostEqual(a2[1], -1.99004745483398, places=8)
        self.assertAlmostEqual(a2[2], 0.99007225036621, places=8)

    def test_lufs_of_reference_sine(self):
        # EBU Tech 3341 style: 1 kHz sine, -23 dBFS in both channels reads -23 LUFS.
        r = 48000
        x = [10 ** (-23 / 20) * math.sin(2 * math.pi * 997 * i / r) for i in range(r * 4)]
        self.assertAlmostEqual(dsp.integrated_loudness([x, x], r), -23.0, delta=0.1)
        # Silence gated out.
        self.assertLess(dsp.integrated_loudness([[0.0] * r, [0.0] * r], r), -100)

    def test_lufs_gating_ignores_silence(self):
        r = 16000
        tone = [0.1 * math.sin(2 * math.pi * 997 * i / r) for i in range(r * 3)]
        with_gap = tone + [0.0] * (r * 3)
        self.assertAlmostEqual(dsp.integrated_loudness([with_gap], r), dsp.integrated_loudness([tone], r), delta=0.3)

    def test_true_peak_finds_intersample_peak(self):
        # fs/4 sine at 45 degrees: samples are at 0.707 of the real peak (+3 dB hidden).
        x = [0.5 * math.sin(math.pi / 2 * i + math.pi / 4) for i in range(4800)]
        self.assertAlmostEqual(dsp.db(max(abs(v) for v in x)), -9.03, delta=0.05)
        self.assertAlmostEqual(dsp.true_peak_dbtp([x]), -6.02, delta=0.2)

    def test_signals_and_wav(self):
        p = dsp.pink_noise(2, RATE, -20, seed=1)
        self.assertAlmostEqual(dsp.rms_dbfs(p), -20.0, places=3)
        s = dsp.speech_like(2, RATE, -18, seed=1)
        self.assertAlmostEqual(dsp.rms_dbfs(s), -18.0, places=3)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "x.wav"
            dsp.write_wav(path, p, RATE)
            back, sr = dsp.read_wav(path)
            self.assertEqual(sr, RATE)
            self.assertAlmostEqual(dsp.rms_dbfs(back), -20.0, delta=0.05)
            up, sr2 = dsp.read_wav(path, 48000)
            self.assertEqual(sr2, 48000)
            self.assertAlmostEqual(len(up), len(p) * 3, delta=3)

    def test_calibration_offset(self):
        cal = calibrate(-40.0, 82.0)
        self.assertEqual(cal.offset_db, 122.0)
        with tempfile.TemporaryDirectory() as d:
            cal.save(Path(d) / "c.json")
            self.assertEqual(Calibration.load(Path(d) / "c.json").offset_db, 122.0)
            self.assertIsNone(Calibration.load(Path(d) / "missing.json"))

    def test_units_roundtrip(self):
        for d in (-50, -20, -5, 0, 5):
            self.assertAlmostEqual(fader_to_db(db_to_fader(d)), d, places=6)
        self.assertAlmostEqual(headamp_gain_to_db(db_to_headamp_gain(30)), 30, places=6)
        self.assertAlmostEqual(power_avg_db([-20, -20]), -20)


class ConfigTests(unittest.TestCase):
    def test_limits_cannot_be_loosened(self):
        with self.assertRaises(ConfigError):
            make_cfg(1, gain={"max_change_db": 12})
        with self.assertRaises(ConfigError):
            make_cfg(1, loudness={"max_bus_change_db": 4})
        with self.assertRaises(ConfigError):
            make_cfg(1, loudness={"spl_ceiling_dba": 105})
        cfg = make_cfg(1, gain={"max_change_db": 6})
        self.assertEqual(cfg.gain.max_change_db, 6)

    def test_test_channel_must_be_spare(self):
        with self.assertRaises(ConfigError):
            make_cfg(1, loudness={"test_channel": 2})

    def test_example_config_still_loads(self):
        from x32check.config import load
        cfg = load(Path(__file__).parent.parent / "config.example.toml")
        self.assertEqual(cfg.gain.target_dbfs, -18.0)
        self.assertEqual(cfg.loudness.speech_target_dba, (75.0, 80.0))


class BoardCase(unittest.TestCase):
    def setUp(self):
        self.mock = MockX32().start()
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.cfg = make_cfg(self.mock.port)
        self.mx = X32("127.0.0.1", self.mock.port, timeout=0.6)
        self.info = self.mx.connect()

    def tearDown(self):
        self.mx.close()
        self.mock.stop()
        self.tmp.cleanup()

    def drive(self, job, answers=(), start=None, timeout=60):
        """Run a job, answering confirm prompts in order."""
        answers = list(answers)
        seen = []

        def responder():
            while job._thread is None or job._thread.is_alive():
                p = job.snapshot_state().get("prompt")
                if p and p["kind"] == "confirm" and p["id"] not in seen and answers:
                    seen.append(p["id"])
                    job.answer(p["id"], answers.pop(0))
                time.sleep(0.03)
        (start or job.start)()
        t = threading.Thread(target=responder)
        t.start()
        job.wait(timeout)
        t.join(5)
        return job.snapshot_state()


class LimitTests(BoardCase):
    def test_guard_refuses_out_of_range_and_unlisted(self):
        g = GuardedWriter(self.mx)
        with self.assertRaises(LimitExceeded):
            g.set("/ch/01/mix/fader", 0.5)  # not registered
        g.allow_gain("/headamp/001/gain", db_to_headamp_gain(24), max_db=20)  # capped to 10
        g.set("/headamp/001/gain", db_to_headamp_gain(34))
        with self.assertRaises(LimitExceeded):
            g.set("/headamp/001/gain", db_to_headamp_gain(35))
        self.assertEqual(g.headroom("/headamp/001/gain", 50), 34)
        g.allow_fader("/main/st/mix/fader", db_to_fader(0))
        g.set("/main/st/mix/fader", db_to_fader(-3))
        with self.assertRaises(LimitExceeded):
            g.set("/main/st/mix/fader", db_to_fader(-3.5))
        with self.assertRaises(LimitExceeded):
            g.allow_fader("/bus/01/mix/fader", 0.0)  # fader at -inf is never moved


class AutoGainTests(BoardCase):
    def test_gains_move_toward_target_within_limits(self):
        # Meter levels at the mock's 24 dB starting gain.
        self.mock.live(1, -30)   # needs about +13 dB: limited to +10
        self.mock.live(2, -24)   # needs about +7
        self.mock.live(3, -8)    # too hot: needs about -8
        self.mock.live(33, -40)  # aux in: no preamp, recommendation only
        st = self.drive(AutoGain(self.mx, self.cfg, self.data, self.info))
        self.assertEqual(st["status"], "done", st)
        g = {ch: headamp_gain_to_db(self.mock.state[f"/headamp/{ch - 1:03d}/gain"]) for ch in (1, 2, 3)}
        self.assertAlmostEqual(g[1], 34.0, delta=0.2)          # 24 + 10 limit
        self.assertTrue(29 <= g[2] <= 33, g)                   # about +7
        self.assertTrue(14 <= g[3] <= 18, g)                   # about -8
        res = {r["ch"]: r for r in st["results"]}
        self.assertEqual(res[1]["status"], "warn")
        self.assertIn("limit", res[1]["detail"])
        self.assertEqual(res[2]["status"], "ok")
        self.assertIn("no X32 preamp", res[33]["detail"])
        # Mains and stream muted during, back on after.
        self.assertEqual(self.mock.state["/main/st/mix/on"], 1)
        self.assertEqual(self.mock.state["/bus/12/mix/on"], 1)
        self.assertEqual(self.mock.violations, [])
        with (self.data / "history" / "gain.csv").open() as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 4)
        self.assertTrue(Path(st["report"]).name.endswith("_gain.json"))

    def test_limit_counts_from_known_good_not_today(self):
        # Known-good gain is 20 dB; today the board starts at 24. Limit is 20 +/- 10 = 30.
        self.mock.live(1, -32); self.mock.live(2, -18); self.mock.live(3, -18); self.mock.live(33, -18)
        self.mock.state["/headamp/000/gain"] = db_to_headamp_gain(20)
        kg = snapmod.known_good_from(snapmod.take(self.mx, self.cfg, self.info))
        (self.data / "known_good.json").write_text(json.dumps(kg))
        self.mock.state["/headamp/000/gain"] = db_to_headamp_gain(24)
        self.drive(AutoGain(self.mx, self.cfg, self.data, self.info))
        self.assertAlmostEqual(headamp_gain_to_db(self.mock.state["/headamp/000/gain"]), 30.0, delta=0.2)

    def test_in_range_inputs_are_left_alone_and_undo_works(self):
        for ch in (1, 2, 3, 33):
            self.mock.live(ch, -17)
        self.mock.live(2, -26)
        job = AutoGain(self.mx, self.cfg, self.data, self.info)
        st = self.drive(job)
        self.assertEqual(headamp_gain_to_db(self.mock.state["/headamp/000/gain"]), 24.0)
        self.assertGreater(headamp_gain_to_db(self.mock.state["/headamp/001/gain"]), 28)
        self.assertIn("already right", " ".join(r["detail"] for r in st["results"] if r["ch"] == 1))
        res = job.undo()
        self.assertEqual(res["failed"], [])
        self.assertAlmostEqual(headamp_gain_to_db(self.mock.state["/headamp/001/gain"]), 24.0, delta=0.1)

    def test_dead_input_and_autogain_off(self):
        self.mock.live(1, -18); self.mock.live(33, -18)
        self.cfg.inputs[2].autogain = False
        self.cfg.listen_seconds = 1.0
        st = self.drive(AutoGain(self.mx, self.cfg, self.data, self.info))
        self.assertTrue(any("Pulpit" in f and "Not enough signal" in f for f in st["faults"]), st["faults"])
        self.assertTrue(any(r["ch"] == 3 and r["status"] == "skip" for r in st["results"]))
        self.assertEqual(headamp_gain_to_db(self.mock.state["/headamp/001/gain"]), 24.0)

    def test_abort_puts_mutes_back(self):
        self.cfg.listen_seconds = 10
        job = AutoGain(self.mx, self.cfg, self.data, self.info)
        job.start()
        deadline = time.time() + 5
        while time.time() < deadline and self.mock.state["/main/st/mix/on"] != 0:
            time.sleep(0.05)
        self.assertEqual(self.mock.state["/main/st/mix/on"], 0)
        job.abort(); job.wait(5)
        self.assertEqual(self.mock.state["/main/st/mix/on"], 1)
        self.assertEqual(self.mock.state["/bus/12/mix/on"], 1)


class LoudnessTests(BoardCase):
    def setUp(self):
        super().setUp()
        self.audio = MockAudio(self.mock, TEST_CH, STREAM_BUS, rate=RATE)
        Calibration(offset_db=self.audio.mic_offset_db).save(self.data / "mic_calibration.json")
        # Something on the monitor bus send, to prove the test channel is kept out of monitors.
        self.mock.state[f"/ch/{TEST_CH}/mix/03/level"] = 0.75

    def job(self):
        return LoudnessCheck(self.mx, self.cfg, self.data, self.info, audio=self.audio)

    def run_loud(self, answers=("Start", "Yes")):
        j = self.job()
        st = self.drive(j, answers, start=lambda: j.start(manual=True))
        return j, st

    def test_never_starts_without_a_person(self):
        with self.assertRaises(RuntimeError):
            self.job().start()
        self.assertEqual(self.audio.played, [])

    def test_cancel_plays_nothing(self):
        _, st = self.run_loud(answers=("Cancel",))
        self.assertEqual(self.audio.played, [])
        self.assertEqual(st["faults"], [])

    def test_needs_calibration(self):
        (self.data / "mic_calibration.json").unlink()
        _, st = self.run_loud()
        self.assertTrue(any("calibrated" in f for f in st["faults"]))
        self.assertEqual(self.audio.played, [])

    def test_in_range_changes_nothing(self):
        before = dict(self.mock.state)
        _, st = self.run_loud()
        self.assertEqual(st["status"], "done", st)
        self.assertEqual(st["faults"], [], st["faults"])
        res = {r["label"]: r for r in st["results"]}
        self.assertIn("Speech level in the room", res)
        self.assertIn("Stream loudness", res)
        # Speech and stream were already in range with the mock defaults: no fader moves.
        self.assertEqual(self.mock.state["/main/st/mix/fader"], before["/main/st/mix/fader"])
        self.assertEqual(self.mock.state["/bus/12/mix/fader"], before["/bus/12/mix/fader"])
        self.assert_put_back(before)
        self.assertEqual(len(self.audio.played), 2)  # pink noise and speech, nothing more
        with (self.data / "history" / "loudness.csv").open() as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 1)

    def assert_put_back(self, before):
        tc = f"/ch/{TEST_CH}"
        for addr in [f"{tc}/mix/on", f"{tc}/mix/fader", f"{tc}/mix/03/level", f"{tc}/mix/12/level",
                     "/main/st/mix/on", "/bus/12/mix/on", "/ch/01/mix/on", "/auxin/01/mix/on"]:
            self.assertAlmostEqual(self.mock.state[addr], before[addr], places=2, msg=addr)
        self.assertEqual(self.mock.violations, [])
        self.assertIsNone(self.mock.audio_src)

    def test_quiet_room_and_stream_get_nudged_up(self):
        self.mock.state["/main/st/mix/fader"] = db_to_fader(-4.0)   # speech about 3 dB low
        self.mock.state["/bus/12/mix/fader"] = db_to_fader(-2.5)    # stream about 2 LU low
        before = dict(self.mock.state)
        _, st = self.run_loud()
        self.assertEqual(st["faults"], [], st["faults"])
        main = fader_to_db(self.mock.state["/main/st/mix/fader"])
        stream = fader_to_db(self.mock.state["/bus/12/mix/fader"])
        self.assertTrue(-4.0 < main <= -1.0 + 0.1, main)
        self.assertTrue(-2.5 < stream <= 0.5 + 0.1, stream)
        res = {r["label"]: r for r in st["results"]}
        self.assertEqual(res["Speech level in the room"]["status"], "ok", res)
        self.assertIn("NOT saved", res["Speech level in the room"]["detail"])
        self.assertEqual(res["Stream loudness"]["status"], "ok", res)
        before.update({"/main/st/mix/fader": self.mock.state["/main/st/mix/fader"]})
        self.assert_put_back(before)

    def test_bus_moves_are_capped_at_3_db(self):
        self.mock.state["/main/st/mix/fader"] = db_to_fader(-12.0)   # speech ~10 dB low
        self.mock.state["/bus/12/mix/fader"] = db_to_fader(-10.0)    # stream ~9 LU low
        _, st = self.run_loud()
        self.assertAlmostEqual(fader_to_db(self.mock.state["/main/st/mix/fader"]), -9.0, delta=0.15)
        self.assertAlmostEqual(fader_to_db(self.mock.state["/bus/12/mix/fader"]), -7.0, delta=0.15)
        res = {r["label"]: r for r in st["results"]}
        self.assertEqual(res["Speech level in the room"]["status"], "warn")
        self.assertIn("limit", res["Speech level in the room"]["detail"])

    def test_spl_ceiling_stops_the_test(self):
        self.cfg.loudness.spl_ceiling_dba = 70.0
        before = dict(self.mock.state)
        _, st = self.run_loud()
        self.assertTrue(any("ceiling" in f for f in st["faults"]), st["faults"])
        # It stopped during the pink-noise ramp: no speech clip was ever played.
        self.assertEqual(len(self.audio.played), 1)
        self.assert_put_back(before)

    def test_stream_live_means_stream_untouched(self):
        self.mock.state["/bus/12/mix/fader"] = db_to_fader(-6.0)
        before = dict(self.mock.state)
        _, st = self.run_loud(answers=("Start", "No"))
        self.assertTrue(any("might be live" in w for w in st["warnings"]))
        self.assertNotIn("Stream loudness", {r["label"] for r in st["results"]})
        self.assertEqual(self.mock.state["/bus/12/mix/fader"], before["/bus/12/mix/fader"])
        self.assert_put_back(before)

    def test_system_change_warning(self):
        self.run_loud()
        self.mock.state["/main/st/mix/fader"] = db_to_fader(-6.0)  # "an amp got turned down"
        _, st = self.run_loud()
        self.assertTrue(any("different from last time" in w for w in st["warnings"]), st["warnings"])

    def test_undo_restores_faders(self):
        self.mock.state["/main/st/mix/fader"] = db_to_fader(-5.0)
        j, _ = self.run_loud()
        self.assertNotAlmostEqual(fader_to_db(self.mock.state["/main/st/mix/fader"]), -5.0, places=1)
        j.undo()
        self.assertAlmostEqual(fader_to_db(self.mock.state["/main/st/mix/fader"]), -5.0, delta=0.1)


class WebTests(BoardCase):
    def test_soundcheck_page_and_job_routes(self):
        import urllib.request
        from x32check.checks import SetupCheck
        from x32check.web import serve
        audio = MockAudio(self.mock, TEST_CH, STREAM_BUS, rate=RATE)
        Calibration(offset_db=audio.mic_offset_db).save(self.data / "mic_calibration.json")
        jobs = {"gain": AutoGain(self.mx, self.cfg, self.data, self.info),
                "loudness": LoudnessCheck(self.mx, self.cfg, self.data, self.info, audio=audio)}
        srv = serve(SetupCheck(self.mx, self.cfg, self.data, self.info), "127.0.0.1", 0, jobs)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            html = urllib.request.urlopen(base + "/soundcheck?job=loudness").read().decode()
            self.assertIn("Loudness", html)
            self.assertIn("Start setup check", urllib.request.urlopen(base + "/").read().decode())
            for j in ("gain", "loudness"):
                st = json.loads(urllib.request.urlopen(f"{base}/api/{j}/state").read())
                self.assertEqual(st["status"], "idle")
            req = urllib.request.Request(base + "/api/loudness/start", data=b"{}", method="POST")
            self.assertTrue(json.loads(urllib.request.urlopen(req).read())["ok"])
            time.sleep(0.3)
            st = json.loads(urllib.request.urlopen(f"{base}/api/loudness/state").read())
            self.assertEqual(st["prompt"]["kind"], "confirm")   # waiting for a person to say Start
            # While it waits, another job can't start.
            req = urllib.request.Request(base + "/api/gain/start", data=b"{}", method="POST")
            self.assertFalse(json.loads(urllib.request.urlopen(req).read())["ok"])
            req = urllib.request.Request(base + "/api/loudness/abort", data=b"{}", method="POST")
            urllib.request.urlopen(req).read()
            jobs["loudness"].wait(5)
            self.assertEqual(audio.played, [])
        finally:
            srv.shutdown(); srv.server_close()


if __name__ == "__main__":
    unittest.main()
