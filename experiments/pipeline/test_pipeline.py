"""Tests for the sensor -> gateway pipeline.  Run:  python3 -m unittest -v test_pipeline  (in this folder)"""
import argparse
import contextlib
import hashlib
import io
import json
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import calc_size
import check_batches
import gateway
import layout
import reader
import sensor

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_B = 100


def reading(sensor_id="AGRI_001", seq=1, ts=1760000000, kind="temperature", value=2450, scale=100):
    return {"sensor_id": sensor_id, "seq": seq, "ts": ts, "kind": kind, "value": value, "scale": scale}


def slurp(path, mode="rb"):
    with open(path, mode) as f:
        return f.read()


def quiet(msg):
    pass


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class TmpDirCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="pipeline-test-")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def batches(self):
        return sorted(f for f in os.listdir(self.dir) if f.startswith("batch-") and f.endswith(".json"))


class TestLayout(unittest.TestCase):
    def test_default_batch_limits(self):
        obj = calc_size.new_size(DEFAULT_B)[2]
        layout.check_metadata(obj)                       # no floats, no string > 64 bytes
        self.assertLess(layout.tx_estimate(obj), layout.MAX_TX)
        data = layout.dump(obj)
        self.assertNotIn(b".", data)                     # no decimal numbers in the JSON text
        self.assertTrue(all(isinstance(x, (int, str, list)) for x in [obj["1000"]]))

    def test_check_rejects_bad_values(self):
        for bad in ({"1000": [1.5]}, {"1000": ["x" * 65]}, {"1000": [True]}, {"1000": [None]}):
            with self.assertRaises(ValueError):
                layout.check_metadata(bad)
        layout.check_metadata({"1000": ["x" * 64, -5, 7]})

    def test_cbor_len(self):
        self.assertEqual(layout.cbor_len(23), 1)
        self.assertEqual(layout.cbor_len(24), 2)
        self.assertEqual(layout.cbor_len(-24), 1)
        self.assertEqual(layout.cbor_len(-25), 2)
        self.assertEqual(layout.cbor_len(2450), 3)
        self.assertEqual(layout.cbor_len(1760000000), 5)
        self.assertEqual(layout.cbor_len("AGRI"), 5)
        self.assertEqual(layout.cbor_len([1, 2, 3]), 4)

    def test_roundtrip(self):
        rs = [reading(seq=i, ts=1760000000 + i, value=2000 + i) for i in range(1, 6)]
        rs.append(reading("AGRI_002", 1, 1760000003, "humidity", 625, 10))
        back = layout.decode_batch(layout.build_batch("GW01", 1, rs))
        self.assertEqual(len(back), 6)
        self.assertEqual(sorted(b["ts"] for b in back), sorted(r["ts"] for r in rs))
        self.assertEqual({b["sensor"] for b in back}, {"AGRI_001", "AGRI_002"})

    def test_parse_reading(self):
        layout.parse_reading(reading())
        for bad in (reading(value=24.5), reading(kind="wind"), reading(seq=True), reading(scale=0),
                    reading(sensor_id="x" * 65), "text"):
            with self.assertRaises(ValueError):
                layout.parse_reading(bad)

    def test_ids(self):
        for ok in ("AGRI_001", "ATMO_001", "a.b-c_9", "x" * 32, "GW01"):
            self.assertTrue(layout.valid_id(ok), ok)
        for bad in ("", "x" * 33, "0xAB", "0XAB", "0x", "a b", "a/b", "\u00e4", "A\n", None, 5):
            self.assertFalse(layout.valid_id(bad), bad)
        self.assertTrue(layout.valid_id("x0xAB"))
        with self.assertRaises(ValueError):
            layout.parse_reading(reading(sensor_id="0xdead"))

    def test_new_kinds_keep_the_old_codes(self):
        """Codes 1-3 must never change (old batches on the chain); codes 4-8 and 9-10 are the later kinds."""
        self.assertEqual({k: layout.KINDS[k] for k in ("temperature", "humidity", "soil_moisture")},
                         {"temperature": 1, "humidity": 2, "soil_moisture": 3})
        self.assertEqual({k: layout.KINDS[k] for k in ("water_use", "power", "voltage", "consumption", "frequency")},
                         {"water_use": 4, "power": 5, "voltage": 6, "consumption": 7, "frequency": 8})
        self.assertEqual({k: layout.KINDS[k] for k in ("battery_charge", "battery_temp")},
                         {"battery_charge": 9, "battery_temp": 10})
        self.assertEqual(sorted(layout.KINDS.values()), list(range(1, 11)))

    def test_old_batch_still_decodes(self):
        """A batch written before the new kinds (codes 1-3 only) decodes as it did."""
        old = {"1000": [1, "GW01", 17, 1760000000, [["AGRI_001", 1, 100, [[0, 2450, 5], [30, 2461, 6]]],
                                                     ["AGRI_002", 2, 10, [[12, 625, 3]]],
                                                     ["AGRI_003", 3, 10, [[1, 301, 1]]]]]}
        got = layout.decode_batch(old)
        self.assertEqual([(g["sensor"], g["kind"], g["ts"], g["value"]) for g in got],
                         [("AGRI_001", "temperature", 1760000000, 2450), ("AGRI_001", "temperature", 1760000030, 2461),
                          ("AGRI_002", "humidity", 1760000012, 625), ("AGRI_003", "soil_moisture", 1760000001, 301)])

    def test_every_kind_round_trips_through_a_batch(self):
        """All 10 kinds: simulator reading -> parse_reading -> batch -> JSON bytes -> reader.parse_our_batch."""
        rng = random.Random(11)
        rs = []
        for i, kind in enumerate(sensor.RANGES):
            sim = sensor.SimSensor("S_%03d" % i, kind, rng, outlier_pct=0)
            rs.append(layout.parse_reading(json.loads(json.dumps(sim.reading(1760000000 + i)))))
        obj = layout.build_batch("GW01", 3, rs)
        layout.check_metadata(obj["1000"])
        self.assertTrue(layout.fits(obj))
        back = reader.parse_our_batch(json.loads(layout.dump(obj)))["readings"]
        self.assertEqual({b["kind"]: (b["value"], b["scale"]) for b in back},
                         {r["kind"]: (r["value"], r["scale"]) for r in rs})
        self.assertEqual({b["kind"] for b in back}, set(layout.KINDS))

    def test_all_tables_know_the_same_kinds(self):
        kinds = set(layout.KINDS)
        self.assertEqual(set(sensor.RANGES), kinds)
        self.assertEqual(set(reader.UNITS), kinds)
        self.assertEqual(set(reader.DEFAULT_LIMITS), kinds)

    def test_new_kinds_units_scales_and_limits(self):
        """The table of the plan: unit, scale, out-of-range limits of the kinds 4-10."""
        expected = {"water_use": ("L/min", 10, (0, 100)), "power": ("kW", 10, (0, 250)),
                    "voltage": ("V", 10, (207, 253)), "consumption": ("kW", 10, (0, 3000)),
                    "frequency": ("Hz", 100, (49.8, 50.2)),
                    "battery_charge": ("%", 10, (0, 100)), "battery_temp": ("°C", 100, (-20, 60))}
        for kind, (unit, scale, limits) in expected.items():
            self.assertEqual(reader.UNITS[kind], unit, kind)
            self.assertEqual(sensor.RANGES[kind][2], scale, kind)
            self.assertEqual(reader.DEFAULT_LIMITS[kind], limits, kind)

    def test_battery_kinds_round_trip_with_their_scales(self):
        """A battery charge (scale 10) and a battery temperature (scale 100) survive batch -> JSON -> decode."""
        rs = [reading("SOL_005", 1, 1760000000, kind="battery_charge", value=763, scale=10),
              reading("SOL_006", 1, 1760000001, kind="battery_temp", value=2410, scale=100)]
        obj = layout.build_batch("ENE-LUG-01", 4, [layout.parse_reading(r) for r in rs])
        self.assertEqual([g[1] for g in obj["1000"][4]], [9, 10])
        back = layout.decode_batch(json.loads(layout.dump(obj)))
        self.assertEqual([(b["sensor"], b["kind"], b["value"], b["scale"]) for b in back],
                         [("SOL_005", "battery_charge", 763, 10), ("SOL_006", "battery_temp", 2410, 100)])

    def test_battery_simulator_stays_in_its_normal_range(self):
        """Without outliers the simulated charge stays in 20-95 % and the temperature in 18-32 C."""
        rng = random.Random(3)
        for kind, lo, hi in (("battery_charge", 20.0, 95.0), ("battery_temp", 18.0, 32.0)):
            sim = sensor.SimSensor("BAT_001", kind, rng, outlier_pct=0)
            scale = sensor.RANGES[kind][2]
            for i in range(300):
                value = sim.reading(1760000000 + i)["value"] / float(scale)
                self.assertTrue(lo <= value <= hi, (kind, value))

    def test_normal_ranges_lie_inside_the_limits(self):
        """No out-of-range value at --outlier-pct 0: the normal range of every kind is inside its limits."""
        for kind, (lo, hi, _) in sensor.RANGES.items():
            llo, lhi = reader.DEFAULT_LIMITS[kind]
            self.assertTrue(llo <= lo < hi <= lhi, kind)

    def test_full_sensor_id_in_batch(self):
        obj = layout.build_batch("GW01", 1, [reading("AGRI_001"), reading("ATMO_001")])
        self.assertEqual([g[0] for g in obj["1000"][4]], ["AGRI_001", "ATMO_001"])   # no clash

    def test_integer_ranges(self):
        for bad in (reading(value=2 ** 53 + 1), reading(value=-2 ** 64 - 1), reading(value=2 ** 64),
                    reading(seq=-1), reading(seq=2 ** 32), reading(ts=-1), reading(ts=2 ** 40),
                    reading(scale=-5), reading(scale=10 ** 6 + 1), reading(value=True),
                    reading(ts=False), reading(scale=True), reading(seq=1.0)):
            with self.assertRaises(ValueError, msg=bad):
                layout.parse_reading(bad)
        layout.parse_reading(reading(value=-2 ** 53, seq=0, ts=0, scale=1))
        layout.parse_reading(reading(value=2 ** 53, seq=2 ** 32 - 1, ts=2 ** 40 - 1, scale=10 ** 6))
        for bad in (2 ** 64, -2 ** 64 - 1):
            with self.assertRaises(ValueError):
                layout.check_metadata({"1000": [bad]})
        layout.check_metadata({"1000": [2 ** 64 - 1, -2 ** 64]})

    def test_capacity_with_default_reserve(self):
        self.assertEqual(layout.TX_RESERVE, 1500)
        def parts(n):
            return len(layout.fit_chunks(calc_size.make_readings(n), "GW01"))
        self.assertEqual(parts(1800), 1)
        self.assertGreater(parts(2000), 1)
        self.assertGreater(len(layout.fit_chunks(calc_size.make_readings(1000), "GW01", 15000)), 1)
        obj = calc_size.new_size(DEFAULT_B)[2]
        self.assertLess(layout.tx_estimate(obj, layout.CONTRACT_OVERHEAD), 2300)   # contract tx, B=100

    def test_huge_batch_is_split(self):
        rs = [reading("AGRI_%03d" % (i % 50), i, 1760000000 + i, value=i * 7919) for i in range(4000)]
        chunks = layout.fit_chunks(rs, "GW01")
        self.assertGreater(len(chunks), 1)
        self.assertEqual(sum(len(c) for c in chunks), 4000)
        for c in chunks:
            self.assertTrue(layout.fits(layout.build_batch("GW01", 0, c)))

    def test_hash_rule(self):
        data = layout.dump(layout.build_batch("GW01", 3, [reading()]))
        self.assertEqual(layout.batch_hash(data), hashlib.sha256(data).hexdigest())
        self.assertEqual(len(layout.batch_hash(data)), 64)       # 32 bytes in hex
        self.assertFalse(data.endswith(b"\n"))


