import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from x32check import osc, snapshot as snapmod
from x32check.checks import SetupCheck
from x32check.config import ConfigError, from_dict
from x32check.mixer import X32, ForbiddenCommand
from x32check.mock import MockX32


def make_cfg(mock_port, **over):
    raw = {
        "mixer": {"ip": "127.0.0.1", "port": mock_port},
        "stream": {"type": "bus", "number": 12},
        "checks": {"listen_seconds": 1.5, "confirm": []},
        "input": [
            {"ch": 1, "name": "Pastor lav", "kind": "wireless"},
            {"ch": 2, "name": "Pulpit", "kind": "wired", "phantom": True},
            {"ch": 33, "name": "Playback", "kind": "playback", "required": False},
        ],
    }
    for k, v in over.items():
        raw[k].update(v) if isinstance(v, dict) else raw.__setitem__(k, v)
    return from_dict(raw)


class OscTests(unittest.TestCase):
    def test_roundtrip(self):
        msg = osc.encode("/ch/01/mix/fader", 0.5)
        self.assertEqual(osc.decode(msg), ("/ch/01/mix/fader", [0.5]))
        msg = osc.encode("/load", "scene", 3)
        self.assertEqual(osc.decode(msg), ("/load", ["scene", 3]))
        self.assertEqual(osc.decode(osc.encode("/xremote")), ("/xremote", []))

    def test_meter_blob(self):
        vals = [0.0, 0.5, 1.0]
        addr, args = osc.decode(osc.encode("/meters/0", osc.meter_blob(vals)))
        self.assertEqual(osc.parse_meter_blob(args[0]), vals)


class ConfigTests(unittest.TestCase):
    def test_example_config_loads(self):
        from x32check.config import load
        cfg = load(Path(__file__).parent.parent / "config.example.toml")
        self.assertTrue(cfg.inputs)
        self.assertIsNone(cfg.stream_path)

    def test_rejects_bad_values(self):
        with self.assertRaises(ConfigError):
            from_dict({"mixer": {"ip": "x"}, "input": [{"ch": 41, "name": "x"}]})
        with self.assertRaises(ConfigError):
            from_dict({"mixer": {"ip": "x"}, "input": [{"ch": 1, "name": "a"}, {"ch": 1, "name": "b"}]})
        with self.assertRaises(ConfigError):
            from_dict({"mixer": {"ip": "x"}, "stream": {"type": "mtx", "number": 9}})

    def test_paths(self):
        cfg = make_cfg(1)
        self.assertEqual(cfg.stream_path, "/bus/12")
        self.assertEqual(cfg.inputs[2].strip, "/auxin/01")


