"""Unit tests for the demo status of server.py (the strip "Live demo · step N of 4" on the page).

  python3 -m unittest test_server
"""
import json
import os
import subprocess
import sys
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

import reader
import server
from test_reader import ADDR_X, SITES, NOW, FakeClock, FakeKupo, FakeTip, solar_obj, vineyard_obj


class DemoStatusTest(unittest.TestCase):
    def test_keeps_known_fields_and_adds_age(self):
        demo = server.DemoStatus()
        demo.set({"step": 2, "total": 4, "steps": ["a", "b", "c", "d"], "title": "Approve GW02", "detail": "waiting",
                  "tab": "trust", "state": "running", "unknown": "dropped"})
        got = demo.get()
        self.assertEqual(got["step"], 2)
        self.assertEqual(got["tab"], "trust")
        self.assertNotIn("unknown", got)
        self.assertGreaterEqual(got["age"], 0)

    def test_off_means_no_strip(self):
        demo = server.DemoStatus()
        self.assertIsNone(demo.get())
        demo.set({"step": 1, "total": 4, "state": "off"})
        self.assertIsNone(demo.get())

    def test_refuses_bad_values(self):
        for bad in ({"step": "2"}, {"step": 99}, {"step": True}, {"tab": "secret"}, {"state": "exploded"},
                    {"steps": "abc"}, {"title": 5}):
            with self.assertRaises(ValueError, msg=str(bad)):
                server.DemoStatus.clean(bad)

    def test_long_texts_are_cut(self):
        status = server.DemoStatus.clean({"title": "x" * 1000, "detail": "y" * 1000})
        self.assertEqual(len(status["title"]), 200)
        self.assertEqual(len(status["detail"]), 300)


class StateEndpointTest(unittest.TestCase):
    """GET /api/state through the real HTTP handler: the old fields stay, the new ones are added."""

    def get_state(self, only_listed):
        kupo, tip = FakeKupo(), FakeTip()
        kupo.add(4990, "t1", vineyard_obj())
        kupo.add(4991, "t2", solar_obj(), owner=ADDR_X)       # a stranger: hidden with only_listed
        rd = reader.Reader(kupo, tip, gateways=SITES, clock=FakeClock(NOW), log=lambda m: None,
                           only_listed=only_listed)
        rd.poll_tip()
        rd.poll_once()
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(rd, os.devnull))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            url = "http://127.0.0.1:%d/api/state" % httpd.server_address[1]
            with urllib.request.urlopen(url, timeout=5) as r:
                return json.loads(r.read().decode())
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_new_and_old_fields(self):
        state = self.get_state(only_listed=False)
        self.assertIn("demo", state)                            # the live demo strip (demo.sh) is still served
        self.assertFalse(state["only_listed"])
        self.assertEqual(state["counts"]["batches"], 2)
        self.assertEqual(state["history"]["minutes"], 30)
        self.assertEqual(len(state["history"]["rows"]), 30)
        names = [g["name"] for g in state["gateways"]]
        self.assertEqual(names, ["AGR-MEN-01", "ENE-LUG-01", None])
        self.assertEqual(state["gateways"][0]["site"], "Vineyard")

    def test_only_listed(self):
        state = self.get_state(only_listed=True)
        self.assertTrue(state["only_listed"])
        self.assertEqual(state["counts"]["batches"], 1)
        self.assertEqual([g["name"] for g in state["gateways"]], ["AGR-MEN-01", "ENE-LUG-01"])

    def test_only_listed_is_an_option_of_the_server(self):
        done = subprocess.run([sys.executable, os.path.join(server.HERE, "server.py"), "--help"],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("--only-listed", done.stdout)


if __name__ == "__main__":
    unittest.main()