class TestSensor(unittest.TestCase):
    def test_walk_is_bounded_and_integer(self):
        s = sensor.SimSensor("AGRI_001", "temperature", random.Random(1), outlier_pct=0)
        lo, hi, scale = sensor.RANGES["temperature"]
        seqs = []
        for i in range(2000):
            r = s.reading(1760000000 + i)
            self.assertIsInstance(r["value"], int)
            self.assertTrue(lo * scale <= r["value"] <= hi * scale)
            seqs.append(r["seq"])
        self.assertEqual(seqs, list(range(1, 2001)))

    def test_outliers(self):
        s = sensor.SimSensor("AGRI_001", "humidity", random.Random(2), outlier_pct=10)
        lo, hi, scale = sensor.RANGES["humidity"]
        out = sum(1 for i in range(2000)
                  if not lo * scale <= s.reading(i)["value"] <= hi * scale)
        self.assertTrue(100 < out < 300, out)

    def test_readings_pass_the_gateway_check(self):
        s = sensor.SimSensor("AGRI_001", "soil_moisture", random.Random(3), 5)
        layout.parse_reading(json.loads(json.dumps(s.reading(1760000000))))


class TestSensorOptions(unittest.TestCase):
    """--prefix and --kinds (sensor.py); without them the sensors are the ones of the first version."""

    def test_default_sensors_are_unchanged(self):
        """Golden values made with the sensor.py before --prefix/--kinds existed (same seed, same values)."""
        rng = random.Random(7)
        sensors = sensor.make_sensors(4, sensor.DEFAULT_PREFIX, sensor.parse_kinds(sensor.DEFAULT_KINDS), 1, rng, 5.0, 1)
        got = [(r["sensor_id"], r["kind"], r["value"]) for t in range(3)
               for r in (s.reading(1760000000 + t) for s in sensors)]
        self.assertEqual(got, [
            ("AGRI_001", "temperature", 1939), ("AGRI_002", "humidity", 472), ("AGRI_003", "soil_moisture", 406),
            ("AGRI_004", "temperature", 1621), ("AGRI_001", "temperature", 1856), ("AGRI_002", "humidity", 482),
            ("AGRI_003", "soil_moisture", 389), ("AGRI_004", "temperature", 1534), ("AGRI_001", "temperature", 1871),
            ("AGRI_002", "humidity", 481), ("AGRI_003", "soil_moisture", 392), ("AGRI_004", "temperature", 1554)])

    def test_prefix_and_kinds(self):
        sensors = sensor.make_sensors(6, "SOL", sensor.parse_kinds("power,power,voltage"), 1, random.Random(1), 0, 1)
        self.assertEqual([s.sensor_id for s in sensors], ["SOL_001", "SOL_002", "SOL_003", "SOL_004", "SOL_005", "SOL_006"])
        self.assertEqual([s.kind for s in sensors], ["power", "power", "voltage"] * 2)

    def test_first_id_and_one_kind(self):
        sensors = sensor.make_sensors(2, "SUB", ["frequency"], 7, random.Random(1), 0, 1)
        self.assertEqual([(s.sensor_id, s.kind) for s in sensors], [("SUB_007", "frequency"), ("SUB_008", "frequency")])

    def test_values_stay_in_the_normal_range_of_each_kind(self):
        for kind, (lo, hi, scale) in sensor.RANGES.items():
            s = sensor.SimSensor("X_001", kind, random.Random(5), outlier_pct=0)
            for i in range(500):
                self.assertTrue(lo * scale <= s.reading(i)["value"] <= hi * scale, kind)

    def test_parse_kinds(self):
        self.assertEqual(sensor.parse_kinds("soil_moisture, temperature"), ["soil_moisture", "temperature"])
        with self.assertRaises(argparse.ArgumentTypeError):
            sensor.parse_kinds("temperature,wind")
        with self.assertRaises(argparse.ArgumentTypeError):
            sensor.parse_kinds("")

    def test_parse_prefix(self):
        self.assertEqual(sensor.parse_prefix("VIN"), "VIN")
        for bad in ("", "0x", "a b", "x" * 40):
            with self.assertRaises(argparse.ArgumentTypeError, msg=bad):
                sensor.parse_prefix(bad)

    def run_sensor(self, *args):
        return subprocess.run([sys.executable, os.path.join(HERE, "sensor.py"), "--stdout", "--interval", "0.1",
                               "--duration", "0.5", "--seed", "3", *args], capture_output=True, text=True, timeout=30)

    def test_command_line_prefix_and_kinds(self):
        done = self.run_sensor("--sensors", "6", "--prefix", "SOL", "--kinds", "power,power,voltage")
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = [json.loads(x) for x in done.stdout.splitlines()]
        self.assertTrue(lines)
        kinds = {r["sensor_id"]: r["kind"] for r in lines}
        self.assertEqual(kinds, {"SOL_001": "power", "SOL_002": "power", "SOL_003": "voltage", "SOL_004": "power",
                                 "SOL_005": "power", "SOL_006": "voltage"})
        for r in lines:
            layout.parse_reading(r)

    def test_command_line_default_is_agri(self):
        done = self.run_sensor("--sensors", "3")
        self.assertEqual(done.returncode, 0, done.stderr)
        kinds = {json.loads(x)["sensor_id"]: json.loads(x)["kind"] for x in done.stdout.splitlines()}
        self.assertEqual(kinds, {"AGRI_001": "temperature", "AGRI_002": "humidity", "AGRI_003": "soil_moisture"})

    def test_unknown_kind_is_a_clear_error(self):
        done = self.run_sensor("--kinds", "temperature,wind")
        self.assertEqual(done.returncode, 2)
        self.assertIn("unknown kind 'wind'", done.stderr)
        self.assertIn("known: temperature", done.stderr)
        self.assertEqual(done.stdout, "")

    def test_bad_prefix_is_a_clear_error(self):
        done = self.run_sensor("--prefix", "0x")
        self.assertEqual(done.returncode, 2)
        self.assertIn("--prefix", done.stderr)