class BoardTests(unittest.TestCase):
    def setUp(self):
        self.mock = MockX32().start()
        self.mock.live(1); self.mock.live(2); self.mock.live(33)
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.cfg = make_cfg(self.mock.port)
        self.mx = X32("127.0.0.1", self.mock.port, timeout=0.6)
        self.info = self.mx.connect()

    def tearDown(self):
        self.mx.close()
        self.mock.stop()
        self.tmp.cleanup()

    def run_check(self, answers=None):
        chk = SetupCheck(self.mx, self.cfg, self.data, self.info)
        answers = list(answers or [])
        muted_seen = []

        def responder():
            while chk._thread is None or chk._thread.is_alive():
                st = chk.snapshot_state()
                if st.get("prompt") and st["prompt"]["kind"] == "signal":
                    muted_seen.append((self.mock.state["/main/st/mix/on"], self.mock.state["/bus/12/mix/on"]))
                p = st.get("prompt")
                if p and p["kind"] == "confirm" and answers:
                    chk.answer(p["id"], answers.pop(0))
                time.sleep(0.05)
        chk.start()
        t = threading.Thread(target=responder); t.start()
        chk.wait(30); t.join(5)
        return chk, chk.snapshot_state(), muted_seen

    def test_connect_reads_info(self):
        self.assertEqual(self.info["firmware"], "4.06")
        time.sleep(0.3)
        self.assertEqual(len(self.mx.meters()), 70)

    def test_refuses_to_save(self):
        with self.assertRaises(ForbiddenCommand):
            self.mx._send("/save", "scene", 1, "x")

    def test_snapshot_restore(self):
        snap = snapmod.take(self.mx, self.cfg, self.info)
        self.assertFalse(snap.missing)
        self.mx.set("/ch/01/mix/fader", 0.2)
        self.mx.set("/headamp/001/phantom", 1)
        self.mx.set("/main/st/mix/on", 0)
        time.sleep(0.1)
        res = snapmod.restore(self.mx, snap)
        self.assertEqual(res["failed"], [])
        self.assertEqual(len(res["changed"]), 3)
        self.assertAlmostEqual(self.mock.state["/ch/01/mix/fader"], 0.75, places=2)
        self.assertEqual(self.mock.state["/headamp/001/phantom"], 0)
        self.assertEqual(self.mock.state["/main/st/mix/on"], 1)
        # saved to disk and back
        p = snap.save(self.data / "snapshots")
        self.assertEqual(snapmod.Snapshot.load(p).values, snap.values)

    def test_green_when_all_good(self):
        self.mock.state["/headamp/001/phantom"] = 1  # pulpit needs 48V
        chk, st, muted = self.run_check()
        self.assertEqual(st["status"], "done")
        self.assertEqual(st["faults"], [], st)
        self.assertTrue(muted and all(m == (0, 0) for m in muted))
        # mains and stream put back afterwards
        self.assertEqual(self.mock.state["/main/st/mix/on"], 1)
        self.assertEqual(self.mock.state["/bus/12/mix/on"], 1)
        self.assertEqual(self.mock.violations, [])
        self.assertTrue(Path(st["report"]).exists())

    def test_staged_fault_mic_off(self):
        self.mock.state["/headamp/001/phantom"] = 1
        self.mock.dead(1)
        chk, st, _ = self.run_check()
        self.assertEqual(len(st["faults"]), 1, st["faults"])
        self.assertIn("Pastor lav", st["faults"][0])
        self.assertIn("No signal", st["faults"][0])

    def test_optional_input_is_only_a_warning(self):
        self.mock.state["/headamp/001/phantom"] = 1
        self.mock.dead(33)
        _, st, _ = self.run_check()
        self.assertEqual(st["faults"], [])
        self.assertTrue(any("Playback" in w for w in st["warnings"]))

    def test_phantom_and_known_good_compare(self):
        # Save known-good with correct settings, then break them.
        self.mock.state["/headamp/001/phantom"] = 1
        self.mock.state["/ch/01/config/name"] = "PASTOR"
        kg = snapmod.known_good_from(snapmod.take(self.mx, self.cfg, self.info))
        (self.data / "known_good.json").write_text(json.dumps(kg))
        self.mock.state["/headamp/001/phantom"] = 0
        self.mock.state["/ch/01/config/name"] = "spare"
        self.mock.state["/ch/01/config/source"] = 5
        _, st, _ = self.run_check()
        text = " ".join(st["faults"])
        self.assertIn("48V phantom is OFF", text)
        self.assertIn("name is 'spare'", text)
        self.assertIn("source/patch changed", text)

    def test_confirm_no_is_fault(self):
        self.mock.state["/headamp/001/phantom"] = 1
        self.cfg.confirm = ["Batteries OK?", "Monitors on?"]
        _, st, _ = self.run_check(answers=["Yes", "No"])
        self.assertEqual(st["faults"], ["Monitors on?: answered No."])

    def test_scene_load_and_undo(self):
        self.cfg.sunday_scene = 4
        self.mock.scenes[4] = {"/ch/02/mix/fader": 0.3, "/headamp/001/phantom": 1}
        chk, st, _ = self.run_check()
        self.assertEqual(self.mock.loaded, [4])
        self.assertEqual(st["faults"], [], st["faults"])
        self.assertAlmostEqual(self.mock.state["/ch/02/mix/fader"], 0.3, places=2)
        res = chk.undo()
        self.assertEqual(res["failed"], [])
        self.assertAlmostEqual(self.mock.state["/ch/02/mix/fader"], 0.75, places=2)
        self.assertEqual(self.mock.state["/headamp/001/phantom"], 0)
        self.assertEqual(self.mock.violations, [])

    def test_abort_unmutes(self):
        self.cfg.listen_seconds = 10
        self.mock.dead(1)
        chk = SetupCheck(self.mx, self.cfg, self.data, self.info)
        chk.start()
        deadline = time.time() + 5
        while time.time() < deadline and self.mock.state["/main/st/mix/on"] != 0:
            time.sleep(0.05)
        self.assertEqual(self.mock.state["/main/st/mix/on"], 0)
        chk.abort(); chk.wait(5)
        self.assertEqual(chk.snapshot_state()["status"], "aborted")
        self.assertEqual(self.mock.state["/main/st/mix/on"], 1)
        self.assertEqual(self.mock.state["/bus/12/mix/on"], 1)

    def test_board_goes_away(self):
        self.mock.silent = True
        chk, st, _ = self.run_check()
        self.assertTrue(any("Lost contact" in f for f in st["faults"]))


class WebTests(unittest.TestCase):
    def test_page_and_state(self):
        import urllib.request
        from x32check.web import serve
        mock = MockX32().start()
        try:
            cfg = make_cfg(mock.port)
            mx = X32("127.0.0.1", mock.port, timeout=0.6); info = mx.connect()
            with tempfile.TemporaryDirectory() as d:
                chk = SetupCheck(mx, cfg, d, info)
                srv = serve(chk, "127.0.0.1", 0)
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                html = urllib.request.urlopen(base + "/").read().decode()
                self.assertIn("Start setup check", html)
                st = json.loads(urllib.request.urlopen(base + "/api/state").read())
                self.assertEqual(st["status"], "idle")
                self.assertEqual(st["board"]["firmware"], "4.06")
                srv.shutdown(); srv.server_close()
            mx.close()
        finally:
            mock.stop()


if __name__ == "__main__":
    unittest.main()
