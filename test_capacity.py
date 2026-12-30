import fcntl
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import capacity as cap
import dashboard

GOOD = dict(cpu=15, ram=12, thermal=None, root=30, data=100,
            psi_cpu=0, psi_memory=0, psi_io=0, slots=0)


class Tests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(dir="."))
        self.path = Path(directory).resolve()
        self.enterContext(patch.dict(os.environ, dict(
            CAP_DATA=str(self.path), CAP_STATE=str(self.path), CAP_UUID="test"), clear=True))
        self.enterContext(patch("capacity.on_root", side_effect=lambda p: p == Path("/")))
        self.mount = self.enterContext(patch("capacity.subprocess.check_output", return_value="test\n"))
        self.enterContext(patch("capacity.sample", side_effect=lambda c: GOOD.copy()))
        self.clock = self.enterContext(patch("capacity.clock", return_value=10))

    def test_ticks(self):
        self.assertEqual(cap.busy((100, 50), (200, 120)), 30)
        with self.assertRaises(ValueError):
            cap.busy((100, 10), (100, 10))

    def test_boundaries(self):
        c = cap.config()
        for name, (a, b) in cap.DEFAULTS.items():
            for threshold, level in ((a, "limit"), (b, "wait")):
                self.assertEqual(cap.evaluate(GOOD | {name: threshold}, 0, c)[0], level)
        for invalid in (dict(cpu=None), dict(psi_io=float("nan")), dict(cpu=101)):
            self.assertEqual(cap.evaluate(GOOD | invalid, 0, c)[0], "unknown")
        self.assertEqual(cap.evaluate(GOOD | dict(cpu=71, ram=2), 0, c)[0], "wait")

    def test_mount(self):
        for seq in (["bad"], ["test", "bad"], ["test", "test", "bad"]):
            self.mount.side_effect = seq
            self.assertEqual(cap.run("reserve")["status"], "unknown")
        self.assertFalse(list(self.path.iterdir()))

    def test_age(self):
        self.clock.side_effect = [10, 10, 20, 20]
        self.assertEqual(cap.run("reserve")["status"], "unknown")
        self.assertFalse(list(self.path.iterdir()))

    def test_leases(self):
        first = cap.run("reserve", 5)["token"]
        self.assertEqual(cap.run("reserve")["status"], "limit")
        self.assertNotIn(first, json.dumps(cap.run()))
        self.clock.return_value = 15
        second = cap.run("reserve")["token"]
        self.assertFalse(cap.run("release", token=first)["released"])
        self.assertTrue(cap.run("release", token=second)["released"])
        self.assertEqual(cap.run()["status"], "go")

    def test_lock(self):
        fd = os.open(self.path, os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.assertEqual(cap.run("reserve")["status"], "unknown")
        self.assertFalse(list(self.path.iterdir()))

    def test_state(self):
        path = self.path / ".capacity.json"
        path.write_text("broken")
        self.assertEqual(cap.run("reserve")["status"], "unknown")
        self.assertEqual(path.read_text(), "broken")

    def test_config(self):
        os.environ["CAP_THRESHOLDS"] = '{"cpu":[12,20]}'
        self.assertEqual(cap.run("reserve")["status"], "limit")
        os.environ["CAP_THRESHOLDS"] = '{"cpu":[20,12]}'
        self.assertEqual(cap.run()["status"], "unknown")

    def enqueue(self, n, ttl=120):
        return cap.run("enqueue", ttl, f"{n:032x}")["ticket"]

    def test_queue_order_and_privacy(self):
        first = self.enqueue(1)
        second = self.enqueue(2)
        self.clock.return_value = 14
        again = cap.run("enqueue", 300, f"{1:032x}")
        self.assertEqual((again["ticket"], again["remaining_s"]), (first, 116))
        for r in [cap.run("check"), cap.run("reserve"), cap.run("claim", token=second),
                  cap.run("status", token=second)]:
            self.assertEqual(r["reason_codes"], ["queue_contention"])
            self.assertNotIn(first, json.dumps(r))
            self.assertNotIn(second, json.dumps(r))
            self.assertNotIn("token", r)
        self.assertEqual(cap.run("status", token=second)["position"], 2)
        lease = cap.run("claim", token=first)["token"]
        self.assertEqual(cap.run("claim", token=first)["reason_codes"], ["ticket_inactive"])
        blocked = cap.run("claim", token=second)
        self.assertEqual(blocked["reason_codes"], ["slot_contention"])
        self.assertEqual(blocked["position"], 1)
        self.assertTrue(cap.run("release", token=lease)["released"])
        self.assertIn("token", cap.run("claim", token=second))

    def test_queue_expiry_and_cancel(self):
        first, second, third = self.enqueue(1, 5), self.enqueue(2), self.enqueue(3)
        self.assertTrue(cap.run("cancel", token=second)["cancelled"])
        self.assertEqual(cap.run("status", token=third)["position"], 2)
        self.clock.return_value = 15
        self.assertEqual(cap.run("claim", token=first)["reason_codes"], ["ticket_inactive"])
        self.assertEqual(cap.run("status", token=third)["position"], 1)
        self.assertTrue(cap.run("cancel", token=third)["cancelled"])
        self.assertIn("token", cap.run("reserve"))

    def test_bound_and_reboot(self):
        with patch("capacity.QUEUE_LIMIT", 1):
            first = self.enqueue(1)
            self.assertEqual(self.enqueue(1), first)
            self.assertEqual(cap.run("enqueue", token="a"*32)["reason_codes"], ["queue_full"])
        path = self.path / ".capacity.json"
        doc = json.loads(path.read_text())
        doc["boot"] = "prior"
        path.write_text(json.dumps(doc))
        self.assertEqual(cap.run("check")["status"], "go")

    def test_claim_under_pressure_and_failure(self):
        with patch("capacity.sample", return_value=GOOD | dict(cpu=95)):
            first = self.enqueue(1)
            result = cap.run("claim", token=first)
            self.assertEqual(result["reason_codes"], ["resource_pressure"])
            self.assertIn("cpu=95%", result["observed"])
        before = (self.path / ".capacity.json").read_bytes()
        with patch("capacity.sample", side_effect=OSError):
            for action in ("enqueue", "claim"):
                r = cap.run(action, token=first)
                self.assertEqual(r["reason_codes"], ["metrics_unavailable"])
            self.assertEqual(cap.run("status", token=first)["position"], 1)
        with patch("capacity.clock", side_effect=[10, 10, 25, 25]):
            self.assertEqual(cap.run("claim", token=first)["reason_codes"], ["metrics_stale"])
        with patch("capacity.os.replace", side_effect=OSError):
            self.assertEqual(cap.run("claim", token=first)["reason_codes"], ["state_unavailable"])
        self.assertEqual(before, (self.path / ".capacity.json").read_bytes())

    def test_expiry_while_claiming(self):
        first = self.enqueue(1, 1)
        self.clock.side_effect = [10, 10, 11]
        self.assertEqual(cap.run("claim", token=first)["reason_codes"], ["ticket_inactive"])

    def test_invalid_target_never_enqueues(self):
        self.mount.return_value = "wrong"
        self.assertEqual(cap.run("enqueue", token="c"*32)["reason_codes"], ["mount_mismatch"])
        self.mount.return_value = ""
        self.assertEqual(cap.run("enqueue", token="c"*32)["reason_codes"], ["mount_unavailable"])
        self.mount.return_value = "test"
        os.environ["CAP_DATA"] = os.environ["CAP_STATE"] = "/"
        self.assertEqual(cap.run("enqueue", token="c"*32)["reason_codes"], ["mount_mismatch"])
        self.assertFalse(list(self.path.iterdir()))

    def test_expiry_during_commit(self):
        first = self.enqueue(1, 1)
        second = self.enqueue(2)
        with patch("capacity.clock", side_effect=[10, 10, 10, 10, 11]):
            self.assertEqual(cap.run("claim", token=first)["reason_codes"], ["ticket_inactive"])
        self.clock.return_value = 11
        self.assertIn("token", cap.run("claim", token=second))

    def test_malformed_and_missing_inputs(self):
        for ttl in (0, 3601, True):
            self.assertEqual(cap.run("enqueue", ttl, "e"*32)["reason_codes"], ["invalid_request"])
        os.environ["CAP_TARGET"] = "other-" + os.uname().nodename
        self.assertEqual(cap.run("enqueue", token="e"*32)["reason_codes"], ["target_mismatch"])
        del os.environ["CAP_TARGET"]
        with patch("capacity.sample", side_effect=FileNotFoundError):
            self.assertEqual(cap.run()["reason_codes"], ["metrics_unavailable"])
        os.environ["CAP_STATE"] = str(self.path / "missing")
        self.assertEqual(cap.run("enqueue", token="e"*32)["reason_codes"], ["mount_unavailable"])
        self.assertFalse(list(self.path.iterdir()))

    def test_concurrent_claims(self):
        ticket = self.enqueue(1)
        inside, finish = Event(), Event()

        def pause(c):
            inside.set()
            self.assertTrue(finish.wait(3))
            return GOOD.copy()

        with patch("capacity.sample", side_effect=pause), ThreadPoolExecutor(1) as pool:
            winner = pool.submit(cap.run, "claim", 120, ticket)
            try:
                self.assertTrue(inside.wait(3))
                self.assertEqual(cap.run("claim", token=ticket)["reason_codes"], ["lock_busy"])
            finally:
                finish.set()
            self.assertIn("token", winner.result())
        self.assertEqual(cap.run()["metrics"]["slots"], 1)

    def test_panel(self):
        os.environ["CAP_LABEL"] = "<script>"
        svg = dashboard.svg(cap.run())
        ET.fromstring(svg)
        self.assertIn("&lt;script&gt;", svg)
        self.assertIn("GO", svg)
        self.assertIn("Unavailable", svg)


def demo_report():
    """Synthetic data for browser screenshots and the example SVG."""
    metrics = GOOD | dict(cpu=32.5, thermal=52, psi_io=6.25, psi_cpu=.25, ram=8.5)
    status, reasons = cap.evaluate(metrics, .37, dict(thresholds=cap.DEFAULTS, age=10))
    return dict(status=status, reasons=reasons, label="Demo",
                sampled_at="2025-01-01T12:00:00", metrics=metrics, thresholds=cap.DEFAULTS,
                levels={k: cap.classify(v, *cap.DEFAULTS[k]) for k, v in metrics.items()},
                age_s=.37, max_age_s=10)


class ExampleTests(unittest.TestCase):
    def test_example(self):
        self.assertEqual(Path(__file__).with_name("example.svg").read_text(),
                         dashboard.svg(demo_report()))