class TestGateway(TmpDirCase):
    def make(self, B=3, T=10, submit=None, clock=None, log=quiet, **kw):
        return gateway.Gateway(self.dir, B, T, submit or gateway.make_submit("dry"),
                               clock=clock or FakeClock(), log=log, **kw)

    def test_dedup(self):
        gw = self.make(B=100)
        self.assertEqual(gw.add_reading(reading(seq=1)), "ok")
        self.assertEqual(gw.add_reading(reading(seq=1)), "dup")
        self.assertEqual(gw.add_reading(reading("AGRI_002", seq=1)), "ok")   # other sensor, same seq
        self.assertEqual(gw.add_reading(reading(seq=2)), "ok")
        self.assertEqual(gw.add_reading(reading(value=1.5, seq=3)), "bad")
        self.assertEqual(len(gw.buf), 3)
        self.assertEqual((gw.stats["dup"], gw.stats["bad"]), (1, 1))

    def test_dedup_survives_restart(self):
        gw = self.make(B=2)
        gw.add_reading(reading(seq=1))
        gw.add_reading(reading(seq=2))                    # batch written, state saved
        gw2 = self.make(B=2)
        self.assertEqual(gw2.add_reading(reading(seq=2)), "dup")
        self.assertEqual(gw2.add_reading(reading(seq=3)), "ok")

    def test_batch_by_B(self):
        gw = self.make(B=3)
        for i in range(1, 8):
            gw.add_reading(reading(seq=i))
        self.assertEqual(len(self.batches()), 2)          # 6 readings out, 1 waiting
        self.assertEqual(len(gw.buf), 1)
        data = slurp(os.path.join(self.dir, self.batches()[0]))
        self.assertEqual(len(layout.decode_batch(json.loads(data))), 3)

    def test_batch_by_T(self):
        clock = FakeClock()
        gw = self.make(B=100, T=10, clock=clock)
        gw.add_reading(reading(seq=1))
        clock.t += 9
        gw.add_reading(reading(seq=2))
        gw.tick()
        self.assertEqual(self.batches(), [])              # oldest has waited 9 s only
        clock.t += 1
        gw.tick()
        self.assertEqual(len(self.batches()), 1)
        self.assertEqual(gw.buf, [])
        data = slurp(os.path.join(self.dir, self.batches()[0]))
        self.assertEqual(len(layout.decode_batch(json.loads(data))), 2)

    def test_file_name_and_hash(self):
        gw = self.make(B=2)
        gw.add_reading(reading(seq=1))
        gw.add_reading(reading(seq=2))
        name = self.batches()[0]
        data = slurp(os.path.join(self.dir, name))
        self.assertEqual(name, "batch-000001-%s.json" % hashlib.sha256(data).hexdigest())

    def test_restart_resends_pending(self):
        calls = []
        gw = self.make(B=2, submit=lambda p, h: False)    # submit always fails
        for i in (1, 2, 3, 4):
            gw.add_reading(reading(seq=i))
        gw.send_pending()
        self.assertEqual(len(self.batches()), 2)
        self.assertEqual(len(gw.pending_files()), 2)
        before = {n: slurp(os.path.join(self.dir, n)) for n in self.batches()}

        def ok(path, h):
            calls.append((os.path.basename(path), h))
            return True
        gw2 = self.make(B=2, submit=ok)                   # "restart"
        self.assertTrue(gw2.send_pending())
        self.assertEqual([c[0] for c in calls], self.batches())          # oldest first
        for name, h in calls:
            self.assertIn(h, name)
            self.assertEqual(slurp(os.path.join(self.dir, name)), before[name])  # same file
        self.assertEqual(gw2.pending_files(), [])
        gw2.send_pending()
        self.assertEqual(len(calls), 2)                   # sent ones are not sent again
        gw2.add_reading(reading(seq=5))
        gw2.add_reading(reading(seq=6))
        self.assertIn("batch-000003-", self.batches()[-1])  # counter goes on

    def test_missing_status_counts_as_pending(self):
        gw = self.make(B=1, submit=lambda p, h: False)
        gw.add_reading(reading(seq=1))
        os.remove(os.path.join(self.dir, self.batches()[0] + ".status"))
        self.assertEqual(len(gw.pending_files()), 1)

    def test_command_mode(self):
        out = os.path.join(self.dir, "calls.txt")
        script = os.path.join(self.dir, "submit.sh")
        with open(script, "w") as f:
            f.write('#!/bin/sh\necho "$1 $2" >> "%s"\n' % out)
        os.chmod(script, 0o755)
        gw = self.make(B=1, submit=gateway.make_submit("command", script + " {file} {hash}", quiet))
        gw.add_reading(reading(seq=1))
        self.assertTrue(gw.send_pending())
        path, h = slurp(out, "r").split()
        self.assertTrue(path.endswith(".json"))
        self.assertEqual(h, hashlib.sha256(slurp(path)).hexdigest())
        # failing command leaves the batch pending
        gw2 = self.make(B=1, submit=gateway.make_submit("command", "false", quiet))
        gw2.add_reading(reading(seq=2))
        self.assertFalse(gw2.send_pending())
        self.assertEqual(len(gw2.pending_files()), 1)


