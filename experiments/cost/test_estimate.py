#!/usr/bin/env python3
"""Tests of estimate.py: the formulas against the measured numbers, the splitting and the yearly counts.

  python3 -m unittest -v        (in this folder; standard library, no network, no chain)
"""
from __future__ import annotations

import ast
import contextlib
import csv
import io
import json
import os
import sys
import unittest

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import estimate as e  # noqa: E402
import layout  # noqa: E402  (estimate.py put ../pipeline on the path)

PHASE3 = os.path.join(HERE, "..", "contract", "phase3")


def phase3_costs():
    with open(os.path.join(PHASE3, "results", "costs.csv")) as f:
        return {(r["variant"], int(r["registry_keys"])): r for r in csv.DictReader(f)}


def run(*args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        e.main(list(args))
    return out.getvalue()


class Measured(unittest.TestCase):
    def test_fee_formula_reproduces_fees_paid_on_the_test_chain(self):
        for _, size, paid in e.REAL_TX:
            self.assertLessEqual(abs(paid - e.tx_fee(size, e.PRIVATE, e.CODE_UNITS)), 2)

    def test_mainnet_fee_by_hand(self):
        # 155381 + 44 * 1000 + ceil(0.0577 * 130000 + 0.0000721 * 45000000 = 10745.5)
        self.assertEqual(e.tx_fee(1000, e.MAINNET, (130000, 45000000)), 155381 + 44000 + 10746)
        self.assertEqual(e.tx_fee(1000, e.MAINNET, (0, 0), 688), 155381 + 44000 + 15 * 688)

    def test_parts_of_the_real_transaction_add_up(self):
        self.assertEqual(sum(b for _, b in e.TX_PARTS), 1669)

    def test_overhead_covers_real_transactions(self):
        # the real 1-reading batch: 1310 bytes, its metadata value was 44 bytes
        self.assertTrue(1260 <= 1310 - 44 <= e.OVERHEAD_SCRIPT)
        with open(os.path.join(PHASE3, "batch100.json")) as f:
            meta = layout.cbor_len(json.load(f)["9000"])
        self.assertTrue(0 <= e.OVERHEAD_SCRIPT - (2289 - meta) <= 10)
        self.assertTrue(0 <= e.OVERHEAD_REF - (1633 - meta) <= 10)
        self.assertTrue(0 <= e.OVERHEAD_PLAIN - (1264 - meta) <= 10)

    def test_units_match_the_phase3_measurements(self):
        costs = phase3_costs()
        for variant, letter in (("script", "S"), ("ref", "R")):
            for keys in (3, 10, 50):
                mem, steps = e.measured_units(keys, variant)
                row = costs[(letter, keys)]
                self.assertAlmostEqual(mem, int(row["measured_mem"]), delta=100)
                self.assertAlmostEqual(steps, int(row["measured_steps"]), delta=1000)
        self.assertEqual(int(costs[("S", 3)]["tx_bytes"]) - int(costs[("R", 3)]["tx_bytes"]), e.REF_SAVES_BYTES)
        self.assertEqual(int(costs[("S", 3)]["script_bytes_in_tx"]), e.SCRIPT_BYTES)

    def test_registry_minimum_matches_cardano_cli(self):
        self.assertEqual(e.registry_min(1), 1224040)
        self.assertEqual(e.registry_min(5), 1741240)


class Units(unittest.TestCase):
    def test_todays_values_while_they_are_enough(self):
        self.assertEqual(e.declared_units(1), e.CODE_UNITS)
        self.assertEqual(e.declared_units(11), e.CODE_UNITS)
        mem, steps = e.declared_units(12)
        self.assertNotEqual((mem, steps), e.CODE_UNITS)
        self.assertGreaterEqual(mem, e.measured_units(12)[0])
        self.assertGreaterEqual(steps, e.measured_units(12)[1])

    def test_large_registry_stays_far_below_the_mainnet_limit(self):
        mem, steps = e.declared_units(20)
        self.assertLess(mem, e.MAINNET["max_tx_mem"])
        self.assertLess(steps, e.MAINNET["max_tx_steps"])


class Splitting(unittest.TestCase):
    def test_capacity_is_the_largest_that_fits(self):
        for sensors in (6, 8, 10, 26):
            for interval in (1, 5, 15):
                for room in (e.code_meta_room(), e.ledger_meta_room()):
                    n = e.capacity(sensors, interval, room)
                    self.assertLessEqual(e.meta_bytes(sensors, interval, n), room)
                    self.assertGreater(e.meta_bytes(sensors, interval, n + 1), room)

    def test_gateway_code_agrees_that_it_fits(self):
        n = e.capacity(6, 5, e.code_meta_room())
        self.assertTrue(layout.fits(layout.build_batch(e.GATEWAY_ID, e.BATCH_NO, e.make_readings(6, 5, n))))
        self.assertFalse(layout.fits(layout.build_batch(e.GATEWAY_ID, e.BATCH_NO, e.make_readings(6, 5, n + 1))))

    def test_largest_transaction_is_inside_the_network_limit(self):
        n = e.capacity(6, 5, e.ledger_meta_room())
        size = e.OVERHEAD_SCRIPT + e.meta_bytes(6, 5, n)
        self.assertLessEqual(size, e.MAINNET["max_tx_size"])
        self.assertGreater(size, e.MAINNET["max_tx_size"] - 40)

    def test_readings_follow_the_gateway_rules(self):
        for r in e.make_readings(10, 5, 50, start=7):
            self.assertEqual(layout.parse_reading(r), r)


class OneYear(unittest.TestCase):
    def test_small_every_five_minutes(self):
        y = e.customer_year([6], 5, 5)
        self.assertEqual((y.readings, y.transactions), (630720, 105120))
        per_tx = e.tx_fee(e.OVERHEAD_SCRIPT + e.meta_bytes(6, 5, 6), e.MAINNET, e.CODE_UNITS)
        self.assertAlmostEqual(y.fee_ada, 105120 * per_tx / 1e6, places=6)
        self.assertEqual(y.meta_bytes, 105120 * e.meta_bytes(6, 5, 6))

    def test_every_write_interval_carries_the_same_readings(self):
        for name, sites in e.CUSTOMERS:
            for interval in e.INTERVALS:
                counts = {round(e.customer_year(sites, interval, w).readings) for w, _ in e.WRITES}
                self.assertEqual(counts, {sum(sites) * 365 * 1440 // interval}, name)

    def test_rare_readings_one_transaction_each_time(self):
        y = e.customer_year([6], 15, 5)
        self.assertEqual(y.transactions, 365 * 96)
        self.assertEqual(y.transactions, e.customer_year([6], 15, 15).transactions)

    def test_daily_batches_are_split(self):
        full = e.capacity(10, 1, e.code_meta_room())
        per_day = -(-10 * 1440 // full)
        self.assertGreater(per_day, 1)
        y = e.site_year(10, 1, 1440, 20)
        self.assertEqual(y.transactions, 365 * per_day)
        self.assertEqual(y.readings, 365 * 14400)
        self.assertLessEqual(y.tx_bytes / y.transactions, e.MAINNET["max_tx_size"])

    def test_writing_less_often_is_cheaper(self):
        for _, sites in e.CUSTOMERS:
            fees = [e.customer_year(sites, 5, w).fee_ada for w, _ in e.WRITES]
            self.assertTrue(fees[0] > fees[1] > fees[2])

    def test_options(self):
        sites = [6, 6, 8, 6]
        today = e.customer_year(sites, 5, 5).fee_ada
        self.assertLess(e.customer_year(sites, 5, 5, "ref").fee_ada, today)
        self.assertLess(e.customer_year(sites, 5, 5, "plain").fee_ada, e.customer_year(sites, 5, 5, "ref").fee_ada)
        self.assertLess(e.customer_year(sites, 5, 5, tight=True).fee_ada, today)
        with self.assertRaises(ValueError):
            e.customer_year(sites, 5, 5, "nonsense")

    def test_fingerprint_does_not_depend_on_the_amount_of_data(self):
        a = e.customer_year([6], 1, 1440, "fingerprint")
        b = e.customer_year([200], 15, 1440, "fingerprint")
        self.assertEqual((a.transactions, b.transactions), (365, 365))
        self.assertAlmostEqual(a.fee_ada, b.fee_ada, delta=0.05)
        self.assertLess(a.meta_bytes / a.transactions, 100)


class LockedAndSetup(unittest.TestCase):
    def test_locked_ada_grows_with_gateways_only(self):
        one, four = e.locked_ada(1), e.locked_ada(4)
        self.assertAlmostEqual(one["total"], one["stuck"] + one["recoverable"])
        self.assertEqual(one["recoverable"], 5.0)
        self.assertEqual(four["recoverable"], 20.0)
        self.assertAlmostEqual(one["stuck"], (1047330 + 1224040) / 1e6)
        self.assertAlmostEqual(e.locked_ada(1, ref=True)["recoverable"], 8.85745)

    def test_one_time_fees(self):
        small = e.one_time_fees(1)
        self.assertEqual(small["add the other gateways to the list (0)"], 0)
        self.assertLess(sum(small.values()), 1)
        self.assertGreater(sum(e.one_time_fees(20).values()), sum(e.one_time_fees(4).values()))


class CommandLine(unittest.TestCase):
    def rows(self, text, start):
        return [line for line in text.splitlines() if line.startswith(start)]

    def chf_of_first_main_row(self, text):
        return float(self.rows(text, "small (1 site, 6 sensors)")[0].split()[-4].replace(",", ""))

    def test_default_output(self):
        text = run()
        for heading in ("Check: the formula", "One year, one reading per sensor every 5 minutes",
                        "NOT in today's code", "ADA tied up", "Which change saves most", "Not included"):
            self.assertIn(heading, text)

    def test_interval_option(self):
        self.assertIn("every 15 minutes", run("--interval", "15"))

    def test_price_options_scale_the_money(self):
        base = self.chf_of_first_main_row(run())
        for args in (["--usd", str(2 * e.ADA_USD)], ["--chf", str(2 * e.ADA_CHF)]):
            self.assertAlmostEqual(self.chf_of_first_main_row(run(*args)), 2 * base, delta=2)

    def test_bad_values_are_refused(self):
        for args in (["--usd", "0"], ["--chf", "-1"], ["--interval", "0"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                run(*args)


class Python38(unittest.TestCase):
    def test_syntax(self):
        for name in ("estimate.py", "test_estimate.py"):
            with open(os.path.join(HERE, name)) as f:
                ast.parse(f.read(), feature_version=(3, 8))


if __name__ == "__main__":
    unittest.main()
