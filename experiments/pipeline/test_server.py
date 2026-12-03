"""Unit tests for server.py and what it serves: the demo status (the strip "Live demo · step N of 4" on the page),
the check of one record (record_check.py, GET /api/check), the history of sensors (sensor_stats.py,
GET /api/history), the failure buttons (control.py, POST /api/control; also end to end with the real sensor.py and
gateway.py) and the comparison that the page makes in the browser (run with node when node is installed).

  python3 -m unittest test_server
"""
import argparse
import contextlib
import glob
import hashlib
import json
import os
import random
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import control
import gateway
import layout
import reader
import record_check
import refill
import sensor
import sensor_stats
import server
import tamper
from test_reader import ADDR_X, SITES, NOW, FakeClock, FakeKupo, FakeTip, solar_obj, vineyard_obj

PAGE = os.path.join(server.HERE, "page.html")


@contextlib.contextmanager
def serving(rd, copy_dirs=(), controls=None):
    """The real HTTP handler on a free port; gives the base URL."""
    handler = server.make_handler(rd, os.devnull, copy_dirs=copy_dirs, controls=controls)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield "http://127.0.0.1:%d" % httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()


def get_json(url):
    with urllib.request.urlopen(url, timeout=5) as r:
        return json.loads(r.read().decode())


def status_of(url):
    """The HTTP status code of a request that is expected to fail."""
    try:
        urllib.request.urlopen(url, timeout=5).close()
    except urllib.error.HTTPError as e:
        e.close()
        return e.code
    return 200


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