class TestGatewayRobustness(TmpDirCase):
    def make(self, B=3, T=10, submit=None, log=quiet, **kw):
        return gateway.Gateway(self.dir, B, T, submit or gateway.make_submit("dry", log=log),
                               clock=FakeClock(), log=log, **kw)

    def test_bad_ids_and_numbers_never_reach_a_batch(self):
        logs = []
        gw = self.make(B=2, log=logs.append)
        bads = [reading("0xBEEF", 1), reading("0xBEEF", 2), reading("bad id", 1), reading("A" * 40, 1),
                reading(value=2 ** 70), reading(seq=-3), reading(scale=0), reading(value=True)]
        for b in bads:
            self.assertEqual(gw.add_reading(b), "bad")
        gw.add_reading(reading(seq=1))
        gw.add_reading(reading(seq=2))
        self.assertEqual(gw.stats["bad"], len(bads))
        self.assertEqual(len(gw.buf), 0)
        names = [n for n in os.listdir(self.dir) if n.endswith(".json") and n.startswith("batch-")]
        self.assertEqual(len(names), 1)
        text = slurp(os.path.join(self.dir, names[0]), "r")
        self.assertNotIn("0xBEEF", text)
        self.assertEqual(len(layout.decode_batch(json.loads(text))), 2)
        rejected = [m for m in logs if m.startswith("rejected")]
        self.assertEqual(sum("0xBEEF" in m for m in rejected), 1)    # logged once per sensor
        self.assertEqual(len(rejected), 4)   # sensors 0xBEEF, "bad id", AAAA.., and AGRI_001 (first bad one)

    def test_gateway_id_checked(self):
        for bad in ("0xGW", "", "g w", "x" * 33):
            with self.assertRaises(ValueError):
                self.make(gateway_id=bad)

    def test_tx_reserve_option_splits_batches(self):
        gw = self.make(B=200, tx_reserve=15000)
        for i in range(200):
            gw.add_reading(reading("AGRI_%03d" % (i % 10), i // 10 + 1000, 1760000000 + i, value=2000 + i))
        files = [n for n in os.listdir(self.dir) if n.startswith("batch-") and n.endswith(".json")]
        self.assertGreater(len(files), 1)
        total = sum(len(layout.decode_batch(json.loads(slurp(os.path.join(self.dir, n))))) for n in files)
        self.assertEqual(total, 200)

    def test_dead_letter(self):
        logs = []
        calls = []
        gw = self.make(B=1, max_tries=3, log=logs.append,
                       submit=lambda p, h: calls.append(os.path.basename(p)) or "batch-000001-" not in p)
        gw.add_reading(reading(seq=1))
        gw.add_reading(reading(seq=2))
        self.assertFalse(gw.send_pending())               # batch 1 fails (try 1), batch 2 waits: order kept
        self.assertEqual(len(calls), 1)
        gw2 = self.make(B=1, max_tries=3, log=logs.append,        # restart: tries are remembered
                        submit=lambda p, h: calls.append(os.path.basename(p)) or "batch-000001-" not in p)
        self.assertFalse(gw2.send_pending())              # try 2
        self.assertTrue(gw2.send_pending())               # try 3: dead letter, batch 2 goes on
        dead = os.listdir(os.path.join(self.dir, "dead"))
        self.assertEqual(sorted(d[:12] for d in dead), ["batch-000001", "batch-000001"])
        self.assertEqual(gw2.pending_files(), [])
        self.assertEqual([n[:12] for n in self.batches()], ["batch-000002"])
        self.assertEqual(gw2.stats["dead"], 1)
        self.assertTrue(any("DEAD LETTER" in m for m in logs))
        gw2.send_pending()
        self.assertEqual(len(calls), 4)                   # dead batch is not tried again
        gw3 = self.make(B=1)
        gw3.add_reading(reading(seq=9))
        self.assertIn("batch-000003-", self.batches()[-1])    # counter does not reuse numbers

    def test_refused_goes_to_dead_at_once(self):
        logs, calls = [], []
        gw = self.make(B=1, max_tries=5, log=logs.append,
                       submit=lambda p, h: calls.append(os.path.basename(p)) or
                       ("refused" if "batch-000001-" in p else True))
        gw.add_reading(reading(seq=1))
        gw.add_reading(reading(seq=2))
        self.assertTrue(gw.send_pending())                # batch 1 refused: dead at once, batch 2 is sent
        self.assertEqual(len(calls), 2)
        self.assertEqual(gw.stats["dead"], 1)
        self.assertTrue(any("DEAD LETTER" in m and "was refused" in m for m in logs))
        gw.send_pending()
        self.assertEqual(len(calls), 2)                   # never tried again

    def test_command_exit_code_2_means_refused(self):
        logs = []
        sub = gateway.make_submit("command", "sh -c 'echo contract says no; exit 2' x", log=logs.append)
        path = os.path.join(self.dir, "x.json")
        open(path, "wb").write(b"{}")
        self.assertEqual(sub(path, "h"), "refused")
        self.assertTrue(any("REFUSED" in m and "contract says no" in m for m in logs))
        sub1 = gateway.make_submit("command", "sh -c 'exit 1' x", log=logs.append)
        self.assertFalse(sub1(path, "h"))
        sub0 = gateway.make_submit("command", "sh -c 'exit 0' x", log=logs.append)
        self.assertTrue(sub0(path, "h"))

    def test_restart_warning_once(self):
        logs = []
        gw = self.make(B=100, log=logs.append)
        gw.add_reading(reading(seq=5000))
        for q in (1, 2, 3):
            gw.add_reading(reading(seq=q))                # far below: warn once
        gw.add_reading(reading("AGRI_002", seq=1))        # other sensor, no warning
        w = [m for m in logs if "sensor restarted?" in m]
        self.assertEqual(len(w), 1)
        self.assertIn("AGRI_001", w[0])
        gw.add_reading(reading(seq=4500))                 # only 500 below: no warning, no new log
        self.assertEqual(len([m for m in logs if "sensor restarted?" in m]), 1)

    def test_parallel_receiving(self):
        import threading
        gw = self.make(B=10)
        def work(k):
            for i in range(500):
                gw.add_reading(reading("S%d" % k, i + 1, 1760000000 + i))
                if i % 50 == 0:
                    gw.count_bad()
                    gw.add_reading(reading("S%d" % k, i + 1, 1760000000 + i))   # duplicate
        ts = [threading.Thread(target=work, args=(k,)) for k in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        gw.flush_now()
        self.assertEqual(gw.stats["received"], 4000)
        self.assertEqual(gw.stats["dup"], 80)
        self.assertEqual(gw.stats["bad"], 80)
        seen = set()
        for n in self.batches():
            for r in layout.decode_batch(json.loads(slurp(os.path.join(self.dir, n)))):
                seen.add((r["sensor"], r["seq"]))
        self.assertEqual(len(seen), 4000)
        self.assertEqual(len(self.batches()), 400)

    def test_readings_after_shutdown_are_refused(self):
        gw = self.make(B=100)
        gw.add_reading(reading(seq=1))
        gw.shutdown()
        self.assertEqual(len(self.batches()), 1)          # the waiting reading was written out
        self.assertEqual(gw.add_reading(reading(seq=2)), "closed")
        self.assertEqual(gw.stats["late"], 1)
        self.assertEqual(gw.pending_files(), [])          # dry submit marked it sent

    def test_flush_failure_keeps_readings(self):
        gw = self.make(B=2)
        gw.add_reading(reading(seq=1))
        real = gateway.write_atomic
        def broken(path, data):
            raise OSError("disk full")
        gateway.write_atomic = broken
        try:
            gw.add_reading(reading(seq=2))
        finally:
            gateway.write_atomic = real
        self.assertEqual(len(gw.buf), 2)
        self.assertEqual(self.batches(), [])
        gw.tick(now=gw.clock() + 100)                     # later the disk works again
        self.assertEqual(len(self.batches()), 1)
        self.assertEqual(gw.buf, [])


class TestNoReadingLost(TmpDirCase):
    """The ways a reading could get lost on its way to a batch: gateway crash, chain down, sensor cut off."""

    def make(self, B=100, T=10, submit=None, **kw):
        return gateway.Gateway(self.dir, B, T, submit or gateway.make_submit("dry", log=quiet),
                               clock=FakeClock(), log=quiet, **kw)

    def readings_in_batches(self):
        found = []
        for name in self.batches():
            found += [(r["sensor"], r["seq"]) for r in layout.decode_batch(json.loads(slurp(os.path.join(self.dir, name))))]
        return found

    def test_a_crash_does_not_lose_the_waiting_readings(self):
        gw = self.make()
        for i in range(1, 4):
            gw.add_reading(reading(seq=i))
        del gw                                            # crash: no shutdown, nothing flushed
        gw2 = self.make()
        self.assertEqual([r["seq"] for _, r in gw2.buf], [1, 2, 3])
        self.assertEqual(gw2.add_reading(reading(seq=2)), "dup")     # the sensor sends one again: known
        gw2.flush_now()
        self.assertEqual(self.readings_in_batches(), [("AGRI_001", 1), ("AGRI_001", 2), ("AGRI_001", 3)])
        self.assertEqual(slurp(os.path.join(self.dir, gateway.JOURNAL)), b"")    # nothing waits any more
        self.assertEqual(self.make().buf, [])                         # and a third start finds nothing

    def test_a_crash_right_after_a_batch_file_does_not_send_it_twice(self):
        gw = self.make()
        for i in range(1, 4):
            gw.add_reading(reading(seq=i))
        gw._save_state = lambda: None                    # crash after the batch file, before state.json and journal
        gw._rewrite_journal = lambda: None
        gw.flush_now()
        self.assertEqual(len(self.batches()), 1)
        gw2 = self.make()
        self.assertEqual(gw2.buf, [])                    # the 3 readings are in the batch file: not again
        self.assertEqual(gw2.next_batch, 2)
        self.assertEqual(gw2.add_reading(reading(seq=4)), "ok")

    def test_a_batch_is_tried_until_the_chain_takes_it(self):
        calls = []
        def failing(path, h):
            calls.append(h)
            return len(calls) > 30                        # the chain is down for 30 tries
        gw = self.make(B=1, submit=failing)
        gw.add_reading(reading(seq=1))
        for _ in range(30):
            gw.send_pending()
        self.assertEqual(len(gw.pending_files()), 1)
        self.assertFalse(os.path.isdir(os.path.join(self.dir, "dead")))
        gw.send_pending()
        self.assertEqual(gw.pending_files(), [])
        self.assertEqual(gw.stats["dead"], 0)

    def test_refused_by_the_contract_still_goes_to_dead(self):
        gw = self.make(B=1, submit=lambda path, h: "refused")
        gw.add_reading(reading(seq=1))
        gw.send_pending()
        self.assertEqual(len(os.listdir(os.path.join(self.dir, "dead"))), 2)       # batch and status

    def serve(self, gw, port):
        srv = gateway.Server(("127.0.0.1", port), gateway.Handler)
        srv.gw = gw
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv

    def test_every_reading_is_confirmed(self):
        port = free_port()
        gw = self.make()
        self.serve(gw, port)
        sink = sensor.Sink("127.0.0.1", port, False)
        for i in range(1, 31):
            sink.send(json.dumps(reading(seq=i)))
        self.assertEqual(sink.finish(5), 0)
        self.assertEqual((sink.sent, sink.bad, gw.stats["received"]), (30, 0, 30))

    def test_readings_wait_while_the_gateway_is_away(self):
        port = free_port()
        sink = sensor.Sink("127.0.0.1", port, False)
        for i in range(1, 6):
            sink.send(json.dumps(reading(seq=i)))         # nobody listens yet
        self.assertEqual((len(sink.waiting), sink.sent, sink.dropped), (5, 0, 0))
        gw = self.make()
        self.serve(gw, port)                              # the gateway starts
        sink.send(json.dumps(reading(seq=6)))
        self.assertEqual(sink.finish(5), 0)
        self.assertEqual(sink.sent, 6)
        self.assertEqual(sorted(r["seq"] for _, r in gw.buf), [1, 2, 3, 4, 5, 6])

    def test_a_reading_sent_twice_is_stored_once(self):
        port = free_port()
        gw = self.make()
        self.serve(gw, port)
        for _ in range(2):                                # e.g. the answer was lost and the sensor sends it again
            sink = sensor.Sink("127.0.0.1", port, False)
            sink.send(json.dumps(reading(seq=7)))
            self.assertEqual(sink.finish(5), 0)
            self.assertEqual(sink.sent, 1)
        self.assertEqual((gw.stats["received"], gw.stats["dup"]), (1, 1))

    def test_bad_lines_get_an_answer_too(self):
        port = free_port()
        gw = self.make()
        self.serve(gw, port)
        sink = sensor.Sink("127.0.0.1", port, False)
        sink.send("not json")
        sink.send(json.dumps(reading(seq=1)))
        self.assertEqual(sink.finish(5), 0)
        self.assertEqual((sink.sent, sink.bad), (1, 1))

    # The queue of the sensor: --queue-file and --queue-max -----------------------------------------------------

    def waiting_seqs(self, sink):
        return [json.loads(line)["seq"] for line in sink.waiting]

    def file_seqs(self, path):
        return [json.loads(line)["seq"] for line in slurp(path, "r").splitlines()]

    def test_the_queue_file_survives_a_restart(self):
        port = free_port()
        path = os.path.join(self.dir, "queue.jsonl")
        sink = sensor.Sink("127.0.0.1", port, False, queue_file=path)
        for i in range(1, 6):
            sink.send(json.dumps(reading(seq=i)))         # nobody listens
        self.assertEqual(self.file_seqs(path), [1, 2, 3, 4, 5])
        del sink                                          # the sensor is killed: nothing is finished or flushed
        sink2 = sensor.Sink("127.0.0.1", port, False, queue_file=path)
        self.assertEqual(self.waiting_seqs(sink2), [1, 2, 3, 4, 5])
        gw = self.make()
        self.serve(gw, port)                              # the gateway starts
        sink2.send(json.dumps(reading(seq=6)))
        self.assertEqual(sink2.finish(5), 0)
        self.assertEqual([r["seq"] for _, r in gw.buf], [1, 2, 3, 4, 5, 6])     # in order
        self.assertEqual(slurp(path), b"")                # everything is confirmed: nothing is kept

    def test_the_queue_file_keeps_what_is_not_confirmed(self):
        port = free_port()
        path = os.path.join(self.dir, "queue.jsonl")
        sink = sensor.Sink("127.0.0.1", port, False, queue_file=path)
        sink.send(json.dumps(reading(seq=1)))
        self.assertEqual(sink.finish(0.1), 1)             # the end of the run, the gateway never came
        self.assertEqual(self.file_seqs(path), [1])

    def test_a_cut_last_line_of_the_queue_file_is_skipped(self):
        path = os.path.join(self.dir, "queue.jsonl")
        first, second = json.dumps(reading(seq=1)), json.dumps(reading(seq=2))
        with open(path, "w") as f:
            f.write(first + "\n" + second + "\n" + json.dumps(reading(seq=3))[:20])    # cut by a crash
        sink = sensor.Sink("127.0.0.1", free_port(), False, queue_file=path)
        self.assertEqual(self.waiting_seqs(sink), [1, 2])
        self.assertEqual(self.file_seqs(path), [1, 2])    # the file is clean again: the next line starts a new line
        sink.send(json.dumps(reading(seq=4)))
        self.assertEqual(self.file_seqs(path), [1, 2, 4])

    def test_a_missing_queue_file_is_no_problem(self):
        path = os.path.join(self.dir, "none.jsonl")
        sink = sensor.Sink("127.0.0.1", free_port(), False, queue_file=path)
        self.assertEqual(len(sink.waiting), 0)

    def test_the_queue_file_is_written_again_at_most_once_per_second(self):
        port = free_port()
        path = os.path.join(self.dir, "queue.jsonl")
        sink = sensor.Sink("127.0.0.1", port, False, queue_file=path)
        sink.send(json.dumps(reading(seq=1)))
        sink.send(json.dumps(reading(seq=2)))
        with sink.lock:                                   # an answer removes the oldest reading
            sink.waiting.popleft()
            sink.file_dirty = True
        sink.next_save = time.monotonic() + 60            # the file was written just now
        sink.send(json.dumps(reading(seq=3)))             # so it is not written again yet
        self.assertEqual(self.file_seqs(path), [1, 2, 3])
        sink.next_save = 0.0                              # a second has passed
        sink.save_queue_file()
        self.assertEqual(self.file_seqs(path), [2, 3])

    def alarm(self, seq):
        return json.dumps(reading(seq=seq, value=9000))   # 90.00 degrees: outside 10..35

    def normal(self, seq):
        return json.dumps(reading(seq=seq))

    def full_queue(self, queue_max, lines):
        """A sink without a gateway that was given the lines; what the sensor printed on stderr."""
        sink = sensor.Sink("127.0.0.1", free_port(), False, queue_max=queue_max)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            for line in lines:
                sink.send(line)
        return sink, err.getvalue()

    def test_a_full_queue_keeps_the_newest_readings_and_all_alarms(self):
        lines = [self.normal(1), self.alarm(2), self.normal(3), self.normal(4), self.alarm(5),
                 self.normal(6), self.normal(7), self.normal(8)]
        sink, err = self.full_queue(5, lines)
        self.assertEqual(self.waiting_seqs(sink), [2, 5, 6, 7, 8])
        self.assertEqual((sink.dropped, sink.dropped_alarms), (3, 0))
        self.assertEqual(err.count("queue full: dropping the oldest normal readings"), 1)   # logged once

    def test_a_queue_of_alarms_drops_the_oldest_alarm(self):
        sink, err = self.full_queue(2, [self.alarm(1), self.alarm(2), self.alarm(3)])
        self.assertEqual(self.waiting_seqs(sink), [2, 3])
        self.assertEqual((sink.dropped, sink.dropped_alarms), (0, 1))
        self.assertIn("every waiting reading is an alarm", err)

    def test_a_new_normal_reading_does_not_push_out_an_alarm(self):
        sink, _ = self.full_queue(2, [self.alarm(1), self.alarm(2), self.normal(3)])
        self.assertEqual(self.waiting_seqs(sink), [1, 2])        # the new normal reading is the one that goes
        self.assertEqual((sink.dropped, sink.dropped_alarms), (1, 0))

    def test_a_full_queue_never_drops_a_reading_that_was_sent_on_this_connection(self):
        sink, _ = self.full_queue(3, [self.normal(1), self.normal(2), self.normal(3)])
        sink.written = 1                                  # reading 1 was sent, its answer is still to come
        with contextlib.redirect_stderr(io.StringIO()):
            sink.send(self.normal(4))
        self.assertEqual(self.waiting_seqs(sink), [1, 3, 4])

    def test_a_full_queue_is_also_cut_in_the_queue_file(self):
        path = os.path.join(self.dir, "queue.jsonl")
        sink = sensor.Sink("127.0.0.1", free_port(), False, queue_max=2, queue_file=path)
        with contextlib.redirect_stderr(io.StringIO()):
            for i in range(1, 5):
                sink.send(self.normal(i))
        self.assertEqual(self.waiting_seqs(sink), [3, 4])
        self.assertEqual(sink.finish(0.1), 2)
        self.assertEqual(self.file_seqs(path), [3, 4])

    def test_without_a_queue_file_nothing_is_written(self):
        sink = sensor.Sink("127.0.0.1", free_port(), False)
        for i in range(1, 4):
            sink.send(self.normal(i))
        self.assertEqual(sink.finish(0.1), 3)
        self.assertEqual((sink.dropped, sink.dropped_alarms, sink.queue_max), (0, 0, sensor.QUEUE_MAX))
        self.assertEqual(os.listdir(self.dir), [])

    def test_is_alarm(self):
        self.assertFalse(sensor.is_alarm(self.normal(1)))
        self.assertTrue(sensor.is_alarm(self.alarm(1)))
        self.assertTrue(sensor.is_alarm(json.dumps(reading(kind="humidity", value=250, scale=10))))   # 25.0 < 30
        self.assertFalse(sensor.is_alarm(json.dumps(reading(value=1000))))        # 10.00 is the lowest normal value
        self.assertFalse(sensor.is_alarm("not json"))

    def test_check_finds_a_missing_reading(self):
        entries = [{"readings": {("GW01", "AGRI_001", s) for s in (1, 2, 3, 5, 6)}},
                   {"readings": {("GW01", "AGRI_002", s) for s in (10, 11, 5000, 5001)}}]   # 5000: restarted
        self.assertEqual(check_batches.missing_readings(entries), [("GW01", "AGRI_001", 1, [4])])

    def test_check_knows_a_short_restart_from_a_loss(self):
        """Two runs in one outbox (sites.sh used the folder again): numbers from the clock jump by less than
        RESTART_JUMP, but by far more than the time between the readings allows."""
        def entry(points):
            return {"readings": {("GW01", "AGRI_001", n) for n, _ in points},
                    "times": {("GW01", "AGRI_001", n): ts for n, ts in points}}
        first_run = [(100 + i, 1000 + 2 * i) for i in range(20)]                # a reading every 2 s
        restart = [(400 + i, 1070 + 2 * i) for i in range(20)]                  # 281 numbers on, 32 s later
        self.assertEqual(check_batches.missing_readings([entry(first_run), entry(restart)]), [])
        lost = [(119 + 40 + i, 1038 + 80 + 2 * i) for i in range(20)]           # 40 numbers on, 80 s later: lost
        self.assertEqual(check_batches.missing_readings([entry(first_run), entry(lost)]),
                         [("GW01", "AGRI_001", 39, [120, 121, 122, 123, 124])])


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestSensorPause(TmpDirCase):
    """--pause-file (the page's "Stop sensors"): no readings while the file exists, and no number is used up."""

    def test_pause_follows_the_file(self):
        path = os.path.join(self.dir, "stopped")
        pause = sensor.Pause(path)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertFalse(pause.on())
            open(path, "w").close()
            self.assertTrue(pause.on())
            self.assertTrue(pause.on())
            os.remove(path)
            self.assertFalse(pause.on())
            self.assertFalse(sensor.Pause(None).on())
        self.assertEqual([line.split()[1] for line in err.getvalue().splitlines()], ["stopped", "resumed:"])

    def test_waiting_readings_still_go_out_while_stopped(self):
        port = free_port()
        sink = sensor.Sink("127.0.0.1", port, False)
        sink.send(json.dumps(reading()))                  # no gateway yet: it waits
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", port))
            listener.listen()
            listener.settimeout(5)
            sink.next_connect = 0.0
            sink.idle()
            conn = listener.accept()[0]
            with conn:
                self.assertIn(b"AGRI_001", conn.recv(4096))
        sink.finish(0)

    def test_idle_prints_nothing_in_a_dry_run(self):
        sink = sensor.Sink("127.0.0.1", free_port(), True)
        sink.idle()
        self.assertIsNone(sink.sock)

    def test_a_stopped_sensor_goes_on_with_the_next_number(self):
        path = os.path.join(self.dir, "stopped")
        open(path, "w").close()                           # stopped from the start
        proc = subprocess.Popen([sys.executable, os.path.join(HERE, "sensor.py"), "--sensors", "2", "--interval", "0.1",
                                 "--duration", "3", "--stdout", "--seq-start", "100", "--pause-file", path],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            time.sleep(1.0)
            os.remove(path)                               # resume ...
            time.sleep(0.6)
            open(path, "w").close()                       # ... stop again ...
            time.sleep(0.6)
            os.remove(path)                               # ... and resume
            out, err = proc.communicate(timeout=30)
        finally:
            proc.kill()
        readings = [json.loads(line) for line in out.splitlines()]
        for name in ("AGRI_001", "AGRI_002"):
            numbers = [r["seq"] for r in readings if r["sensor_id"] == name]
            self.assertEqual(numbers, list(range(100, 100 + len(numbers))), err)      # no hole
            self.assertTrue(3 <= len(numbers) < 22, "%d readings in 3 s with about 1.6 s stopped" % len(numbers))
        times = sorted(r["ts"] for r in readings)
        self.assertGreaterEqual(len(times), 6)
        self.assertEqual(err.count("sensor: stopped"), 2, err)

    def test_the_programs_have_the_options(self):
        for program, option in (("sensor.py", "--pause-file"), ("gateway.py", "--offline-file")):
            done = subprocess.run([sys.executable, os.path.join(HERE, program), "--help"],
                                  capture_output=True, text=True, timeout=30)
            self.assertIn(option, done.stdout)


class TestEndToEnd(TmpDirCase):
    def test_sensor_to_gateway_dry_run(self):
        port = free_port()
        out = os.path.join(self.dir, "outbox")
        gw = subprocess.Popen([sys.executable, os.path.join(HERE, "gateway.py"), "--B", "15", "--T", "2",
                               "--listen-port", str(port), "--outbox", out, "--submit", "dry"],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            for _ in range(50):                           # wait until it listens
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                    break
                except OSError:
                    time.sleep(0.1)
            sn = subprocess.run([sys.executable, os.path.join(HERE, "sensor.py"), "--sensors", "4",
                                 "--interval", "0.4", "--duration", "4", "--port", str(port),
                                 "--silent-sensor", "AGRI_004", "--silent-after", "2", "--seed", "5"],
                                capture_output=True, text=True, timeout=30)
            self.assertEqual(sn.returncode, 0, sn.stderr)
            sent = int(sn.stderr.split("sent ")[1].split()[0])
            time.sleep(0.5)
        finally:
            gw.send_signal(signal.SIGTERM)
            log = gw.communicate(timeout=15)[0]
        files = sorted(f for f in os.listdir(out) if f.startswith("batch-") and f.endswith(".json"))
        self.assertGreaterEqual(len(files), 2, log)
        total, seen = 0, set()
        for f in files:
            data = slurp(os.path.join(out, f))
            self.assertIn(hashlib.sha256(data).hexdigest(), f)
            self.assertEqual(slurp(os.path.join(out, f + ".status"), "r"), "sent")
            obj = json.loads(data)
            layout.check_metadata(obj)
            for r in layout.decode_batch(obj):
                total += 1
                seen.add((r["sensor"], r["seq"]))
        self.assertEqual(total, sent, log)
        self.assertEqual(len(seen), total)                # no duplicates
        self.assertIn("wait of oldest", log)
        silent = [s for s, _ in seen if s == "AGRI_004"]
        self.assertTrue(len(silent) < total / 4)          # the silent sensor sent less than its share

    def test_kill_9_of_the_gateway_loses_no_reading(self):
        port = free_port()
        out = os.path.join(self.dir, "outbox")
        def start_gateway():                              # B and T large: the readings wait in buffer.jsonl
            proc = subprocess.Popen([sys.executable, os.path.join(HERE, "gateway.py"), "--B", "1000", "--T", "30",
                                     "--listen-port", str(port), "--outbox", out, "--submit", "dry"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(50):
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                    return proc
                except OSError:
                    time.sleep(0.1)
            return proc
        gw = start_gateway()
        sn = subprocess.Popen([sys.executable, os.path.join(HERE, "sensor.py"), "--sensors", "3", "--interval", "0.1",
                               "--duration", "5", "--port", str(port), "--seed", "7"],
                              stderr=subprocess.PIPE, text=True)
        try:
            time.sleep(1.5)
            gw.kill()                                     # kill -9: no flush, no goodbye
            gw.wait()
            time.sleep(1.5)                               # the sensors go on measuring; the readings wait
            gw = start_gateway()
            err = sn.communicate(timeout=30)[1]
        finally:
            sn.kill()
            gw.send_signal(signal.SIGTERM)                # a normal stop writes the buffer as a batch
            gw.wait(timeout=30)
        self.assertIn(" 0 not confirmed, 0 dropped", err)
        confirmed = int(err.split("sent ")[1].split()[0])
        seqs = {}
        for f in os.listdir(out):
            if f.startswith("batch-") and f.endswith(".json"):
                for r in layout.decode_batch(json.loads(slurp(os.path.join(out, f)))):
                    seqs.setdefault(r["sensor"], []).append(r["seq"])
        self.assertEqual(sum(len(v) for v in seqs.values()), confirmed, err)
        for sensor_id, found in seqs.items():            # every number from 1 to the last one, each once
            self.assertEqual(sorted(found), list(range(1, max(found) + 1)), sensor_id)


if __name__ == "__main__":
    unittest.main()
