"""Unit tests for server.py and what it serves: the demo status (the strip "Live demo · step N of 4" on the page),
the check of one record (record_check.py, GET /api/check), the history of sensors (sensor_stats.py,
GET /api/history) and the comparison that the page makes in the browser (run with node when node is installed).

  python3 -m unittest test_server
"""
import contextlib
import glob
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

import gateway
import layout
import reader
import record_check
import sensor
import sensor_stats
import server
from test_reader import ADDR_X, SITES, NOW, FakeClock, FakeKupo, FakeTip, solar_obj, vineyard_obj

PAGE = os.path.join(server.HERE, "page.html")


@contextlib.contextmanager
def serving(rd, copy_dirs=()):
    """The real HTTP handler on a free port; gives the base URL."""
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(rd, os.devnull, copy_dirs=copy_dirs))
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
var edited = changeOneValue(chain, 5);
console.log(JSON.stringify({
  same: run(copy()),
  reordered: run(copy(function (c) { c.readings.reverse(); })),
  changed: run(copy(function (c) { c.readings[0].value = 284; })),
  time: run(copy(function (c) { c.readings[2].ts = 36009; })),
  missing: run(copy(function (c) { c.readings.pop(); })),
  extra: run(copy(function (c) { c.readings.push({sensor: "X", kind: "power", scale: 10, ts: 36000, value: 10, seq: 9, unit: "kW"}); })),
  twice: run(copy(function (c) { c.readings.push(c.readings[1]); })),
  header: run(copy(function (c) { c.batch_no = 2; })),
  button: run(edited),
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
        self.assertNotIn('id="chartbox"', page)          # the old single graph: a click on a card opens Compare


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

    def test_the_change_button_changes_one_value_of_the_copy_only(self):
        self.assertEqual(self.result("button")[:4], (False, 2, 3, 0))
        self.assertIn("copy says 28.5 %, blockchain says 23.5 %", self.result("button")[4][0])
        self.assertEqual(self.got["original"], [234, 235, 2150])


if __name__ == "__main__":
    unittest.main()