class LogoTest(unittest.TestCase):
    """GET /logo.png: the company logo of the page, and no other file."""

    def test_the_logo_is_served_as_it_is(self):
        with open(server.LOGO_PATH, "rb") as f:
            wanted = f.read()
        with serving(None) as url:
            with urllib.request.urlopen(url + "/logo.png?v=1", timeout=5) as r:
                self.assertEqual(r.headers["Content-Type"], "image/png")
                self.assertEqual(r.read(), wanted)
        self.assertTrue(wanted.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_the_page_shows_it_sharp(self):
        with open(PAGE, encoding="utf-8") as f:
            page = f.read()
        self.assertIn('<img src="logo.png" alt="CyberTel Group"', page)
        with open(server.LOGO_PATH, "rb") as f:
            width = int.from_bytes(f.read(24)[16:20], "big")          # from the PNG header
        shown = int(re.search(r"\.brand img \{[^}]*\bwidth: (\d+)px", page).group(1))
        self.assertGreaterEqual(width, 2 * shown)                     # two file pixels per screen pixel (retina)

    def test_no_other_file_is_served(self):
        with serving(None) as url:
            for path in ("/server.py", "/sites.json", "/gateways.json", "/page.html", "/logo.png/../server.py",
                         "/../logo.png", "/LOGO.PNG"):
                self.assertEqual(status_of(url + path), 404, path)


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


# ---------------------------------------------------------------- check a record

class ChainKupo(FakeKupo):
    """FakeKupo that can also say where one transaction is (as /matches/*@txid does)."""

    def find_transaction(self, txid):
        self._check()
        for t in self.txs:
            if t["txid"] == txid:
                return t["slot"], t["header"]
        return None


class RecordCheckTest(unittest.TestCase):
    """The copy is written by the real gateway; the "chain" gets the same bytes as the transaction metadata."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.realpath(tmp.name)
        self.outbox = os.path.join(self.root, "run-1", "outboxC")
        self.patterns = [os.path.join(self.root, "run-*", "outbox*")]
        self.kupo = ChainKupo()
        self.txid = self.send_batch(self.outbox)

    def send_batch(self, outbox, first_seq=1):
        """Let a gateway write and send one batch of three readings; returns its transaction id."""
        sent = []

        def submit(path, batch_hash):
            txid = hashlib.sha256(batch_hash.encode()).hexdigest()
            with open(path, "rb") as f:
                self.kupo.add(4990, txid, json.loads(f.read()))
            sent.append(txid)
            return txid
        gw = gateway.Gateway(outbox, B=3, T=10, submit=submit, gateway_id="GW01", log=lambda m: None, view=object())
        for i in range(3):
            gw.add_reading({"sensor_id": "VIN_001", "seq": first_seq + i, "ts": 1000 + 2 * i, "kind": "soil_moisture",
                            "value": 300 + i, "scale": 10})
        gw.send_pending()
        return sent[0]

    def batch_file(self):
        return glob.glob(os.path.join(self.outbox, "batch-*.json"))[0]

    def check(self, **kw):
        return record_check.check_record(kw.get("txid", self.txid), kw.get("patterns", self.patterns), self.kupo,
                                         kw.get("batch_hash"))

    def rewrite_copy(self, change):
        """Read the batch file, let change(object) alter it and write it again."""
        with open(self.batch_file(), "rb") as f:
            obj = json.loads(f.read())
        change(obj)
        with open(self.batch_file(), "wb") as f:
            f.write(layout.dump(obj))

    def test_both_sides_are_read_and_equal(self):
        got = self.check()
        self.assertTrue(got["copy"]["ok"] and got["chain"]["ok"], got)
        self.assertEqual(got["copy"]["readings"], got["chain"]["readings"])
        self.assertEqual(len(got["chain"]["readings"]), 3)
        self.assertEqual(got["chain"]["readings"][0]["unit"], "%")
        with open(self.batch_file(), "rb") as f:
            self.assertEqual(got["copy"]["sha256"], hashlib.sha256(f.read()).hexdigest())
        self.assertEqual(got["chain"]["sha256"], got["copy"]["sha256"])
        self.assertTrue(got["copy"]["file"].startswith("outboxC/batch-"))

    def test_a_changed_file_changes_only_the_copy(self):
        self.rewrite_copy(lambda obj: obj["1000"][4][0][3][1].__setitem__(1, 999))
        got = self.check()
        self.assertEqual([r["value"] for r in got["copy"]["readings"]], [300, 999, 302])
        self.assertEqual([r["value"] for r in got["chain"]["readings"]], [300, 301, 302])
        self.assertNotEqual(got["copy"]["sha256"], got["chain"]["sha256"])

    def test_the_chain_is_read_again_at_every_check(self):
        self.assertTrue(self.check()["chain"]["ok"])
        self.kupo.remove(self.txid)                              # rolled back
        got = self.check()
        self.assertFalse(got["chain"]["ok"])
        self.assertIn("no transaction", got["chain"]["error"])
        self.assertNotIn("readings", got["chain"])
        self.assertTrue(got["copy"]["ok"])

    def test_unreachable_chain_is_not_filled_from_the_copy(self):
        self.kupo.down = True
        got = self.check()
        self.assertEqual(sorted(got["chain"]), ["error", "ok"])
        self.assertIn("cannot be reached", got["chain"]["error"])
        self.assertTrue(got["copy"]["ok"])

    def test_missing_and_damaged_copy_are_not_filled_from_the_chain(self):
        for content in (b"not json", b"[1, 2]", b'{"1000": [1]}', b"x" * (record_check.MAX_COPY_BYTES + 1)):
            with open(self.batch_file(), "wb") as f:
                f.write(content)
            got = self.check()
            self.assertEqual(sorted(got["copy"]), ["error", "ok"], content[:20])
            self.assertTrue(got["chain"]["ok"])
        os.remove(self.batch_file())
        got = self.check()
        self.assertIn("no gateway on this machine has a copy", got["copy"]["error"])

    def test_without_a_configured_folder(self):
        self.assertIn("--copy-dir", self.check(patterns=[])["copy"]["error"])
        self.assertFalse(self.check(patterns=[os.path.join(self.root, "elsewhere*")])["copy"]["ok"])

    def test_found_by_the_batch_hash_while_there_is_no_tx_file(self):
        batch_hash = self.check()["chain"]["sha256"]
        os.remove(self.batch_file() + ".tx")
        self.assertFalse(self.check()["copy"]["ok"])
        self.assertTrue(self.check(batch_hash=batch_hash)["copy"]["ok"])
        self.assertFalse(self.check(batch_hash="../" * 5)["copy"]["ok"])

    def test_the_newest_run_and_the_right_batch_are_found(self):
        other = self.send_batch(os.path.join(self.root, "run-2", "outboxC"), first_seq=50)
        self.assertEqual(self.check(txid=other)["copy"]["readings"][0]["seq"], 50)
        self.assertEqual(self.check()["copy"]["readings"][0]["seq"], 1)

    def test_only_files_inside_the_folders_are_read(self):
        outside = os.path.join(self.root, "secret")
        os.makedirs(outside)
        path = self.batch_file()
        shutil.move(path, os.path.join(outside, "stolen.json"))
        os.symlink(os.path.join(outside, "stolen.json"), path)      # a link that leads out of the folder
        self.assertFalse(self.check()["copy"]["ok"])
        self.assertFalse(self.check(batch_hash=self.check()["chain"]["sha256"])["copy"]["ok"])

    def test_bad_transaction_ids_are_refused(self):
        for bad in ("", "abc", "A" * 64, "g" * 64, "0" * 63, "0" * 65, "../" + "0" * 61, None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                record_check.check_record(bad, self.patterns, self.kupo)

    def test_endpoint(self):
        rd = reader.Reader(self.kupo, FakeTip(), gateways={"GW01": "addr_test1_gateway_a"}, log=lambda m: None)
        rd.poll_tip()
        rd.poll_once()
        self.assertEqual(rd.batch_hash(self.txid), self.check()["chain"]["sha256"])
        with serving(rd, self.patterns) as base:
            got = get_json(base + "/api/check?txid=" + self.txid)
            self.assertEqual(got["txid"], self.txid)
            self.assertEqual(got["copy"]["readings"], got["chain"]["readings"])
            self.assertEqual(status_of(base + "/api/check?txid=../etc/passwd"), 400)
            self.assertEqual(status_of(base + "/api/check"), 400)
        with serving(rd) as base:                                   # started without --copy-dir
            self.assertFalse(get_json(base + "/api/check?txid=" + self.txid)["copy"]["ok"])

    def test_sites_sh_gives_the_server_the_outboxes(self):
        with open(os.path.join(server.HERE, "..", "demo", "sites.sh")) as f:
            script = f.read()
        self.assertIn("--copy-dir '$RUNPREFIX-*/outbox*'", script)
        done = subprocess.run([sys.executable, os.path.join(server.HERE, "server.py"), "--help"],
                              capture_output=True, text=True, timeout=30)
        self.assertIn("--copy-dir", done.stdout)


# ---------------------------------------------------------------- the history of sensors

def points(values, step=2, seq=1, ts=1000):
    """Readings every `step` seconds with consecutive numbers."""
    return [(ts + i * step, seq + i, float(v)) for i, v in enumerate(values)]


def stats(pts, kind="soil_moisture"):
    return sensor_stats.statistics(pts, kind, sensor_stats.usual_step(pts), 1)


class StatisticsTest(unittest.TestCase):
    def test_normal_ranges_are_those_of_the_sensors(self):
        self.assertEqual(sensor_stats.NORMAL_RANGES, {k: v[:2] for k, v in sensor.RANGES.items()})

    def test_average_minimum_maximum_change(self):
        got = stats(points([30, 10, 50, 40]))
        self.assertEqual((got["count"], got["average"], got["min"], got["max"], got["change"]), (4, 32.5, 10, 50, 10))
        self.assertEqual((got["covered_s"], got["missing"], got["restarts"]), (6, 0, 0))

    def test_no_readings(self):
        got = stats([])
        self.assertEqual(got["count"], 0)
        self.assertIsNone(got["average"])
        self.assertIsNone(got["missing"])

    def test_time_outside_the_normal_range_and_below_20(self):
        got = stats(points([30, 70, 70, 15, 5, 30]))        # normal soil moisture: 10 to 60 %
        self.assertEqual(got["outside_s"], 6)               # 70, 70 and 5, two seconds each
        self.assertEqual(got["dry_s"], 4)                   # 15 and 5
        self.assertIsNone(stats(points([30, 31]), "humidity")["dry_s"])

    def test_energy_of_power_sensors(self):
        pts = points([100] * 61, step=60)                   # 100 kW for one hour
        for kind in ("power", "consumption"):
            self.assertEqual(stats(pts, kind)["energy_kwh"], 100.0)
        self.assertIsNone(stats(pts, "voltage")["energy_kwh"])
        self.assertEqual(stats(points([0, 3600], step=2), "power")["energy_kwh"], 1.0)      # the average of the two

    def test_long_pauses_count_neither_as_time_nor_as_energy(self):
        pts = points([100] * 3, step=60) + points([100] * 3, step=60, seq=4, ts=1000 + 120 + 61)
        got = stats(pts, "power")
        self.assertEqual(got["covered_s"], 240)             # not the pause of 61 s
        self.assertEqual(got["energy_kwh"], round(100 * 240 / 3600.0, 2))
        self.assertEqual(len(sensor_stats.split_at_gaps(pts)), 2)

    def test_missing_readings_are_holes_in_the_numbers(self):
        pts = points([1] * 40)
        del pts[10:13]
        del pts[20]
        self.assertEqual(stats(pts)["missing"], 4)
        long_loss = points([1] * 10) + points([1] * 10, seq=111, ts=1000 + 220)     # 100 lost during 200 s
        self.assertEqual((stats(long_loss)["missing"], stats(long_loss)["restarts"]), (100, 0))

    def test_a_sensor_restart_is_not_missing(self):
        back = points([1] * 10, seq=500) + points([1] * 10, seq=1, ts=1100)          # numbers start again
        self.assertEqual((stats(back)["missing"], stats(back)["restarts"]), (0, 1))
        # sites.sh: the new numbers start at <time of the restart>, far above what could have been measured
        t0, restart = 1760000000, 1760000000 + 600
        pts = points([1] * 270, seq=t0, ts=t0) + points([1] * 20, seq=restart, ts=restart)
        self.assertEqual((stats(pts)["missing"], stats(pts)["restarts"]), (0, 1))

    def test_real_sensor_restart(self):
        """Readings made by sensor.SimSensor, numbered as sites.sh does it, one run stopped and started again."""
        rng = random.Random(1)
        pts = []
        for start, runs_for in ((1760000000, 600), (1760000700, 100)):
            sim = sensor.SimSensor("VIN_001", "soil_moisture", rng, 0.0, start + 1000000)
            for i in range(runs_for // 2):
                r = sim.reading(start + 2 * i)
                pts.append((r["ts"], r["seq"], r["value"] / 10.0))
        got = stats(pts)
        self.assertEqual((got["missing"], got["restarts"]), (0, 1))

    def test_unknown_step(self):
        pts = [(1000, 1, 5.0), (1010, 4, 5.0)]              # no two consecutive numbers
        self.assertIsNone(stats(pts)["missing"])

    def test_thinning_keeps_lows_and_highs(self):
        values = [50.0] * 5000
        values[1234], values[3456] = 99.0, 1.0
        pts = points(values)
        segments, thinned = sensor_stats.plot_segments(pts, pts[0][0], pts[-1][0])
        drawn = [p for segment in segments for p in segment]
        self.assertTrue(thinned)
        self.assertLessEqual(len(drawn), sensor_stats.MAX_PLOT_POINTS + 2)
        self.assertIn([pts[1234][0], 99.0], drawn)
        self.assertIn([pts[3456][0], 1.0], drawn)
        self.assertEqual((drawn[0][0], drawn[-1][0]), (pts[0][0], pts[-1][0]))
        self.assertEqual(drawn, sorted(drawn, key=lambda p: p[0]))

    def test_short_series_are_not_thinned(self):
        pts = points([1, 2, 3])
        self.assertEqual(sensor_stats.plot_segments(pts, 1000, 1004), ([[[1000, 1.0], [1002, 2.0], [1004, 3.0]]], False))

    def test_range_ends_at_the_newest_reading_and_statistics_use_all_points(self):
        series = [{"sensor": "VIN_001", "kind": "soil_moisture", "gateway": "G", "digits": 1,
                   "points": points([10 + i % 30 for i in range(2000)])}]
        newest = series[0]["points"][-1][0]
        got = sensor_stats.build_history(series, newest, "300")
        self.assertEqual((got["from"], got["to"]), (newest - 300, newest))
        self.assertEqual(got["series"][0]["stats"]["count"], 151)
        everything = sensor_stats.build_history(series, newest, "all")
        one = everything["series"][0]
        self.assertEqual((everything["from"], one["stats"]["count"], one["thinned"]), (1000, 2000, True))
        silent = sensor_stats.build_history(series, newest + 4000, "300")["series"][0]    # others are newer
        self.assertEqual((silent["segments"], silent["stats"]["count"]), ([], 0))
        self.assertEqual(sensor_stats.build_history([], None, "all")["series"], [])
        with self.assertRaises(ValueError):
            sensor_stats.build_history(series, newest, "60")

    def test_parse_key(self):
        self.assertEqual(sensor_stats.parse_key("VIN_001|soil_moisture"), ("VIN_001", "soil_moisture"))
        for bad in ("VIN_001", "|power", "A|nothing", "x" * 65 + "|power"):
            with self.assertRaises(ValueError, msg=bad):
                sensor_stats.parse_key(bad)


class HistoryEndpointTest(unittest.TestCase):
    def test_history_from_the_chain(self):
        kupo, tip = FakeKupo(), FakeTip()
        kupo.add(4990, "t1", vineyard_obj(rows=[[0, 345, 1], [2, 355, 2]]))
        kupo.add(4991, "t2", solar_obj(), owner=ADDR_X)             # a stranger: hidden with only_listed
        rd = reader.Reader(kupo, tip, gateways=SITES, clock=FakeClock(NOW), log=lambda m: None, only_listed=True)
        rd.poll_tip()
        rd.poll_once()
        query = urllib.parse.urlencode([("range", "all"), ("sensor", "VIN_001|soil_moisture"),
                                        ("sensor", "SOL_001|power"), ("sensor", "NOBODY|power")])
        with serving(rd) as base:
            got = get_json(base + "/api/history?" + query)
            self.assertEqual([s["key"] for s in got["series"]], ["VIN_001|soil_moisture"])
            one = got["series"][0]
            self.assertEqual(one["segments"], [[[1760000100, 34.5], [1760000102, 35.5]]])
            self.assertEqual((one["unit"], one["gateway"], one["normal"], one["stats"]["average"]),
                             ("%", "AGR-MEN-01", [10.0, 60.0], 35.0))
            seven = "&".join("sensor=A%d%%7Cpower" % i for i in range(7))
            for bad in ("range=all", "range=bad&sensor=A%7Cpower", "range=all&sensor=A", "range=all&" + seven):
                self.assertEqual(status_of(base + "/api/history?" + bad), 400, bad)


# ---------------------------------------------------------------- the comparison in the page

COMPARE_START = "// ---- record comparison"
COMPARE_END = "// ---- end of record comparison"
COMPARE_CASES = """
var chain = {gateway: "G", batch_no: 1, readings: [
  {sensor: "VIN_001", kind: "soil_moisture", scale: 10, ts: 36000, value: 234, seq: 1, unit: "%"},
  {sensor: "VIN_001", kind: "soil_moisture", scale: 10, ts: 36002, value: 235, seq: 2, unit: "%"},
  {sensor: "VIN_002", kind: "temperature", scale: 100, ts: 36001, value: 2150, seq: 1, unit: "C"}]};
function copy(change) { var c = JSON.parse(JSON.stringify(chain)); if (change) change(c); return c; }
function run(c) { var r = compareRecords(chain, c); r.texts = r.differences.map(differenceText); delete r.differences; return r; }
console.log(JSON.stringify({
  same: run(copy()),
  reordered: run(copy(function (c) { c.readings.reverse(); })),
  changed: run(copy(function (c) { c.readings[0].value = 284; })),
  time: run(copy(function (c) { c.readings[2].ts = 36009; })),
  missing: run(copy(function (c) { c.readings.pop(); })),
  extra: run(copy(function (c) { c.readings.push({sensor: "X", kind: "power", scale: 10, ts: 36000, value: 10, seq: 9, unit: "kW"}); })),
  twice: run(copy(function (c) { c.readings.push(c.readings[1]); })),
  header: run(copy(function (c) { c.batch_no = 2; })),
  original: chain.readings.map(function (r) { return r.value; })}));
"""


ADDRESS_START = "// ---- address"
ADDRESS_END = "// ---- end of address"
ADDRESS_CONSTANTS = ("MODES", "RANGES", "MAX_PICKS", "SENSOR_KEY")     # constants of the page that the block uses
ADDRESS_CASES = """
var out = {};
["", "#AGRI_001%7Ctemperature", "#AGRI_001|temperature", "#r=300", "#s=A%7Cpower,,B%7Cvoltage&r=all", "#m=all",
 "#m=all&s=A%7Cpower&r=300", "#m=compare", "#m=other", "#nonsense", "#s=&r=7"].forEach(function (h) { out[h] = readHash(h); });
var picks = ["A|power", null, "B|voltage"];
out.written = writeHash(picks, "300", "all");
out.again = readHash(out.written);
out.nothingChosen = writeHash(null, "1800", "compare");
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class PageAddressTest(unittest.TestCase):
    """The view (All sensors / Compare) and the selection in the address: the functions of page.html, run with node."""

    @classmethod
    def setUpClass(cls):
        with open(PAGE, encoding="utf-8") as f:
            page = f.read()
        constants = "".join(re.search(r"^  var %s = .*$" % name, page, re.M).group(0) + "\n"
                            for name in ADDRESS_CONSTANTS)
        block = page[page.index(ADDRESS_START):page.index(ADDRESS_END)]
        done = subprocess.run([shutil.which("node"), "-e", constants + block + ADDRESS_CASES], capture_output=True,
                              text=True, timeout=30, encoding="utf-8")
        if done.returncode != 0:
            raise AssertionError(done.stderr)
        cls.got = json.loads(done.stdout)

    def read(self, address):
        r = self.got[address]
        return r["mode"], r["picks"], r["range"]

    def test_no_address(self):
        self.assertEqual(self.read(""), (None, None, None))             # the page then shows All sensors
        self.assertEqual(self.read("#nonsense"), (None, None, None))
        self.assertEqual(self.read("#m=other"), (None, None, None))

    def test_old_links_open_compare(self):
        for old in ("#AGRI_001%7Ctemperature", "#AGRI_001|temperature"):
            self.assertEqual(self.read(old), ("compare", ["AGRI_001|temperature"], None))
        self.assertEqual(self.read("#r=300"), ("compare", None, "300"))
        self.assertEqual(self.read("#s=A%7Cpower,,B%7Cvoltage&r=all"), ("compare", ["A|power", None, "B|voltage"], "all"))
        self.assertEqual(self.read("#s=&r=7"), (None, None, None))

    def test_the_view_is_kept(self):
        self.assertEqual(self.read("#m=all"), ("all", None, None))
        self.assertEqual(self.read("#m=all&s=A%7Cpower&r=300"), ("all", ["A|power"], "300"))
        self.assertEqual(self.read("#m=compare"), ("compare", None, None))

    def test_written_and_read_again(self):
        self.assertEqual(self.got["written"], "#m=all&s=A%7Cpower,,B%7Cvoltage&r=300")
        self.assertEqual(self.read("again"), ("all", ["A|power", None, "B|voltage"], "300"))
        self.assertEqual(self.got["nothingChosen"], "#m=compare&r=1800")


class PageSensorsTest(unittest.TestCase):
    def test_two_views_with_all_sensors_first(self):
        with open(PAGE, encoding="utf-8") as f:
            page = f.read()
        self.assertIn('data-mode="all">All sensors</button>', page)
        self.assertIn('data-mode="compare">Compare</button>', page)
        self.assertIn('var DEFAULT_MODE = "all";', page)
        # the switch and the time range are in one bar that stays in sight while the view scrolls
        bar = page[page.index('<div class="s-bar">'):page.index('<div id="s-all">')]
        self.assertIn('id="s-mode"', bar)
        self.assertIn('id="s-ranges"', bar)
        self.assertRegex(page, r"\.s-bar \{ position: sticky; top: 0;")
        self.assertNotIn('id="chartbox"', page)

    def page(self):
        with open(PAGE, encoding="utf-8") as f:
            return f.read()

    def test_a_click_on_a_card_shows_that_one_sensor_on_the_same_page(self):
        page = self.page()
        self.assertIn('id="s-one"', page)                        # the graph and numbers of the one sensor, above the sites
        self.assertIn('selectOne(card.getAttribute("data-key"))', page)
        self.assertNotIn('openInCompare(card.getAttribute', page)   # a card no longer jumps to Compare
        self.assertIn('id="o-compare"', page)                    # ... but there is a button for it

    def test_every_site_is_a_block_of_its_own(self):
        page = self.page()
        self.assertIn('class=\\"site-block "', page)             # All sensors
        self.assertIn('class=\\"pick-group "', page)             # the list of Compare
        self.assertRegex(page, r"\.site-block \{[^}]*border-top: 5px solid var\(--sector\)")

    def test_text_sizes_of_sensors_trust_and_details(self):
        """Text is 16 px, tables and labels 15 px at least (the Overview is not in this part of the style sheet)."""
        page = self.page()
        css = page[page.index("/* ---- Sensors, Trust and Details"):page.index("  .empty { color")]
        sizes = [int(float(n)) for n in re.findall(r"font-size: ([\d.]+)px", css)]
        self.assertGreater(len(sizes), 30)
        self.assertGreaterEqual(min(sizes), 15)
        self.assertIn(":is(#tab-sensors, #tab-trust, #tab-details) { font-size: 16px;", css)


class PageTrustTest(unittest.TestCase):
    def test_the_list_text_says_only_what_is_true(self):
        """KNOWN-ISSUES.md item 2: the contract refuses only the receipt; the data of a refused gateway can still be on the chain."""
        with open(PAGE, encoding="utf-8") as f:
            page = f.read()
        self.assertNotIn("never reaches the chain", page.split("<h2>Who may send data?</h2>")[1].split("</section>")[0])
        self.assertIn("Only gateways on the list get a receipt from the contract", page)
        for false_text in ("its data is refused", "its data is accepted", "nothing reaches the chain"):
            self.assertNotIn(false_text, page)

    def test_the_check_panel_changes_the_real_copy_and_says_so(self):
        with open(PAGE, encoding="utf-8") as f:
            page = f.read()
        self.assertIn("This changes the gateway's saved copy on its disk. The blockchain keeps the original, and Check shows the difference.", page)
        self.assertIn('"/api/tamper"', page)
        for gone in ("changeOneValue", "in this browser only", '"Reset"'):
            self.assertNotIn(gone, page)
        for kept in ('"Restore"', "Restore all"):
            self.assertIn(kept, page)


class PageStatusTest(unittest.TestCase):
    """The page says "final / waiting" once as totals; a single sensor or record is flagged only when something is
    wrong."""

    def test_no_badges_for_the_normal_case(self):
        with open(PAGE, encoding="utf-8") as f:
            page = f.read()
        for gone in ('"Live")', '"not final yet"', '"b-ok", "final"', ">Pending<", ">Permanent<"):
            self.assertNotIn(gone, page)
        for kept in ('"b-warn", "Silent"', '"b-bad", "Out of range"', '"b-bad", "Rolled back"', '"unknown signer"'):
            self.assertIn(kept, page)


WALLET_CASES = """
var low = {state: "low", text: "the wallet is low", command: "run-me"};
var empty = {state: "empty", text: "the wallet is empty", command: "run-me"};
console.log(JSON.stringify({
  none: [walletTrouble(null), walletTrouble(undefined), walletTrouble({state: "ok", text: null})],
  low: walletTrouble(low) !== null, empty: walletTrouble(empty) !== null,
  fine: siteMessages({wallet: null, issues: ["a"]}),
  lowFirst: siteMessages({wallet: low, issues: ["a"]}),
  emptyOnce: siteMessages({wallet: empty, issues: ["the wallet is empty", "a"]})
}));
"""

LEVEL_CASES = """
var DAY = 86400;
function w(state, ada, days) { return {state: state, ada: ada, seconds_left: days * DAY, text: "t"}; }
var gateways = [
  {name: "G1", site: "Vineyard", wallet: w("ok", 4900, 45)},
  {name: "G2", site: "Orchard", wallet: w("ok", 380, 3.4)},
  {name: "G3", site: "Solar plant", wallet: w("low", 80, 0.7)},
  {name: "G4", wallet: w("empty", 0, 0)},
  {name: "G5", site: "Substation", wallet: null}];
console.log(JSON.stringify({
  levels: [walletLevel(null), walletLevel(w("ok", 4900, 45)), walletLevel(w("ok", 499.9, 4)), walletLevel(w("ok", 500, 4)),
           walletLevel(w("low", 100, 0.9)), walletLevel(w("empty", 0, 0))],
  lines: walletWarnings(gateways),
  allGreen: walletWarnings([gateways[0], gateways[4]])}));
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class PageWalletTest(unittest.TestCase):
    """What the status line and the Sites table say about a low or empty wallet."""

    def test_messages(self):
        with open(PAGE, encoding="utf-8") as f:
            page = f.read()
        block = page[page.index("// ---- wallet: pure functions"):page.index("// ---- wallet: end")]
        done = subprocess.run([shutil.which("node"), "-e", block + WALLET_CASES], capture_output=True, text=True,
                              timeout=30, encoding="utf-8")
        self.assertEqual(done.returncode, 0, done.stderr)
        got = json.loads(done.stdout)
        self.assertEqual(got["none"], [None, None, None])          # nothing is shown while all is well
        self.assertTrue(got["low"] and got["empty"])
        self.assertEqual(got["fine"], ["a"])
        self.assertEqual(got["lowFirst"], ["the wallet is low", "a"])
        self.assertEqual(got["emptyOnce"], ["the wallet is empty", "a"])


    def test_levels_and_warning_lines(self):
        """Green, yellow (less than 500 ADA) and red (the server's "low" or "empty" = less than a day): a line only for yellow and red."""
        with open(PAGE, encoding="utf-8") as f:
            page = f.read()
        block = page[page.index("// ---- wallet: pure functions"):page.index("// ---- wallet: end")]
        done = subprocess.run([shutil.which("node"), "-e", block + LEVEL_CASES], capture_output=True, text=True,
                              timeout=30, encoding="utf-8")
        self.assertEqual(done.returncode, 0, done.stderr)
        got = json.loads(done.stdout)
        self.assertEqual(got["levels"], [None, "green", "yellow", "green", "red", "red"])
        self.assertEqual(got["lines"], [
            "Orchard is running low: 380 ADA, about 3 days left. Press Refill balances.",
            "Solar plant is almost empty: 80 ADA, less than 1 day left. Press Refill balances.",
            "G4 has no money for batches: its data does not reach the blockchain. Press Refill balances."])
        self.assertEqual(got["allGreen"], [])

    def test_the_refill_box_is_not_shown_when_there_was_nothing_to_do(self):
        with open(PAGE, encoding="utf-8") as f:
            page = f.read()
        self.assertIn('r.state === "unneeded"', page)


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class PageComparisonTest(unittest.TestCase):
    """Runs the comparison functions of page.html (the block between the two markers) with node."""

    @classmethod
    def setUpClass(cls):
        with open(PAGE, encoding="utf-8") as f:
            page = f.read()
        block = page[page.index(COMPARE_START):page.index(COMPARE_END)]
        done = subprocess.run([shutil.which("node"), "-e", block + COMPARE_CASES], capture_output=True, text=True,
                              timeout=30, encoding="utf-8")
        if done.returncode != 0:
            raise AssertionError(done.stderr)
        cls.got = json.loads(done.stdout)

    def result(self, name):
        r = self.got[name]
        return r["ok"], r["matched"], r["total"], r["extra"], r["texts"]

    def test_equal(self):
        self.assertEqual(self.result("same"), (True, 3, 3, 0, []))
        self.assertEqual(self.result("reordered"), (True, 3, 3, 0, []))

    def test_changed_value_and_time(self):
        self.assertEqual(self.result("changed"), (False, 2, 3, 0, [
            "Sensor VIN_001 (soil moisture), 10:00:00 UTC: copy says 28.4 %, blockchain says 23.4 %"]))
        self.assertEqual(self.result("time")[4], [
            "Sensor VIN_002 (temperature), 10:00:01 UTC: copy says time 10:00:09, blockchain says 10:00:01"])

    def test_missing_and_extra(self):
        self.assertEqual(self.result("missing"), (False, 2, 3, 0, [
            "Sensor VIN_002 (temperature), 10:00:01 UTC: missing in the copy, blockchain says 21.50 C"]))
        self.assertEqual(self.result("extra"), (False, 3, 3, 1, [
            "Sensor X (power), 10:00:00 UTC: copy says 1.0 kW, the blockchain has no such reading"]))
        self.assertEqual(self.result("twice")[:4], (False, 3, 3, 1))

    def test_header(self):
        self.assertEqual(self.result("header"), (False, 3, 3, 0, ["Record number: copy says 2, blockchain says 1"]))



# ---------------------------------------------------------------- the failure buttons (control.py, POST /api/control)

SITE = "AGR-MEN-01"


class Outbox:
    """Writes the files of a gateway's outbox, as gateway.py does."""

    def __init__(self, folder):
        self.folder, self.number = folder, 0
        os.makedirs(os.path.join(folder, "dead"))

    @staticmethod
    def reading(seq, sensor_id="VIN_001"):
        return {"sensor_id": sensor_id, "seq": seq, "ts": 1760000000 + seq, "kind": "soil_moisture", "value": 345,
                "scale": 10}

    def batch(self, seqs, status="pending", sensor_id="VIN_001"):
        """A batch file with these readings and this status; returns its path."""
        self.number += 1
        data = layout.dump(layout.build_batch(SITE, self.number, [self.reading(n, sensor_id) for n in seqs]))
        path = os.path.join(self.folder, "batch-%06d-%s.json" % (self.number, layout.batch_hash(data)))
        with open(path, "wb") as f:
            f.write(data)
        self.set(path, status)
        return path

    @staticmethod
    def set(path, status):
        with open(path + ".status", "w") as f:
            f.write(status)

    def bury(self, path):
        """Move a batch to dead/ (refused by the contract)."""
        os.replace(path, os.path.join(self.folder, "dead", os.path.basename(path)))
        os.remove(path + ".status")

    def buffer(self, seqs, cut_line=False):
        with open(os.path.join(self.folder, "buffer.jsonl"), "w") as f:
            f.write("".join(json.dumps(self.reading(n)) + "\n" for n in seqs))
            if cut_line:
                f.write('{"sensor_id":"VIN_001","se')


def keys(*seqs, sensor_id="VIN_001"):
    return {(sensor_id, n) for n in seqs}


class ControlCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="control-test-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.flags = os.path.join(self.dir, "control")             # does not exist yet
        self.outbox = Outbox(os.path.join(self.dir, "outboxC"))
        self.clock, self.on_chain = FakeClock(NOW), {}
        self.controls = self.make()

    def make(self):
        return control.Controls(self.flags, SITES, {SITE: self.outbox.folder}, self.chain, self.clock)

    def chain(self, site):
        return {sensor_id: set(numbers) for sensor_id, numbers in self.on_chain.items()} if site == SITE else {}

    def arrive(self, *seqs):
        self.on_chain.setdefault("VIN_001", set()).update(seqs)

    def backlog(self):
        return self.controls.report(SITE)["backlog"]


class GatewayFilesTest(ControlCase):
    def test_waiting_are_the_buffer_and_the_pending_batches(self):
        self.outbox.batch([1, 2], "final")
        self.outbox.batch([3, 4], "settling")
        self.outbox.batch([5], "sent")
        self.outbox.batch([6, 7], "pending")
        self.outbox.batch([8], "pending 12")
        self.outbox.bury(self.outbox.batch([9]))
        self.outbox.buffer([10, 11], cut_line=True)
        files = control.GatewayFiles(self.outbox.folder)
        self.assertEqual(files.waiting(), keys(6, 7, 8, 10, 11))
        self.assertEqual(files.refused(), keys(9))

    def test_a_batch_that_goes_back_to_pending_counts_again(self):
        path = self.outbox.batch([1], "settling")
        files = control.GatewayFiles(self.outbox.folder)
        self.assertEqual(files.waiting(), set())
        self.outbox.set(path, "pending")                       # its block was replaced
        self.assertEqual(files.waiting(), keys(1))
        self.outbox.set(path, "final")
        self.assertEqual(files.waiting(), set())

    def test_a_reading_in_the_buffer_and_in_a_batch_counts_once(self):
        self.outbox.batch([1, 2])
        self.outbox.buffer([1, 2, 3])
        self.assertEqual(control.GatewayFiles(self.outbox.folder).waiting(), keys(1, 2, 3))

    def test_no_outbox(self):
        self.assertIsNone(control.GatewayFiles(os.path.join(self.dir, "nowhere")).waiting())


class CountMissingTest(unittest.TestCase):
    def test_all_there(self):
        self.assertEqual(control.count_missing(keys(5, 6, 7), {"VIN_001": 4}, {"VIN_001": {1, 4, 5, 6, 7, 8}}), 0)

    def test_holes_inside_and_before_the_held_readings(self):
        chain = {"VIN_001": {4, 7, 9}}
        self.assertEqual(control.count_missing(keys(7, 8, 9), {"VIN_001": 4}, chain), 3)        # 5, 6 and 8
        self.assertEqual(control.count_missing(keys(7, 8, 9), {}, chain), 1)                    # 8

    def test_a_restarted_sensor_is_no_gap(self):
        self.assertEqual(control.count_missing(keys(5000001), {"VIN_001": 4}, {"VIN_001": {4, 5000001}}), 0)

    def test_every_sensor_is_checked(self):
        held = keys(1, 2) | keys(11, 12, sensor_id="VIN_002")
        self.assertEqual(control.count_missing(held, {}, {"VIN_001": {1, 2}}), 2)


class ControlsTest(ControlCase):
    def test_flags_are_written_and_removed(self):
        for action, name, there in (("stop-sensors", SITE + ".sensors-stopped", True),
                                    ("disconnect", SITE + ".offline", True),
                                    ("resume-sensors", SITE + ".sensors-stopped", False),
                                    ("reconnect", SITE + ".offline", False),
                                    ("reconnect", SITE + ".offline", False)):        # twice does no harm
            self.controls.apply(SITE, action)
            self.assertEqual(os.path.exists(os.path.join(self.flags, name)), there, action)

    def test_only_known_sites_and_actions(self):
        for site, action in (("../x", "disconnect"), ("GW01", "disconnect"), (None, "disconnect"), (SITE, "explode"),
                             (SITE, None), ([SITE], "disconnect"), (SITE, ["disconnect"])):
            with self.assertRaises(ValueError, msg=(site, action)):
                self.controls.apply(site, action)
        self.assertFalse(os.path.exists(self.flags))

    def test_from_the_disconnect_until_all_have_arrived(self):
        self.arrive(1, 2)
        self.controls.apply(SITE, "disconnect")
        self.outbox.buffer([3])
        self.assertEqual(self.controls.report(SITE)["waiting"], 1)
        first = self.outbox.batch([3, 4])
        second = self.outbox.batch([5, 6])
        self.outbox.buffer([7])
        now = self.controls.report(SITE)
        self.assertEqual((now["offline"], now["waiting"], now["backlog"]), (True, 5, None))
        self.controls.apply(SITE, "reconnect")
        self.assertEqual(self.backlog(), {"state": "sending", "total": 5, "waiting": 5, "missing": 0, "refused": 0})
        self.outbox.set(first, "settling")
        self.outbox.batch([8])                       # made after the reconnect: not one of those that waited
        self.assertEqual((self.backlog()["state"], self.backlog()["waiting"]), ("sending", 3))
        self.outbox.set(second, "settling")
        self.outbox.buffer([])
        self.outbox.batch([7], "settling")
        self.arrive(3, 4, 5, 6)                      # the page has not seen the last one yet
        self.assertEqual((self.backlog()["state"], self.backlog()["missing"]), ("checking", 1))
        self.arrive(7)
        self.assertEqual(self.backlog(), {"state": "arrived", "total": 5, "waiting": 0, "missing": 0, "refused": 0})
        self.clock.t += control.ARRIVED_SHOWN_S - 1
        self.assertEqual(self.backlog()["state"], "arrived")
        self.clock.t += 1
        self.assertIsNone(self.backlog())

    def disconnect_and_send(self, seqs, status="settling"):
        """Disconnect, let these readings wait, reconnect, and let the gateway send them."""
        self.controls.apply(SITE, "disconnect")
        path = self.outbox.batch(seqs)
        self.controls.report(SITE)
        self.controls.apply(SITE, "reconnect")
        self.outbox.set(path, status)
        return path

    def test_arrived_is_not_said_while_a_number_is_missing(self):
        self.arrive(1)
        self.disconnect_and_send([3, 4])             # 2 never reached the gateway
        self.arrive(3, 4)
        self.assertEqual((self.backlog()["state"], self.backlog()["missing"]), ("checking", 1))
        self.clock.t += control.MISSING_AFTER_S
        self.assertEqual((self.backlog()["state"], self.backlog()["missing"]), ("missing", 1))
        self.clock.t += 3600
        self.assertEqual(self.backlog()["state"], "missing")                    # it stays until it is there
        self.arrive(2)
        self.assertEqual(self.backlog()["state"], "arrived")

    def test_refused_readings_are_said_at_once(self):
        path = self.disconnect_and_send([1, 2], "pending")
        self.outbox.bury(path)
        got = self.backlog()
        self.assertEqual((got["state"], got["refused"], got["missing"]), ("missing", 2, 2))
        self.disconnect_and_send([3])                # a new disconnect starts afresh, without the refused ones
        self.arrive(3)
        self.assertEqual((self.backlog()["state"], self.backlog()["total"]), ("arrived", 1))

    def test_a_second_disconnect_while_catching_up_keeps_following_the_first_readings(self):
        self.controls.apply(SITE, "disconnect")
        first = self.outbox.batch([1])
        self.controls.report(SITE)
        self.controls.apply(SITE, "reconnect")
        self.controls.apply(SITE, "disconnect")
        self.outbox.batch([2])
        self.assertEqual(self.controls.report(SITE)["waiting"], 2)
        self.controls.apply(SITE, "reconnect")
        self.assertEqual(self.backlog()["total"], 2)
        self.outbox.set(first, "settling")

    def test_nothing_waited(self):
        self.controls.apply(SITE, "disconnect")
        self.controls.apply(SITE, "reconnect")
        self.assertIsNone(self.backlog())

    def test_a_restarted_server_looks_at_the_files_again(self):
        self.controls.apply(SITE, "disconnect")
        self.outbox.batch([1, 2])
        again = self.make()
        self.assertEqual(again.report(SITE)["waiting"], 2)
        os.remove(os.path.join(self.flags, SITE + ".offline"))     # removed by hand
        self.assertEqual(again.report(SITE)["backlog"]["state"], "sending")

    def test_the_count_is_unknown_without_an_outbox(self):
        self.controls.apply("ENE-LUG-01", "disconnect")
        now = self.controls.report("ENE-LUG-01")
        self.assertEqual((now["offline"], now["waiting"]), (True, None))
        self.controls.apply("ENE-LUG-01", "reconnect")
        self.assertIsNone(self.controls.report("ENE-LUG-01")["backlog"])      # nothing is claimed

    def test_resuming_and_quiet(self):
        self.assertFalse(control.is_quiet(self.controls.report(SITE)))
        self.controls.apply(SITE, "resume-sensors")                           # they were not stopped
        self.assertFalse(self.controls.report(SITE)["resuming"])
        self.controls.apply(SITE, "stop-sensors")
        self.assertTrue(control.is_quiet(self.controls.report(SITE)))
        self.controls.apply(SITE, "resume-sensors")
        self.assertTrue(self.controls.report(SITE)["resuming"])
        self.assertTrue(control.is_quiet(self.controls.report(SITE)))
        self.clock.t += control.RESUME_GRACE_S
        self.assertFalse(control.is_quiet(self.controls.report(SITE)))
        self.disconnect_and_send([1])
        self.assertTrue(control.is_quiet(self.controls.report(SITE)))         # catching up
        self.arrive(1)
        self.assertFalse(control.is_quiet(self.controls.report(SITE)))


def post(url, body, header=True, raw=None):
    """POST /api/control; returns (status code, decoded answer or None)."""
    headers = {"Content-Type": "application/json"}
    if header:
        headers[server.CONTROL_HEADER] = "1"
    data = raw if raw is not None else json.dumps(body).encode()
    request = urllib.request.Request(url + "/api/control", data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=5) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        e.close()
        return e.code, None


class ControlEndpointTest(ControlCase):
    def setUp(self):
        super().setUp()
        self.rd = reader.Reader(FakeKupo(), FakeTip(), gateways=SITES, clock=self.clock, log=lambda m: None)

    def test_a_button_through_the_server(self):
        with serving(self.rd, controls=self.controls) as url:
            code, answer = post(url, {"site": SITE, "action": "stop-sensors"})
            self.assertEqual((code, answer["site"], answer["control"]["sensors_stopped"]), (200, SITE, True))
            self.assertTrue(os.path.exists(os.path.join(self.flags, SITE + ".sensors-stopped")))
            rows = {g["name"]: g for g in get_json(url + "/api/state")["gateways"]}
            self.assertTrue(rows[SITE]["control"]["sensors_stopped"])
            self.assertFalse(rows["ENE-LUG-01"]["control"]["sensors_stopped"])

    def test_what_is_refused(self):
        good = {"site": SITE, "action": "disconnect"}
        with serving(self.rd, controls=self.controls) as url:
            self.assertEqual(post(url, good, header=False)[0], 403)
            for body in ({"site": "nobody", "action": "disconnect"}, {"site": SITE, "action": "stop"}, [SITE], {},
                         {"site": {"a": 1}, "action": "disconnect"}):
                self.assertEqual(post(url, body)[0], 400, body)
            self.assertEqual(post(url, None, raw=b"not json")[0], 400)
            self.assertEqual(post(url, None, raw=b" " * (server.CONTROL_MAX_BODY + 1))[0], 400)
            self.assertEqual(status_of(url + "/api/control?site=%s&action=disconnect" % SITE), 404)   # not by GET
            preflight = urllib.request.Request(url + "/api/control", method="OPTIONS")
            self.assertEqual(status_of(preflight), 501)          # so no other web site can send the header
        self.assertFalse(os.path.exists(self.flags))

    def test_a_flag_that_cannot_be_written(self):
        with open(self.flags, "w") as f:
            f.write("a file where the folder should be")
        with serving(self.rd, controls=self.controls) as url:
            self.assertEqual(post(url, {"site": SITE, "action": "disconnect"})[0], 500)

    def test_without_a_control_folder_there_are_no_buttons(self):
        with serving(self.rd) as url:
            self.assertEqual(post(url, {"site": SITE, "action": "disconnect"})[0], 404)
            self.assertNotIn("control", get_json(url + "/api/state")["gateways"][0])

    def test_the_options_of_the_server(self):
        done = subprocess.run([sys.executable, os.path.join(server.HERE, "server.py"), "--help"],
                              capture_output=True, text=True, timeout=30)
        self.assertIn("--control-dir", done.stdout)
        self.assertEqual(server.parse_site_outbox("A=/tmp/x=y"), ("A", "/tmp/x=y"))
        for bad in ("A", "=x", "A="):
            with self.assertRaises(argparse.ArgumentTypeError):
                server.parse_site_outbox(bad)


# ---- end to end: the real sensor.py and gateway.py, the real server handler, a chain that is a folder

SUBMIT = """import os, shutil, sys, time
time.sleep(0.05)
name = os.path.basename(sys.argv[1])
shutil.copy(sys.argv[1], os.path.join(sys.argv[2], name + ".tmp"))
os.replace(os.path.join(sys.argv[2], name + ".tmp"), os.path.join(sys.argv[2], name))
"""


class ButtonsEndToEndTest(unittest.TestCase):
    """Stop and resume the sensors, disconnect and reconnect: no reading is lost, and the page is told the truth."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="buttons-test-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.flags, self.outbox, self.chain_dir = (os.path.join(self.dir, n) for n in ("control", "outbox", "chain"))
        os.makedirs(self.chain_dir)
        self.kupo, self.mined, self.stop = FakeKupo(), set(), threading.Event()
        self.rd = reader.Reader(self.kupo, FakeTip(), gateways=SITES, log=lambda m: None, silent_after=2)
        self.controls = control.Controls(self.flags, SITES, {SITE: self.outbox}, self.rd.sequence_numbers)

    def mine(self):
        """The chain: every batch file in chain_dir becomes a transaction; the reader reads it."""
        for name in sorted(os.listdir(self.chain_dir)):
            if name.endswith(".json") and name not in self.mined:
                self.mined.add(name)
                with open(os.path.join(self.chain_dir, name), "rb") as f:
                    obj = json.loads(f.read())
                self.kupo.add(5000 + len(self.mined), "tx" + name, obj)
        self.rd.poll_once()

    def start(self, args):
        proc = subprocess.Popen([sys.executable] + args, cwd=server.HERE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc

    def start_site(self):
        """The gateway and the sensors of the vineyard, started with the flag files that sites.sh gives them."""
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        submit = os.path.join(self.dir, "submit.py")
        with open(submit, "w") as f:
            f.write(SUBMIT)
        command = " ".join(shlex.quote(x) for x in (sys.executable, submit, "{file}", self.chain_dir))
        gw = self.start(["gateway.py", "--B", "8", "--T", "0.3", "--listen-port", str(port), "--outbox", self.outbox,
                         "--gateway-id", SITE, "--submit", "command", "--submit-command", command, "--retry", "0.2",
                         "--max-tries", "2", "--offline-file", os.path.join(self.flags, control.OFFLINE_FLAG % SITE)])
        sensors = self.start(["sensor.py", "--sensors", "3", "--interval", "0.1", "--port", str(port), "--prefix",
                              "VIN", "--seq-start", "1000",
                              "--pause-file", os.path.join(self.flags, control.SENSORS_FLAG % SITE)])
        return gw, sensors

    def wait_for(self, what, condition, seconds=30):
        end = time.time() + seconds
        while time.time() < end:
            self.mine()
            got = condition()
            if got:
                return got
            time.sleep(0.1)
        self.fail("waited %d s for: %s" % (seconds, what))

    def count_on_chain(self):
        return sum(len(numbers) for numbers in self.rd.sequence_numbers(SITE).values())

    def test_stop_resume_disconnect_reconnect(self):
        gw, sensors = self.start_site()
        with serving(self.rd, controls=self.controls) as url:
            def row():
                return [g for g in get_json(url + "/api/state")["gateways"] if g["name"] == SITE][0]
            self.wait_for("the first readings", lambda: self.count_on_chain() >= 10)

            # stop the sensors: after the last readings nothing more arrives, and that is no "issue"
            self.assertEqual(post(url, {"site": SITE, "action": "stop-sensors"})[0], 200)
            self.wait_for("the sensors to fall silent", lambda: row()["sensors_live"] == 0)
            stopped_at = self.count_on_chain()
            time.sleep(0.8)
            self.mine()
            self.assertEqual(self.count_on_chain(), stopped_at)
            self.assertEqual(row()["issues"], [])
            post(url, {"site": SITE, "action": "resume-sensors"})
            self.wait_for("new readings", lambda: self.count_on_chain() >= stopped_at + 10)

            # disconnect: the readings wait at the gateway, none reaches the chain
            post(url, {"site": SITE, "action": "disconnect"})
            time.sleep(0.6)                      # a submit that was under way ends
            self.mine()
            offline_at = len(self.mined)
            waiting = self.wait_for("40 waiting readings",
                                    lambda: (row()["control"]["waiting"] or 0) >= 40 and row()["control"]["waiting"])
            self.assertEqual(len(self.mined), offline_at)
            self.assertFalse(os.path.isdir(os.path.join(self.outbox, "dead")))   # --max-tries 2 was not used up

            post(url, {"site": SITE, "action": "reconnect"})
            seen = []
            def arrived():
                backlog = row()["control"]["backlog"]
                seen.append(backlog)
                return backlog and backlog["state"] == "arrived" and backlog
            done = self.wait_for("all of them on the chain", arrived)
            self.assertGreaterEqual(done["total"], waiting)
            left = [b["waiting"] for b in seen if b["state"] == "sending"]
            self.assertEqual(left, sorted(left, reverse=True))              # it counts down
            self.assertNotIn("missing", [b["state"] for b in seen])
            sensors.send_signal(signal.SIGTERM)
            sensors.wait(timeout=20)
            gw.send_signal(signal.SIGTERM)
            gw.wait(timeout=30)
        self.mine()
        numbers = self.rd.sequence_numbers(SITE)
        self.assertEqual(sorted(numbers), ["VIN_001", "VIN_002", "VIN_003"])
        for sensor_id, found in numbers.items():         # every number from the first to the last: nothing lost
            self.assertEqual(sorted(found), list(range(1000, max(found) + 1)), sensor_id)
        self.assertEqual(control.GatewayFiles(self.outbox).waiting(), set())


# ---- sites.sh gives the programs the flag files, and keeps the batches that wait over a restart

DEMO = os.path.join(server.HERE, "..", "demo")


class SitesButtonsTest(unittest.TestCase):
    def dry_run(self, command):
        env = dict(os.environ, CHAIN_HOST="local")
        done = subprocess.run(["bash", os.path.join(DEMO, "sites.sh"), command, "--dry-run"], capture_output=True,
                              text=True, timeout=60, env=env)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout

    def test_start_gives_every_program_its_flag_file(self):
        out = self.dry_run("start")
        self.assertIn("rm -f /tmp/sites-logs/control/*", out)
        self.assertLess(out.index("rm -f /tmp/sites-logs/control/*"), out.index("server.py"))
        # the commands are printed quoted (printf %q): without the backslashes they read as they run
        plain = out.replace("\\", "")
        self.assertIn("--control-dir /tmp/sites-logs/control", plain)
        for letter, site in zip("CDEF", ("AGR-MEN-01", "AGR-MAG-01", "ENE-LUG-01", "ENE-BEL-01")):
            self.assertIn("--site-outbox %s=/tmp/sites-run-<time>/outbox%s" % (site, letter), plain)
            self.assertIn("--offline-file /tmp/sites-logs/control/" + control.OFFLINE_FLAG % site, plain)
            self.assertIn("--pause-file /tmp/sites-logs/control/" + control.SENSORS_FLAG % site, plain)

    def test_stop_clears_the_buttons_before_the_processes_stop(self):
        out = self.dry_run("stop")
        self.assertLess(out.index("rm -f /tmp/sites-logs/control/*"), out.index("stop-all"))

    def test_the_leader_demo_has_no_buttons(self):
        with open(os.path.join(DEMO, "demo.sh")) as f:
            script = f.read()
        for option in ("--control-dir", "--offline-file", "--pause-file"):
            self.assertNotIn(option, script)

    def test_unfinished_batches_of_the_last_run(self):
        """remote.sh unfinished: how many batches are not final, and whether this chain knows the run."""
        with tempfile.TemporaryDirectory() as d:
            run = os.path.join(d, "run")
            outbox = Outbox(os.path.join(run, "outboxC"))
            outbox.batch([1], "final")
            settling = outbox.batch([2], "settling")
            outbox.batch([3], "pending 4")
            outbox.bury(outbox.batch([4]))
            outbox.buffer([5])
            with open(settling + ".tx", "w") as f:
                json.dump({"txid": "ab" * 32}, f)

            class Kupo(BaseHTTPRequestHandler):
                known = []

                def do_GET(self):
                    body = json.dumps([{}] if self.path.split("@")[-1] in self.known else []).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *a):
                    pass
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), Kupo)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            self.addCleanup(httpd.server_close)
            self.addCleanup(httpd.shutdown)

            def ask(folder):
                env = dict(os.environ, REMOTE_LOGDIR=os.path.join(d, "logs"))
                done = subprocess.run(["bash", os.path.join(DEMO, "remote.sh"), "unfinished", folder,
                                       "http://127.0.0.1:%d" % httpd.server_address[1]],
                                      capture_output=True, text=True, timeout=30, env=env)
                self.assertEqual(done.returncode, 0, done.stderr)
                return done.stdout.strip()
            self.assertEqual(ask(run), "3 no")                    # settling, pending and the buffer; another chain
            Kupo.known.append("ab" * 32)
            self.assertEqual(ask(run), "3 yes")
            self.assertEqual(ask(os.path.join(d, "gone")), "0 no")


# ---------------------------------------------------------------- the refill button (refill.py, POST /api/refill)

ADA = 1000000
SITE_NAMES = {"addr_vin": "Vineyard", "addr_sol": "Solar plant"}


class FakeWalletKupo:
    """Kupo as far as Wallets asks: the coins of an address. A wallet holds one coin to pay with and the collateral coin."""

    def __init__(self, ada_by_address):
        self.coins = {a: [{"value": {"coins": ada * ADA + 2 * ADA, "assets": {}}},
                          {"value": {"coins": reader.COLL_LOVELACE, "assets": {}}}] for a, ada in ada_by_address.items()}
        self.unreadable = set()

    def add_coin(self, address, ada):
        self.coins[address].append({"value": {"coins": ada * ADA, "assets": {}}})

    def _get(self, path):
        address = path.split("/matches/")[1].split("?")[0]
        if address in self.unreadable:
            raise OSError("kupo is down")
        return self.coins[address], {}


class RefillCase(unittest.TestCase):
    """A Refill with a stand-in for the top-up script and a fake Kupo; the clock only moves when it sleeps."""

    def setUp(self):
        self.kupo = FakeWalletKupo({"addr_vin": 1203, "addr_sol": 4900})
        self.wallets = reader.Wallets(self.kupo, list(SITE_NAMES), log=lambda m: None)
        self.now = 1000.0
        self.logs = []
        self.script_output = ("wallet C: 1203.000000 ADA left for paying: gets 3797 ADA\n"
                              "TOPUP done: wallet(s) C, 3797.000000 ADA in all, fee 0.17 ADA (transaction ab12)")
        self.script_code = 0
        self.runs = 0

    def run_script(self):
        """The stand-in for p1-topup.sh: pays 3,797 ADA to the Vineyard wallet."""
        self.runs += 1
        if self.script_code == 0:
            self.kupo.add_coin("addr_vin", 3797)
        return self.script_code, self.script_output

    def sleep(self, seconds):
        self.now += seconds

    def make(self, runner=None):
        return refill.Refill(runner or self.run_script, self.wallets.balances, SITE_NAMES, clock=lambda: self.now,
                             sleep=self.sleep, log=self.logs.append)

    def refill(self, refiller):
        refiller.start()
        refiller.thread.join(10)
        return refiller.status()


class RefillTest(RefillCase):
    def test_a_low_wallet_is_filled_and_the_new_balance_is_shown(self):
        status = self.refill(self.make())
        self.assertEqual(status["state"], "done")
        self.assertEqual(status["message"], "Refill done.")
        self.assertEqual(status["lines"], ["Vineyard: filled up from 1,203 to 4,998 ADA", "Solar plant: 4,900 ADA, nothing added"])
        self.assertEqual(status["finished"], self.now)

    def test_nothing_to_do(self):
        self.kupo.coins = FakeWalletKupo({"addr_vin": 4900, "addr_sol": 4900}).coins
        status = self.refill(self.make(lambda: (0, "wallet C: enough, nothing to do\nTOPUP not needed: every wallet has enough")))
        self.assertEqual((status["state"], status["message"]), ("unneeded", "All wallets are full, nothing to do."))
        self.assertEqual(status["lines"], ["Vineyard: 4,900 ADA, nothing added", "Solar plant: 4,900 ADA, nothing added"])

    def test_kupo_is_behind_the_script_and_catches_up(self):
        refiller = self.make(lambda: (0, self.script_output))     # the script has paid, but Kupo shows it 6 seconds later
        shown_at = self.now + 6
        def sleep(seconds):
            self.sleep(seconds)
            if self.now >= shown_at and len(self.kupo.coins["addr_vin"]) == 2:
                self.kupo.add_coin("addr_vin", 3797)
        refiller.sleep = sleep
        status = self.refill(refiller)
        self.assertEqual(status["lines"][0], "Vineyard: filled up from 1,203 to 4,998 ADA")

    def test_kupo_never_shows_the_money_so_the_wait_ends(self):
        status = self.refill(self.make(lambda: (0, self.script_output)))
        self.assertEqual(status["state"], "done")
        self.assertGreaterEqual(self.now, 1000 + refill.KUPO_WAIT_S)
        self.assertEqual(status["lines"][0], "Vineyard: 1,203 ADA, nothing added")

    def test_the_script_fails(self):
        self.script_code = 1
        self.script_output = "wallet C: 1203 ADA left\nthe genesis wallet utxo1 is too small: 10.0 ADA, needed 3797.0 ADA"
        status = self.refill(self.make())
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["message"], "The refill did not work: the genesis wallet utxo1 is too small: 10.0 ADA, needed 3797.0 ADA")
        self.assertEqual(status["lines"][0], "Vineyard: 1,203 ADA, nothing added")

    def test_the_script_is_not_in_the_container(self):
        self.script_code = refill.SCRIPT_MISSING
        self.script_output = "bash: /tmp/p0-scripts/p1-topup.sh: No such file or directory"
        status = self.refill(self.make())
        self.assertEqual(status["state"], "failed")
        self.assertIn("sites.sh topup once", status["message"])

    def test_an_error_never_leaves_it_running(self):
        def broken():
            raise RuntimeError("no pool 1 container found")
        status = self.refill(self.make(broken))
        self.assertEqual((status["state"], status["message"]), ("failed", "The refill did not work: no pool 1 container found"))

    def test_an_unreadable_wallet_is_said(self):
        self.kupo.unreadable.add("addr_sol")
        status = self.refill(self.make())
        self.assertEqual(status["lines"][1], "Solar plant: the balance could not be read")

    def test_a_second_click_while_it_runs_starts_nothing(self):
        release = threading.Event()
        def slow():
            release.wait(10)
            return self.run_script()
        refiller = self.make(slow)
        self.assertEqual(refiller.start()["state"], "running")
        self.assertEqual(refiller.start()["state"], "running")
        release.set()
        refiller.thread.join(10)
        self.assertEqual((self.runs, refiller.status()["state"]), (1, "done"))
        self.assertEqual(refiller.start()["state"], "running")          # when it is over, the next one may start
        refiller.thread.join(10)
        self.assertEqual(self.runs, 2)

    def test_the_balances_are_read_now_and_a_failure_is_none(self):
        self.kupo.unreadable.add("addr_sol")
        self.assertEqual(self.wallets.balances(), {"addr_vin": 1203.0, "addr_sol": None})

    def test_the_numbers_are_those_of_the_script_and_of_sites_sh(self):
        with open(os.path.join(DEMO, "in-container", "p1-topup.sh")) as f:
            script = f.read()
        self.assertIn("TOPUP_BELOW=${TOPUP_BELOW:-%d000000}" % refill.TOPUP_BELOW_ADA, script)
        self.assertIn("TOPUP_TO=${TOPUP_TO:-%d000000}" % refill.TOPUP_TO_ADA, script)
        with open(os.path.join(DEMO, "sites.sh")) as f:
            self.assertIn("SCRIPTS_IN_CTR=" + os.path.dirname(refill.TOPUP_SCRIPT), f.read())


class DockerRunnerTest(unittest.TestCase):
    """docker_runner with a stand-in for the docker program: it writes down what it was asked and prints a line."""

    def run_with(self, body, timeout=10):
        """Runs the runner with a `docker` made of this shell text (the word LOG stands for the file of the arguments)."""
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "args")
            with open(os.path.join(d, "docker"), "w") as f:
                f.write("#!/bin/sh\n" + body.replace("LOG", log))
            os.chmod(os.path.join(d, "docker"), 0o755)
            path = os.environ["PATH"]
            os.environ["PATH"] = d + os.pathsep + path
            try:
                result = refill.docker_runner(lambda: "Pool-1-container", 42, "/tmp/p0n", timeout)()
            finally:
                os.environ["PATH"] = path
            if not os.path.exists(log):
                return result, []
            with open(log) as f:
                return result, f.read().split()

    def test_it_runs_the_script_of_sites_sh_in_the_container(self):
        result, args = self.run_with('echo "$@" > LOG\necho "TOPUP not needed: every wallet has enough"\n')
        self.assertEqual(result, (0, "TOPUP not needed: every wallet has enough"))
        self.assertEqual(args, ["exec", "-e", "P0_DIR=/tmp/p0n", "Pool-1-container", "bash",
                                "/tmp/p0-scripts/p1-topup.sh", "42"])

    def test_the_exit_code_and_both_outputs_come_back(self):
        result, _ = self.run_with("echo out\necho err >&2\nexit 3\n")
        self.assertEqual(result[0], 3)
        self.assertEqual(sorted(result[1].split()), ["err", "out"])

    def test_a_script_that_takes_too_long(self):
        result, _ = self.run_with("sleep 5\n", timeout=0.3)
        self.assertEqual(result[0], 124)


@contextlib.contextmanager
def serving_refill(rd, refiller):
    """Like serving(), with the refill button."""
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(rd, os.devnull, refiller=refiller))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield "http://127.0.0.1:%d" % httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()


class RefillEndpointTest(RefillCase):
    def post(self, url, header=True):
        headers = {server.CONTROL_HEADER: "1"} if header else {}
        request = urllib.request.Request(url + "/api/refill", data=b"{}", headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=5) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            e.close()
            return e.code, None

    def reader(self):
        return reader.Reader(FakeKupo(), FakeTip(), gateways=SITES, clock=FakeClock(NOW), log=lambda m: None)

    def test_the_button_starts_a_refill_and_the_state_shows_it(self):
        refiller = self.make()
        with serving_refill(self.reader(), refiller) as url:
            self.assertEqual(get_json(url + "/api/state")["refill"]["state"], "idle")
            code, answer = self.post(url)
            self.assertEqual((code, answer["state"]), (200, "running"))
            refiller.thread.join(10)
            shown = get_json(url + "/api/state")["refill"]
            self.assertEqual((shown["state"], shown["message"]), ("done", "Refill done."))
            self.assertEqual(shown["lines"][0], "Vineyard: filled up from 1,203 to 4,998 ADA")

    def test_it_needs_the_control_header(self):
        with serving_refill(self.reader(), self.make()) as url:
            self.assertEqual(self.post(url, header=False), (403, None))
        self.assertEqual(self.runs, 0)

    def test_without_the_option_there_is_no_button(self):
        with serving(self.reader()) as url:
            self.assertIsNone(get_json(url + "/api/state")["refill"])
            self.assertEqual(self.post(url), (404, None))

    def test_the_option_of_the_server_and_of_sites_sh(self):
        done = subprocess.run([sys.executable, os.path.join(server.HERE, "server.py"), "--help"],
                              capture_output=True, text=True, timeout=30)
        self.assertIn("--refill", done.stdout)
        done = subprocess.run(["bash", os.path.join(DEMO, "sites.sh"), "start", "--dry-run"], capture_output=True,
                              text=True, timeout=60, env=dict(os.environ, CHAIN_HOST="local"))
        self.assertIn("--refill", done.stdout.replace("\\", ""))


# ---------------------------------------------------------------- change the copy for real (tamper.py, POST /api/tamper)

class TamperCase(unittest.TestCase):
    """A real gateway writes and sends a batch (as in RecordCheckTest); the chain is a fake Kupo with the same bytes."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.realpath(tmp.name)
        self.outbox = os.path.join(self.root, "run-1", "outboxC")
        self.patterns = [os.path.join(self.root, "run-*", "outbox*")]
        self.side = os.path.join(self.root, "tamper")
        self.kupo = ChainKupo()
        self.txid = RecordCheckTest.send_batch(self, self.outbox)
        self.path = glob.glob(os.path.join(self.outbox, "batch-*.json"))[0]
        self.tamper = self.make()

    def make(self):
        """A Tamper on the side folder; a new one is what a restarted server has."""
        return tamper.Tamper(self.side, self.patterns, self.kupo, lambda txid: None, log=lambda m: None)

    def bytes_of(self, path=None):
        with open(path or self.path, "rb") as f:
            return f.read()

    def check(self):
        return record_check.check_record(self.txid, self.patterns, self.kupo)

    def set_status(self, word):
        with open(self.path + ".status", "w") as f:
            f.write(word)

    def chain_state(self):
        return json.dumps(self.kupo.txs, sort_keys=True)


class TamperTest(TamperCase):
    def test_change_really_changes_the_file_and_check_shows_it(self):
        original, chain_before = self.bytes_of(), self.chain_state()
        self.assertEqual(self.check()["copy"]["sha256"], self.check()["chain"]["sha256"])
        self.tamper.change(self.txid)
        got = self.check()
        self.assertNotEqual(self.bytes_of(), original)
        self.assertNotEqual(got["copy"]["sha256"], got["chain"]["sha256"])          # the two fingerprints really differ
        self.assertEqual(got["copy"]["sha256"], hashlib.sha256(self.bytes_of()).hexdigest())
        self.assertEqual(self.chain_state(), chain_before)                          # the chain is never touched
        copy, chain = got["copy"]["readings"], got["chain"]["readings"]
        different = [(a["value"], b["value"]) for a, b in zip(copy, chain) if a != b]
        self.assertEqual(different, [(chain[1]["value"] + 5 * chain[1]["scale"], chain[1]["value"])])   # the middle reading
        self.assertEqual(self.tamper.changed(), [self.txid])

    def test_the_original_is_saved_outside_the_folders_that_are_read(self):
        original = self.bytes_of()
        self.tamper.change(self.txid)
        self.assertEqual(sorted(os.listdir(self.side)), [self.txid + ".json", self.txid + ".orig"])
        self.assertEqual(self.bytes_of(os.path.join(self.side, self.txid + ".orig")), original)
        self.assertEqual(os.listdir(self.outbox).count(os.path.basename(self.path)), 1)
        self.assertEqual([f for f in os.listdir(self.outbox) if f.endswith(tamper.TMP_SUFFIX)], [])

    def test_restore_gives_back_the_same_bytes(self):
        original = self.bytes_of()
        self.tamper.change(self.txid)
        self.assertTrue(self.tamper.restore(self.txid))
        self.assertEqual(self.bytes_of(), original)
        self.assertEqual(os.listdir(self.side), [])
        self.assertEqual(self.check()["copy"]["sha256"], self.check()["chain"]["sha256"])
        self.assertIn(layout.batch_hash(original), os.path.basename(self.path))      # still what its name says

    def test_restore_of_a_copy_that_is_not_changed_does_nothing(self):
        original = self.bytes_of()
        self.assertFalse(self.tamper.restore(self.txid))
        self.assertEqual(self.bytes_of(), original)
        self.assertEqual(self.tamper.restore_all(), 0)

    def test_restore_after_a_restart_of_the_server(self):
        original = self.bytes_of()
        self.tamper.change(self.txid)
        restarted = self.make()
        self.assertEqual(restarted.changed(), [self.txid])
        self.assertTrue(restarted.restore(self.txid))
        self.assertEqual(self.bytes_of(), original)

    def test_restore_all(self):
        original = self.bytes_of()
        self.tamper.change(self.txid)
        self.assertEqual(self.make().restore_all(), 1)
        self.assertEqual(self.bytes_of(), original)
        self.assertEqual(self.tamper.changed(), [])

    def test_a_restore_that_was_cut_short_is_finished(self):
        """The file is back but the saved original is still there (the server stopped in between)."""
        original = self.bytes_of()
        self.tamper.change(self.txid)
        with open(self.path, "wb") as f:
            f.write(original)
        self.assertTrue(self.tamper.restore(self.txid))
        self.assertEqual((self.bytes_of(), os.listdir(self.side)), (original, []))

    def test_what_is_refused(self):
        original = self.bytes_of()
        with self.assertRaises(tamper.Refused):
            self.tamper.change("ab" * 32)                                             # no copy of this record
        with self.assertRaises(ValueError):
            self.tamper.change("not-a-txid")
        for word in ("pending", "pending 3"):                                          # the gateway may send it again
            self.set_status(word)
            with self.assertRaises(tamper.Refused, msg=word):
                self.tamper.change(self.txid)
        os.remove(self.path + ".status")
        with self.assertRaises(tamper.Refused):
            self.tamper.change(self.txid)
        self.set_status("settling")
        self.kupo.remove(self.txid)                                                    # not on the blockchain (any more)
        with self.assertRaises(tamper.Refused) as why:
            self.tamper.change(self.txid)
        self.assertIn("not on the blockchain", str(why.exception))
        self.assertEqual((self.bytes_of(), self.tamper.changed()), (original, []))

    def test_a_copy_that_differs_already_is_not_saved_as_an_original(self):
        different = tamper.with_one_value_higher(self.bytes_of())
        with open(self.path, "wb") as f:
            f.write(different)
        with self.assertRaises(tamper.Refused):
            self.tamper.change(self.txid)
        self.assertEqual(self.tamper.changed(), [])

    def test_a_second_change_is_refused_until_restored(self):
        self.tamper.change(self.txid)
        with self.assertRaises(tamper.Refused):
            self.tamper.change(self.txid)
        self.tamper.restore(self.txid)
        self.tamper.change(self.txid)

    def test_a_damaged_original_is_kept_and_the_file_is_not_touched(self):
        self.tamper.change(self.txid)
        changed = self.bytes_of()
        with open(os.path.join(self.side, self.txid + ".orig"), "wb") as f:
            f.write(b"damaged")
        with self.assertRaises(tamper.Refused):
            self.tamper.restore(self.txid)
        self.assertEqual((self.bytes_of(), self.tamper.changed()), (changed, [self.txid]))
        self.assertEqual(self.tamper.restore_all(), 0)                                 # logged, not raised

    def test_only_one_value_changes_and_the_layout_stays(self):
        original = self.bytes_of()
        changed = tamper.with_one_value_higher(original)
        before, after = layout.decode_batch(json.loads(original)), layout.decode_batch(json.loads(changed))
        self.assertEqual([i for i, (a, b) in enumerate(zip(before, after)) if a != b], [len(before) // 2])
        self.assertEqual(changed, layout.dump(json.loads(changed)))                   # the gateway's compact form
        empty = layout.dump({"1000": [1, "G", 1, 1000, []]})
        with self.assertRaises(tamper.Refused):
            tamper.with_one_value_higher(empty)


class TamperAndGatewayTest(TamperCase):
    """The gateway must not resend, drop or recount anything because a saved copy of a sent batch was changed."""

    def gateway(self):
        return gateway.Gateway(self.outbox, B=3, T=10, submit=lambda path, h: self.fail("a batch was sent again"),
                               gateway_id="GW01", log=lambda m: None, view=object())

    def test_a_restarted_gateway_sends_nothing_and_counts_the_same(self):
        before = self.gateway()
        self.tamper.change(self.txid)
        after = self.gateway()
        self.assertEqual(after.pending_files(), [])
        self.assertEqual((after.next_batch, after.seen), (before.next_batch, before.seen))
        self.assertTrue(after.send_pending())                      # nothing pending, so the submit is never called
        self.assertEqual(self.gateway().settling_files(), [self.path])      # still followed as before
        self.tamper.restore(self.txid)
        self.assertEqual(self.gateway().settling_files(), [self.path])

    def test_the_other_files_of_the_batch_are_not_touched(self):
        names = {f: self.bytes_of(os.path.join(self.outbox, f)) for f in os.listdir(self.outbox) if f != os.path.basename(self.path)}
        self.tamper.change(self.txid)
        self.tamper.restore(self.txid)
        self.assertEqual({f: self.bytes_of(os.path.join(self.outbox, f)) for f in names}, names)


class TamperEndpointTest(TamperCase):
    def post(self, url, body, header=True):
        headers = {"Content-Type": "application/json"}
        if header:
            headers[server.CONTROL_HEADER] = "1"
        request = urllib.request.Request(url + "/api/tamper", data=json.dumps(body).encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=5) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            text = e.read().decode()
            e.close()
            return e.code, text

    def serve(self, tamperer):
        rd = reader.Reader(self.kupo, FakeTip(), gateways=SITES, clock=FakeClock(NOW), log=lambda m: None)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(rd, os.devnull, copy_dirs=self.patterns, tamperer=tamperer))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return "http://127.0.0.1:%d" % httpd.server_address[1]

    def test_change_check_restore_through_the_server(self):
        url = self.serve(self.tamper)
        original = self.bytes_of()
        self.assertEqual(get_json(url + "/api/state")["tamper"], {"changed": []})
        self.assertEqual(self.post(url, {"action": "change", "txid": self.txid}), (200, {"changed": [self.txid]}))
        self.assertEqual(get_json(url + "/api/state")["tamper"], {"changed": [self.txid]})
        got = get_json(url + "/api/check?txid=" + self.txid)
        self.assertNotEqual(got["copy"]["sha256"], got["chain"]["sha256"])
        self.assertEqual(self.post(url, {"action": "restore", "txid": self.txid}), (200, {"changed": []}))
        self.assertEqual(self.bytes_of(), original)
        self.post(url, {"action": "change", "txid": self.txid})
        self.assertEqual(self.post(url, {"action": "restore-all"}), (200, {"changed": []}))
        self.assertEqual(self.bytes_of(), original)

    def test_refused_without_the_header(self):
        url = self.serve(self.tamper)
        original = self.bytes_of()
        code, _ = self.post(url, {"action": "change", "txid": self.txid}, header=False)
        self.assertEqual(code, 403)
        self.assertEqual(self.bytes_of(), original)

    def test_refused_without_the_flag(self):
        url = self.serve(None)
        original = self.bytes_of()
        self.assertEqual(get_json(url + "/api/state")["tamper"], None)
        self.assertEqual(self.post(url, {"action": "change", "txid": self.txid})[0], 404)
        self.assertEqual(self.bytes_of(), original)

    def test_refused_for_a_record_that_is_not_found_and_for_bad_requests(self):
        url = self.serve(self.tamper)
        code, text = self.post(url, {"action": "change", "txid": "cd" * 32})
        self.assertEqual(code, 409)
        self.assertIn("no gateway on this machine has a copy", text)
        self.assertEqual(self.post(url, {"action": "change", "txid": "x"})[0], 400)
        self.assertEqual(self.post(url, {"action": "explode", "txid": self.txid})[0], 400)
        self.assertEqual(self.post(url, ["change"])[0], 400)

    def test_the_side_folder_must_not_be_a_folder_that_is_read(self):
        args = argparse.Namespace(copy_dir=self.patterns, site_outbox=[("AGR-MEN-01", self.outbox)],
                                  tamper_dir=os.path.join(self.outbox, "originals"))
        with self.assertRaises(SystemExit):
            server.make_tamperer(args, reader.Reader(self.kupo, FakeTip(), gateways=SITES, log=lambda m: None))
        args.tamper_dir = self.side
        self.assertIsInstance(server.make_tamperer(args, reader.Reader(self.kupo, FakeTip(), gateways=SITES, log=lambda m: None)),
                              tamper.Tamper)
        args.copy_dir = []
        with self.assertRaises(SystemExit):
            server.make_tamperer(args, reader.Reader(self.kupo, FakeTip(), gateways=SITES, log=lambda m: None))

    def test_the_option_of_the_server_and_of_sites_sh(self):
        done = subprocess.run([sys.executable, os.path.join(server.HERE, "server.py"), "--help"],
                              capture_output=True, text=True, timeout=30)
        self.assertIn("--tamper-dir", done.stdout)
        done = subprocess.run(["bash", os.path.join(DEMO, "sites.sh"), "start", "--dry-run"], capture_output=True,
                              text=True, timeout=60, env=dict(os.environ, CHAIN_HOST="local"))
        self.assertIn("--tamper-dir /tmp/sites-logs/tamper", done.stdout.replace("\\", ""))


# ---- what the page says about the buttons

CONTROL_CASES = """
function site(control, live) { return {control: control, live: live === undefined ? 6 : live, sensors: 6}; }
var base = {sensors_stopped: false, offline: false, resuming: false, waiting: null, backlog: null};
function c(more) { return Object.assign({}, base, more); }
function back(state, more) { return c({backlog: Object.assign({state: state, total: 120, waiting: 0, missing: 0, refused: 0}, more)}); }
console.log(JSON.stringify({
  none: [controlNote(site(null)), controlNote(site(c({}))), controlNote(site(c({resuming: true}), 6))],
  offline: controlNote(site(c({offline: true, waiting: 1234}))),
  one: controlNote(site(c({offline: true, waiting: 1}))),
  unknown: controlNote(site(c({offline: true}))),
  both: controlNote(site(c({offline: true, waiting: 0, sensors_stopped: true}))),
  stopped: controlNote(site(c({sensors_stopped: true}))),
  resuming: controlNote(site(c({resuming: true}), 0)),
  sending: controlNote(site(back("sending", {waiting: 80}))),
  checking: controlNote(site(back("checking", {missing: 3}))),
  arrived: controlNote(site(back("arrived"))),
  missing: controlNote(site(back("missing", {missing: 5}))),
  refused: controlNote(site(back("missing", {missing: 7, refused: 7})))
}));
"""


class PageControlTest(unittest.TestCase):
    def page(self):
        with open(PAGE, encoding="utf-8") as f:
            return f.read()

    def test_page_and_server_agree(self):
        page = self.page()
        self.assertIn('var CONTROL_HEADER = "%s";' % server.CONTROL_HEADER, page)
        self.assertIn('req.open("POST", "/api/refill");', page)          # the refill button sends the same header
        self.assertEqual(sorted(re.findall(r'\{action: "([a-z-]+)"', page)), sorted(control.ACTIONS))

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_words(self):
        page = self.page()
        block = page[page.index("// ---- control: pure functions"):page.index("// ---- control: end")]
        done = subprocess.run([shutil.which("node"), "-e", block + CONTROL_CASES], capture_output=True, text=True,
                              timeout=30, encoding="utf-8")
        self.assertEqual(done.returncode, 0, done.stderr)
        got = json.loads(done.stdout)
        self.assertEqual(got["none"], [None, None, None])
        self.assertIn("Disconnected: 1,234 readings waiting at the gateway. Stopped by you", got["offline"]["text"])
        self.assertIn("1 reading waiting", got["one"]["text"])
        self.assertIn("how many is not known", got["unknown"]["text"])
        self.assertIn("sensors are stopped by you too", got["both"]["text"])
        self.assertEqual(got["stopped"]["pill"], "Stopped by you")
        self.assertIn("stopped by you: the site sends no data", got["stopped"]["text"])
        self.assertTrue(got["offline"]["stopped"] and got["stopped"]["stopped"])
        self.assertIn("waiting for new readings", got["resuming"]["text"])
        self.assertIn("80 readings waiting at the gateway, of 120", got["sending"]["text"])
        for name in ("sending", "checking", "missing", "refused"):          # "arrived" only after the check
            self.assertNotIn("arrived", got[name]["text"])
            self.assertFalse(got[name]["good"])
        self.assertEqual(got["arrived"]["text"], "All 120 readings that waited arrived on the blockchain (checked: no "
                                                 "sequence number is missing).")
        self.assertTrue(got["arrived"]["good"])
        self.assertIn("5 readings not on the blockchain", got["missing"]["text"])
        self.assertIn("7 readings refused by the contract", got["refused"]["text"])


if __name__ == "__main__":
    unittest.main()
