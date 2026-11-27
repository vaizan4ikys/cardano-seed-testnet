"""Tests for reader.py and server.py with a simulated Kupo and a simulated node tip (no chain, no network).

Run:  python3 -m unittest -v test_reader   (in this folder; Python 3.8 or newer)
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import layout
import reader
import sensor
import server

ADDR_A = "addr_test1_gateway_a"
ADDR_B = "addr_test1_gateway_b"
ADDR_X = "addr_test1_somebody_else"
GATEWAYS = {"GW01": ADDR_A, "GW02": ADDR_B}
POLICY = "4007b3caeeeb9cc4d131463e3972553aadb29ca6a54cde26216bbc85"


def make_obj(gw="GW01", no=1, t0=1000, groups=None):
    groups = groups if groups is not None else [["AGRI_001", 1, 100, [[0, 2450, 1], [5, 2460, 2]]]]
    return {"1000": [1, gw, no, t0, groups]}


class FakeClock:
    def __init__(self, t=5000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeKupo:
    """Chain data kept as a list of transactions; answers like Kupo (health, matches, batch)."""

    def __init__(self):
        self.txs = []          # dicts: slot, txid, header, owner, receipts, obj
        self.down = False
        self.checkpoint = 0

    def add(self, slot, txid, obj, owner=ADDR_A, receipts=1, header=None):
        self.txs.append({"slot": slot, "txid": txid, "header": header or ("h%d" % slot), "owner": owner,
                         "receipts": receipts, "obj": obj})
        self.checkpoint = max(self.checkpoint, slot)

    def remove(self, txid):
        self.txs = [t for t in self.txs if t["txid"] != txid]

    def _check(self):
        if self.down:
            raise urllib.error.URLError("connection refused")

    def health(self):
        self._check()
        return {"checkpoint": self.checkpoint, "node_tip": self.checkpoint, "connected": True, "synced": 1.0}

    def matches(self, after_slot):
        self._check()
        out = []
        for t in sorted(self.txs, key=lambda t: t["slot"]):
            if t["slot"] > after_slot:
                assets = {"%s.%s" % (POLICY, reader.RECEIPT_HEX): t["receipts"]} if t["receipts"] else {}
                for idx in (0, 1):       # output 1 is some other output (must be ignored)
                    out.append({"transaction_id": t["txid"], "output_index": idx,
                                "address": t["owner"] if idx == 0 else ADDR_X,
                                "value": {"coins": 1000000, "assets": assets if idx == 0 else {}},
                                "created_at": {"slot_no": t["slot"], "header_hash": t["header"]}})
        return out

    def batch(self, slot, txid):
        self._check()
        for t in self.txs:
            if t["txid"] == txid and t["slot"] == slot:
                if t["obj"] is None:
                    return None, None, t["header"]
                return t["obj"], layout.batch_hash(layout.dump(t["obj"])), t["header"]
        return None, None, None


class FakeTip:
    def __init__(self, block=1000, slot=5000):
        self.block, self.slot, self.down = block, slot, False

    def get(self):
        if self.down:
            raise RuntimeError("node not reachable")
        return {"block": self.block, "slot": self.slot, "hash": "tip%d" % self.block}

    def advance(self, blocks):
        self.block += blocks
        self.slot += blocks * 5


class ReaderTest(unittest.TestCase):
    def setUp(self):
        self.kupo, self.tip, self.clock = FakeKupo(), FakeTip(), FakeClock()
        self.logs = []
        self.rd = self.make()

    def make(self, **kw):
        args = dict(gateways=GATEWAYS, final_depth=60, window=300, silent_after=30, clock=self.clock,
                    log=self.logs.append)
        args.update(kw)
        return reader.Reader(self.kupo, self.tip, **args)

    def poll(self, rd=None):
        rd = rd or self.rd
        self.assertTrue(rd.poll_tip())
        self.assertTrue(rd.poll_once())

    def batch(self, state, i=0):
        return state["batches"][i]

    # ---------------------------------------------------------- normal flow

    def test_normal_flow(self):
        self.poll()                                    # empty chain
        self.assertEqual(self.rd.state()["counts"]["batches"], 0)
        self.kupo.add(4990, "t1", make_obj(no=1, t0=1000), receipts=7)
        self.kupo.add(4995, "t2", make_obj(no=2, t0=1010, groups=[["AGRI_001", 1, 100, [[0, 2470, 3]]],
                                                                    ["AGRI_002", 2, 10, [[1, 655, 1]]]]), receipts=8)
        self.poll()
        s = self.rd.state()
        self.assertEqual(s["counts"]["batches"], 2)
        self.assertEqual(s["counts"]["readings"], 4)
        b = self.batch(s)                              # newest first
        self.assertEqual((b["txid"], b["slot"], b["receipts"], b["readings"]), ("t2", 4995, 8, 2))
        self.assertEqual(b["signer"], ADDR_A)          # output #0, not output #1
        self.assertEqual(b["signer_name"], "GW01")
        self.assertEqual(b["hash"], layout.batch_hash(layout.dump(make_obj(no=2, t0=1010, groups=[
            ["AGRI_001", 1, 100, [[0, 2470, 3]]], ["AGRI_002", 2, 10, [[1, 655, 1]]]]))))
        self.assertEqual(b["warnings"], [])
        sens = {x["sensor"]: x for x in s["sensors"]}
        self.assertEqual(sorted(sens), ["AGRI_001", "AGRI_002"])
        self.assertEqual(sens["AGRI_001"]["count"], 3)
        self.assertEqual(sens["AGRI_001"]["latest"], 24.7)
        self.assertEqual(sens["AGRI_001"]["unit"], "°C")
        self.assertEqual(sens["AGRI_002"]["text"], "65.5")
        self.assertEqual([p[1] for p in sens["AGRI_001"]["points"]], [24.5, 24.6, 24.7])
        gw = {g["name"]: g for g in s["gateways"]}
        self.assertEqual((gw["GW01"]["batches"], gw["GW01"]["readings"], gw["GW01"]["receipts"]), (2, 4, 8))
        self.assertEqual(gw["GW02"]["batches"], 0)
        self.assertTrue(s["kupo"]["ok"])

    def test_no_double_counting_when_window_is_read_again(self):
        self.kupo.add(4990, "t1", make_obj())
        for _ in range(4):
            self.poll()
        s = self.rd.state()
        self.assertEqual((s["counts"]["batches"], s["counts"]["readings"]), (1, 2))

    def test_same_readings_in_two_batches_count_once(self):
        # a gateway that sent the same batch twice (at-least-once) makes two transactions
        self.kupo.add(4990, "t1", make_obj())
        self.kupo.add(4992, "t2", make_obj())
        self.poll()
        s = self.rd.state()
        self.assertEqual(s["counts"]["batches"], 2)
        self.assertEqual(s["sensors"][0]["count"], 2)

    # ---------------------------------------------------------- foreign layouts

    def test_foreign_layout_skipped_counted_logged_once(self):
        old = {"1000": {"t": "2026-11-12T04:19:24Z", "temp": 2450, "scale": 100, "sensor": "AGRI_001"}}
        wrong_list = {"1000": [2, "GW01", 1, 5, []]}           # list, but another version
        broken = {"1000": [1, "GW01", 1, 5, [["S", 11, 100, [[0, 1, 1]]]]]}  # unknown kind code (1-10 are used)
        self.kupo.add(100, "o1", old)
        self.kupo.add(101, "o2", wrong_list)
        self.kupo.add(102, "o3", broken)
        self.kupo.add(103, "n1", None)                          # no metadata at all
        self.kupo.add(4990, "t1", make_obj())
        self.poll()
        self.poll()
        s = self.rd.state()
        self.assertEqual(s["counts"]["skipped_foreign"], 3)
        self.assertEqual(s["counts"]["other_transactions"], 1)
        self.assertEqual(s["counts"]["batches"], 1)
        self.assertEqual(len([m for m in self.logs if "not our layout" in m]), 1)

    def test_health_answers_of_kupo(self):
        js = ('{"connection_status":"connected","most_recent_checkpoint":5700,"most_recent_node_tip":5701,'
              '"seconds_since_last_block":4,"network_synchronization":1.00000,"configuration":{"indexes":"installed"}}')
        prom = ("# TYPE kupo_connection_status gauge\nkupo_connection_status  1.0\n# TYPE kupo_most_recent_checkpoint counter\n"
                "kupo_most_recent_checkpoint  5700\nkupo_most_recent_node_tip  5701\nkupo_network_synchronization  1.0\n")
        for text in (js, prom):
            self.assertEqual(reader.parse_health(text), {"checkpoint": 5700, "node_tip": 5701, "connected": True, "synced": 1.0})
        self.assertFalse(reader.parse_health('{"connection_status":"disconnected","most_recent_checkpoint":null}')["connected"])

    def test_parse_our_batch(self):
        got = reader.parse_our_batch(make_obj())
        self.assertEqual(got["gateway"], "GW01")
        self.assertEqual(len(got["readings"]), 2)
        for bad in ({"1000": {"a": 1}}, {"1000": [1, "G", 1, 1]}, {"1000": [1, "G", True, 1, []]},
                    {"1000": [1, "G", 1, 1, [["S", 1, 0, []]]]}, {"1000": [1, "G", 1, 1, [["S", 1, 100, [[1, 2]]]]]},
                    {"1000": [1, "G", 1, 1, [["S", 1, 100, [[1, 2.5, 3]]]]]}, {"674": 1}):
            with self.assertRaises(ValueError):
                reader.parse_our_batch(bad)

    # ---------------------------------------------------------- rollback

    def test_rollback_detected_and_readings_dropped(self):
        self.kupo.add(4990, "t1", make_obj(no=1))
        self.kupo.add(4996, "t2", make_obj(no=2, groups=[["AGRI_002", 2, 10, [[0, 500, 1]]]]))
        self.poll()
        self.assertEqual(len(self.rd.state()["sensors"]), 2)
        self.kupo.remove("t2")                       # the block is gone
        self.poll()
        s = self.rd.state()
        self.assertEqual(self.batch(s)["status"], "rolled back")
        self.assertIsNone(self.batch(s)["depth"])
        self.assertEqual(s["counts"]["rolled_back"], 1)
        self.assertEqual([x["sensor"] for x in s["sensors"]], ["AGRI_001"])
        self.assertEqual(s["counts"]["readings"], 2)
        # the same transaction comes back in another block: counted again from depth 1
        self.kupo.add(5002, "t2", make_obj(no=2, groups=[["AGRI_002", 2, 10, [[0, 500, 1]]]]))
        self.tip.advance(1)
        self.poll()
        s = self.rd.state()
        self.assertEqual(self.batch(s)["status"], "in a block")
        self.assertEqual(self.batch(s)["slot"], 5002)
        self.assertEqual(self.batch(s)["reorgs"], 1)
        self.assertEqual(len(s["sensors"]), 2)

    def test_rollback_found_outside_the_window(self):
        # the batch is older than the window; the extra question about it still notices the rollback
        rd = self.make(window=20)
        self.kupo.add(4960, "t1", make_obj(no=1))
        self.poll(rd)
        self.kupo.add(5000, "t9", make_obj(no=9))      # moves the cursor ahead: slot 4960 is outside the window now
        self.poll(rd)
        self.kupo.remove("t1")
        self.poll(rd)
        states = {b["txid"]: b["status"] for b in rd.state()["batches"]}
        self.assertEqual(states["t1"], "rolled back")
        self.assertEqual(states["t9"], "in a block")

    def test_changed_header_restarts_the_depth(self):
        self.poll()
        self.kupo.add(5000, "t1", make_obj(), header="aaa")
        self.poll()
        self.tip.advance(10)
        self.poll()
        self.assertEqual(self.batch(self.rd.state())["depth"], 11)
        # the same transaction is now in another block, at a new slot near the tip
        self.kupo.txs[0].update({"header": "bbb", "slot": 5048})
        self.kupo.checkpoint = 5048
        self.poll()
        b = self.batch(self.rd.state())
        self.assertEqual((b["header"], b["slot"], b["reorgs"], b["status"]), ("bbb", 5048, 1, "in a block"))
        self.assertEqual(b["depth"], 1)

    def test_competing_block_in_the_same_slot_keeps_the_depth(self):
        self.poll()
        self.kupo.add(5000, "t1", make_obj(), header="aaa")
        self.poll()
        self.tip.advance(10)
        self.poll()
        self.kupo.txs[0]["header"] = "bbb"
        self.poll()
        b = self.batch(self.rd.state())
        self.assertEqual((b["header"], b["reorgs"], b["depth"]), ("bbb", 1, 11))

    def test_kupo_behind_does_not_look_like_a_rollback(self):
        self.kupo.add(4990, "t1", make_obj())
        self.poll()
        self.kupo.checkpoint = 1000                  # Kupo is rebuilding its database and has not reached slot 4990
        self.kupo.remove("t1")
        self.poll()
        self.assertEqual(self.batch(self.rd.state())["status"], "in a block")

    # ---------------------------------------------------------- depth, final, estimate

    def test_depth_counting_and_final(self):
        self.poll()                                  # first round done: later batches are "first seen live"
        self.kupo.add(5000, "t1", make_obj())
        self.poll()
        b = self.batch(self.rd.state())
        self.assertEqual((b["block"], b["depth"], b["status"], b["estimate"]), (1000, 1, "in a block", False))
        self.tip.advance(4)
        self.poll()
        self.assertEqual(self.batch(self.rd.state())["depth"], 5)
        self.tip.advance(54)                          # tip block 1058: depth 59
        self.poll()
        b = self.batch(self.rd.state())
        self.assertEqual((b["depth"], b["status"]), (59, "in a block"))
        self.assertAlmostEqual(b["progress"], 59 / 60.0)
        self.tip.advance(1)                           # depth 60
        self.poll()
        b = self.batch(self.rd.state())
        self.assertEqual((b["depth"], b["status"], b["progress"]), (60, "final", 1.0))
        self.assertEqual(self.rd.state()["counts"]["final"], 1)

    def test_final_depth_is_configurable_and_final_is_kept(self):
        rd = self.make(final_depth=3)
        self.poll(rd)
        self.kupo.add(5000, "t1", make_obj())
        self.poll(rd)
        self.tip.advance(2)
        self.poll(rd)
        self.assertEqual(self.batch(rd.state())["status"], "final")
        self.kupo.remove("t1")                        # a final batch is not asked about again
        self.poll(rd)
        self.assertEqual(self.batch(rd.state())["status"], "final")

    def test_batches_found_at_start_are_estimates(self):
        # the node tip is block 1000 at slot 5000: 5 slots per block
        self.kupo.add(4000, "t1", make_obj(no=1))
        self.kupo.add(4900, "t2", make_obj(no=2))
        self.poll()
        s = self.rd.state()
        old, new = s["batches"][1], s["batches"][0]
        self.assertTrue(old["estimate"] and new["estimate"])
        self.assertEqual(s["counts"]["estimate"], 2)
        # (5000 - 4000) slots at 0.2 blocks per slot = 200 blocks back
        self.assertEqual(old["depth"], 201)
        self.assertEqual(old["status"], "final")
        self.assertEqual(new["depth"], 21)
        self.assertEqual(new["status"], "in a block")
        self.tip.advance(10)                          # the estimate keeps counting with the real tip
        self.poll()
        self.assertEqual(self.rd.state()["batches"][0]["depth"], 31)
        # a batch that arrives afterwards is not an estimate
        self.tip.advance(1)
        self.kupo.add(self.tip.slot, "t3", make_obj(no=3))
        self.poll()
        self.assertFalse(self.rd.state()["batches"][0]["estimate"])

    def test_batch_found_late_is_an_estimate(self):
        self.poll()
        self.kupo.add(4000, "t1", make_obj())          # appears long after its slot (for example after an outage)
        self.poll()
        self.assertTrue(self.batch(self.rd.state())["estimate"])

    def test_no_tip_yet_then_estimate_filled_in(self):
        self.tip.down = True
        self.kupo.add(4900, "t1", make_obj())
        self.assertFalse(self.rd.poll_tip())
        self.assertTrue(self.rd.poll_once())
        b = self.batch(self.rd.state())
        self.assertIsNone(b["depth"])
        self.assertTrue(self.rd.state()["tip_error"])
        self.tip.down = False
        self.rd.poll_tip()
        b = self.batch(self.rd.state())
        self.assertEqual((b["depth"], b["estimate"]), (21, True))

    # ---------------------------------------------------------- identity

    def test_identity_mismatch_and_unknown_signer(self):
        self.poll()
        self.kupo.add(5000, "t1", make_obj(gw="GW02"), owner=ADDR_A)       # says GW02, signed by GW01's wallet
        self.kupo.add(5001, "t2", make_obj(gw="GW01"), owner=ADDR_X)       # signer is not in the table
        self.kupo.add(5002, "t3", make_obj(gw="GW02"), owner=ADDR_B)       # fine
        self.poll()
        b = {x["txid"]: x for x in self.rd.state()["batches"]}
        self.assertEqual(b["t1"]["signer_name"], "GW01")
        self.assertTrue(b["t1"]["warnings"][0].startswith("identity mismatch"))
        self.assertEqual(b["t2"]["warnings"], ["unknown signer"])
        self.assertIsNone(b["t2"]["signer_name"])
        self.assertEqual(b["t3"]["warnings"], [])
        names = [g["name"] for g in self.rd.state()["gateways"]]
        self.assertEqual(names, ["GW01", "GW02", None])                    # the unknown signer is listed too

    # ---------------------------------------------------------- sensors: range, silent, clocks

    def test_out_of_range(self):
        self.kupo.add(4990, "t1", make_obj(groups=[["AGRI_001", 1, 100, [[0, 2450, 1], [1, 7000, 2]]],
                                                    ["AGRI_002", 2, 10, [[0, 1500, 1]]],
                                                    ["AGRI_003", 3, 10, [[0, 500, 1], [1, 400, 2]]]]))
        self.poll()
        s = {x["sensor"]: x for x in self.rd.state()["sensors"]}
        self.assertTrue(s["AGRI_001"]["out_of_range"])             # 70.00 C is above 60
        self.assertEqual(s["AGRI_001"]["out_of_range_count"], 1)
        self.assertEqual(s["AGRI_001"]["points"][-1][2], 1)
        self.assertTrue(s["AGRI_002"]["out_of_range"])             # 150.0 % is above 100
        self.assertFalse(s["AGRI_003"]["out_of_range"])
        rd = self.make(limits=reader.parse_limits("temperature=-10:80"))
        self.poll(rd)
        s = {x["sensor"]: x for x in rd.state()["sensors"]}
        self.assertFalse(s["AGRI_001"]["out_of_range"])

    def test_silent_alarm_uses_the_server_clock(self):
        # the sensor clock is 10 hours behind the server clock: readings look ancient by their own timestamps
        ts = int(self.clock.t) - 36000
        self.poll()
        self.kupo.add(5000, "t1", make_obj(t0=ts))
        self.poll()
        s = self.rd.state()["sensors"][0]
        self.assertFalse(s["silent"])
        self.assertTrue(s["silent_sensor_clock"])                  # shown for information only
        self.assertGreater(s["age_sensor_clock"], 35000)
        self.assertLess(s["seen_age"], 1)
        self.clock.t += 29
        self.assertFalse(self.rd.state()["sensors"][0]["silent"])
        self.clock.t += 2                                          # 31 s without a new reading from the chain
        s = self.rd.state()["sensors"][0]
        self.assertTrue(s["silent"])
        self.assertEqual(s["seen_age"], 31.0)
        # a new batch arrives (readings with an old timestamp again): not silent any more
        self.kupo.add(5010, "t2", make_obj(no=2, t0=ts + 10, groups=[["AGRI_001", 1, 100, [[0, 2400, 9]]]]))
        self.poll()
        self.assertFalse(self.rd.state()["sensors"][0]["silent"])

    def test_sensor_clock_ahead_does_not_hide_a_silent_sensor(self):
        ts = int(self.clock.t) + 36000                             # timestamps in the future
        self.poll()
        self.kupo.add(5000, "t1", make_obj(t0=ts))
        self.poll()
        self.clock.t += 100
        s = self.rd.state()["sensors"][0]
        self.assertTrue(s["silent"])
        self.assertFalse(s["silent_sensor_clock"])

    # ---------------------------------------------------------- Kupo unreachable

    def test_kupo_unreachable_keeps_old_data(self):
        self.kupo.add(4990, "t1", make_obj())
        self.poll()
        self.kupo.down = True
        self.clock.t += 10
        self.assertTrue(self.rd.poll_tip())
        self.assertFalse(self.rd.poll_once())
        self.assertFalse(self.rd.poll_once())
        s = self.rd.state()
        self.assertFalse(s["kupo"]["ok"])
        self.assertIn("refused", s["kupo"]["error"])
        self.assertGreaterEqual(s["kupo"]["last_ok_age"], 10)
        self.assertEqual((s["counts"]["batches"], s["counts"]["readings"]), (1, 2))
        self.assertEqual(len(s["sensors"]), 1)
        self.assertEqual(len([m for m in self.logs if "indexer unreachable" in m]), 1)
        self.kupo.down = False
        self.kupo.add(5000, "t2", make_obj(no=2))
        self.poll()
        s = self.rd.state()
        self.assertTrue(s["kupo"]["ok"])
        self.assertEqual(s["counts"]["batches"], 2)

    def test_kupo_unreachable_at_start(self):
        self.kupo.down = True
        self.assertFalse(self.rd.poll_once())
        s = self.rd.state()
        self.assertFalse(s["kupo"]["ok"])
        self.assertEqual(s["counts"]["batches"], 0)

    def test_node_unreachable_keeps_tip(self):
        self.poll()
        self.tip.down = True
        self.assertFalse(self.rd.poll_tip())
        s = self.rd.state()
        self.assertEqual(s["tip"]["block"], 1000)
        self.assertIn("not reachable", s["tip_error"])

    # ---------------------------------------------------------- rebuild from Kupo

    def test_state_is_rebuilt_from_kupo(self):
        for i in range(5):
            self.kupo.add(4900 + i * 10, "t%d" % i, make_obj(no=i, t0=1000 + i * 10), receipts=i + 1)
        self.poll()
        first = self.rd.state()
        rd2 = self.make()
        self.poll(rd2)
        second = rd2.state()
        self.assertEqual(second["counts"], first["counts"])
        self.assertEqual([b["txid"] for b in second["batches"]], [b["txid"] for b in first["batches"]])
        self.assertEqual(second["sensors"][0]["points"], first["sensors"][0]["points"])


class BlockRateTest(unittest.TestCase):
    """How long a block takes, for "about N minutes until final"."""

    def watch(self, rate, start, blocks, seconds_per_block=5.0, first_block=100):
        for i in range(blocks + 1):
            rate.add(start + i * seconds_per_block, first_block + i)
        return start + blocks * seconds_per_block

    def test_known_only_after_enough_blocks(self):
        rate = reader.BlockRate()
        end = self.watch(rate, 1000, reader.BLOCK_RATE_MIN_BLOCKS)       # the first look does not count
        self.assertIsNone(rate.seconds_per_block(end))
        rate.add(end + 5, 100 + reader.BLOCK_RATE_MIN_BLOCKS + 1)
        self.assertEqual(rate.seconds_per_block(end + 5), 5.0)

    def test_the_same_block_again_changes_nothing(self):
        rate = reader.BlockRate()
        end = self.watch(rate, 1000, 20)
        rate.add(end + 2, 120)
        self.assertEqual(rate.seconds_per_block(end + 2), 5.0)

    def test_a_chain_that_stands_still_is_not_guessed(self):
        rate = reader.BlockRate()
        end = self.watch(rate, 1000, 20)
        self.assertIsNone(rate.seconds_per_block(end + reader.BLOCK_STALL_S + 1))
        later = self.watch(rate, end + 3600, 5, first_block=121)           # starts again after the pause
        self.assertIsNone(rate.seconds_per_block(later))

    def test_a_new_chain_starts_again(self):
        rate = reader.BlockRate()
        end = self.watch(rate, 1000, 20)
        rate.add(end + 1, 3)
        self.assertIsNone(rate.seconds_per_block(end + 1))

    def test_only_the_last_minutes_count(self):
        rate = reader.BlockRate()
        end = self.watch(rate, 1000, 20, seconds_per_block=30.0)
        end = self.watch(rate, end + 5, 200, seconds_per_block=5.0, first_block=121)
        self.assertEqual(rate.seconds_per_block(end), 5.0)

    def test_in_the_state(self):
        kupo, tip, clock = FakeKupo(), FakeTip(), FakeClock()
        rd = reader.Reader(kupo, tip, gateways=GATEWAYS, clock=clock, log=lambda m: None)
        rd.poll_tip()
        self.assertIsNone(rd.state()["seconds_per_block"])
        for _ in range(20):
            clock.t += 4
            tip.advance(1)
            rd.poll_tip()
        self.assertEqual(rd.state()["seconds_per_block"], 4.0)


class ServerTest(unittest.TestCase):
    def test_http_endpoints(self):
        kupo, tip, clock = FakeKupo(), FakeTip(), FakeClock()
        kupo.add(4990, "t1", make_obj())
        rd = reader.Reader(kupo, tip, gateways=GATEWAYS, clock=clock, log=lambda m: None)
        rd.poll_tip()
        rd.poll_once()
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(rd, server.os.path.join(server.HERE, "page.html")))
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        base = "http://127.0.0.1:%d" % httpd.server_address[1]
        try:
            with urllib.request.urlopen(base + "/api/state", timeout=5) as r:
                state = json.loads(r.read().decode())
            self.assertEqual(state["counts"]["batches"], 1)
            self.assertEqual(state["tip"]["block"], 1000)
            with urllib.request.urlopen(base + "/health", timeout=5) as r:
                self.assertTrue(json.loads(r.read().decode())["ok"])
            with urllib.request.urlopen(base + "/", timeout=5) as r:
                page = r.read().decode()
                self.assertIn("text/html", r.headers["Content-Type"])
            self.assertIn("/api/state", page)
            self.assertNotIn("http://", page.replace("http://127", "").replace("http://www.w3.org", ""))   # nothing external
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(base + "/nothing", timeout=5)
            cm.exception.close()
        finally:
            httpd.shutdown()
            httpd.server_close()


class RegistryTest(unittest.TestCase):
    DATUM = ("9f581c94a660c19b61152497a956bf6a695d39563707e3539b1200c6424d51581cdd98d1c77bbf358f10f651365cef1622ff3cebbe77459e3dc04b1678ff")
    A1 = "addr_test1vz22vcxpnds32fyh49tt76nft5u4vdc8udfekysqcepy65gq952qx"      # key hash 94a660...

    def test_parse_and_address(self):
        self.assertEqual(reader.parse_key_list(self.DATUM)[0], "94a660c19b61152497a956bf6a695d39563707e3539b1200c6424d51")
        self.assertEqual(len(reader.parse_key_list(self.DATUM)), 2)
        self.assertEqual(reader.parse_key_list("80"), [])
        self.assertEqual(reader.address_key_hash(self.A1), "94a660c19b61152497a956bf6a695d39563707e3539b1200c6424d51")
        self.assertIsNone(reader.address_key_hash("nonsense"))
        with self.assertRaises(ValueError):
            reader.parse_key_list("a0")

    def test_registry_poll(self):
        class FakeKupo:
            def __init__(self): self.fail = False
            def _get(self, path, **params):
                if self.fail: raise OSError("down")
                if path.startswith("/matches/"):
                    return [{"value": {"coins": 1, "assets": {"pol.tok": 1}}, "datum_hash": "h1"},
                            {"value": {"coins": 5, "assets": {}}}], {}
                return {"datum": RegistryTest.DATUM}, {}
        k = FakeKupo()
        reg = reader.Registry(k)
        reg.ident = ("addr_x", "pol.tok")
        self.assertIsNone(reg.approved(self.A1))                      # not read yet
        self.assertTrue(reg.poll())
        self.assertEqual(reg.info()["size"], 2)
        self.assertTrue(reg.approved(self.A1))
        self.assertFalse(reg.approved("addr_test1vzkxdsa2u076g966au58wd4u7upxvfg7um4cuj6quxhtecqr8hx9k"))
        k.fail = True
        self.assertFalse(reg.poll())
        self.assertEqual(reg.info()["size"], 2)                       # the old list stays
        self.assertIn("down", reg.info()["error"])


# ---------------------------------------------------------------- sites: names, status, only-listed, history

SITE_VIN = {"address": ADDR_A, "name": "Vineyard", "region": "Mendrisio", "sector": "Agriculture"}
SITE_SOL = {"address": ADDR_B, "name": "Solar plant", "region": "Lugano", "sector": "Energy"}
SITES = {"AGR-MEN-01": SITE_VIN, "ENE-LUG-01": SITE_SOL}
NOW = 1760000130.0                      # server time in the tests below: 30 s into a minute
FIRST = 1760000100 - 30 * 60            # start of the oldest minute of the history at NOW


class FakeRegistry:
    """The part of reader.Registry that the Reader uses: approved(address) and info()."""

    def __init__(self, approved_addresses):
        self.listed = set(approved_addresses)

    def approved(self, address):
        return address in self.listed

    def info(self):
        return {"known": True, "size": len(self.listed), "error": None, "age": 0.0}


def vineyard_obj(no=1, t0=1760000100, rows=None):
    """A batch of the vineyard: sensor VIN_001 (soil moisture, code 3, scale 10)."""
    return make_obj("AGR-MEN-01", no, t0, [["VIN_001", 3, 10, rows or [[0, 345, no]]]])


def solar_obj(no=1, t0=1760000100, rows=None, other_rows=None):
    """A batch of the solar plant: SOL_001 and SOL_002 (power, code 5, scale 10; 1000 = 100.0 kW)."""
    groups = [["SOL_001", 5, 10, rows or [[0, 1000, no]]]]
    if other_rows is not None:
        groups.append(["SOL_002", 5, 10, other_rows])
    return make_obj("ENE-LUG-01", no, t0, groups)


class SiteFileTest(unittest.TestCase):
    def read(self, text):
        """load_gateways on a file with this text (None = no file)."""
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "gateways.json")
            if text is not None:
                with open(path, "w") as f:
                    f.write(text)
            return reader.load_gateways(path)

    def test_old_format(self):
        got = self.read(json.dumps(GATEWAYS))
        self.assertEqual(got["GW01"], {"address": ADDR_A, "name": None, "region": None, "sector": None})
        self.assertEqual(sorted(got), ["GW01", "GW02"])

    def test_site_format(self):
        got = self.read(json.dumps(SITES))
        self.assertEqual(list(got), ["AGR-MEN-01", "ENE-LUG-01"])           # file order
        self.assertEqual(got["AGR-MEN-01"], SITE_VIN)

    def test_missing_texts_become_none_and_bad_entries_are_left_out(self):
        got = self.read(json.dumps({"A": {"address": ADDR_A, "name": "Only a name"}, "B": {"name": "no address"},
                                    "C": 5, "D": {"address": ADDR_B, "sector": 7}}))
        self.assertEqual(got["A"], {"address": ADDR_A, "name": "Only a name", "region": None, "sector": None})
        self.assertEqual(got["D"]["sector"], None)
        self.assertEqual(sorted(got), ["A", "D"])

    def test_missing_or_broken_file_gives_nothing(self):
        self.assertEqual(self.read(None), {})
        self.assertEqual(self.read("{not json"), {})
        self.assertEqual(self.read("[1, 2]"), {})

    def test_reader_takes_both_formats(self):
        for gateways, site in ((GATEWAYS, None), (SITES, "Vineyard")):
            rd = reader.Reader(FakeKupo(), FakeTip(), gateways=gateways, clock=FakeClock(NOW), log=lambda m: None)
            row = rd.state()["gateways"][0]
            self.assertEqual((row["address"], row["site"]), (ADDR_A, site))


class SiteStateTest(unittest.TestCase):
    def setUp(self):
        self.kupo, self.tip, self.clock = FakeKupo(), FakeTip(), FakeClock(NOW)
        self.rd = self.make()

    def make(self, **kw):
        args = dict(gateways=SITES, final_depth=60, window=300, silent_after=90, clock=self.clock,
                    log=lambda m: None)
        args.update(kw)
        return reader.Reader(self.kupo, self.tip, **args)

    def poll(self, rd=None):
        rd = rd or self.rd
        self.assertTrue(rd.poll_tip())
        self.assertTrue(rd.poll_once())
        return rd.state()

    @staticmethod
    def row(state, gw_id):
        return [g for g in state["gateways"] if g["name"] == gw_id][0]

    # ---------------------------------------------------------- the new fields of a gateway row

    def test_site_fields_and_sensor_counts(self):
        self.kupo.add(4990, "t1", vineyard_obj())
        self.kupo.add(4991, "t2", solar_obj(other_rows=[[0, 1010, 1]]), owner=ADDR_B)
        state = self.poll()
        vin, sol = self.row(state, "AGR-MEN-01"), self.row(state, "ENE-LUG-01")
        self.assertEqual((vin["site"], vin["region"], vin["sector"]), ("Vineyard", "Mendrisio", "Agriculture"))
        self.assertEqual((sol["site"], sol["region"], sol["sector"]), ("Solar plant", "Lugano", "Energy"))
        self.assertEqual((vin["sensors"], vin["sensors_live"]), (1, 1))
        self.assertEqual((sol["sensors"], sol["sensors_live"]), (2, 2))
        self.assertEqual((vin["status"], vin["issues"]), ("active", []))
        self.assertEqual((sol["status"], sol["issues"]), ("active", []))
        self.assertEqual(vin["name"], "AGR-MEN-01")                  # "name" stays the id

    def test_old_format_rows_have_no_site_fields(self):
        rd = self.make(gateways=GATEWAYS)
        self.kupo.add(4990, "t1", make_obj())
        row = self.poll(rd)["gateways"][0]
        self.assertEqual((row["name"], row["site"], row["region"], row["sector"]), ("GW01", None, None, None))
        self.assertEqual((row["sensors"], row["status"]), (1, "active"))

    def test_existing_fields_are_still_there(self):
        self.kupo.add(4990, "t1", vineyard_obj())
        state = self.poll()
        for key in ("server_time", "started", "tip", "tip_error", "kupo", "final_depth", "silent_after", "limits",
                    "counts", "registry", "gateways", "batches", "sensors", "only_listed", "history"):
            self.assertIn(key, state)
        for key in ("name", "address", "batches", "readings", "last_batch_age", "last_slot", "receipts", "approved",
                    "site", "region", "sector", "sensors", "sensors_live", "status", "issues"):
            self.assertIn(key, state["gateways"][0])
        self.assertEqual(state["limits"]["frequency"], [49.8, 50.2])
        self.assertEqual(state["sensors"][0]["unit"], "%")

    # ---------------------------------------------------------- status and issues

    def test_waiting_until_the_first_batch(self):
        state = self.poll()
        for gw_id in SITES:
            row = self.row(state, gw_id)
            self.assertEqual((row["status"], row["issues"], row["sensors"], row["sensors_live"]),
                             ("waiting", [], 0, 0))

    def test_not_approved_is_an_issue_even_before_the_first_batch(self):
        rd = self.make(registry=FakeRegistry([ADDR_A]))
        self.kupo.add(4990, "t1", vineyard_obj())
        state = self.poll(rd)
        self.assertEqual(self.row(state, "AGR-MEN-01")["status"], "active")
        sol = self.row(state, "ENE-LUG-01")
        self.assertEqual((sol["status"], sol["issues"]), ("issue", ["not on the approved list"]))
        self.kupo.add(4995, "t2", solar_obj(), owner=ADDR_B)
        sol = self.row(self.poll(rd), "ENE-LUG-01")
        self.assertEqual((sol["status"], sol["issues"]), ("issue", ["not on the approved list"]))

    def test_unknown_approval_is_no_issue(self):
        self.kupo.add(4990, "t1", vineyard_obj())
        row = self.row(self.poll(), "AGR-MEN-01")
        self.assertIsNone(row["approved"])                          # no registry configured
        self.assertEqual(row["status"], "active")

    def test_silent_sensor(self):
        self.kupo.add(4990, "t1", solar_obj(1, other_rows=[[0, 1010, 1]]), owner=ADDR_B)
        self.poll()
        self.clock.t += 95
        # the next batch has no reading of SOL_002
        self.kupo.add(4995, "t2", solar_obj(2, t0=1760000195, rows=[[0, 1005, 2]]), owner=ADDR_B)
        sol = self.row(self.poll(), "ENE-LUG-01")
        self.assertEqual((sol["sensors"], sol["sensors_live"]), (2, 1))
        self.assertEqual((sol["status"], sol["issues"]), ("issue", ["SOL_002 (power) sends no data for 95 s"]))

    def test_silence_on_purpose_is_no_issue(self):
        """expected_silent (a button of the page): no "no data" issues; every other problem stays."""
        rd = self.make(registry=FakeRegistry([ADDR_A]))
        self.kupo.add(4990, "t1", vineyard_obj())
        self.kupo.add(4991, "t2", solar_obj(other_rows=[[0, 2600, 1]]), owner=ADDR_B)
        self.poll(rd)
        self.clock.t += 200                                        # silent, and no new batch for too long
        state = rd.state(expected_silent={"AGR-MEN-01", "ENE-LUG-01"})
        vin, sol = self.row(state, "AGR-MEN-01"), self.row(state, "ENE-LUG-01")
        self.assertEqual((vin["status"], vin["issues"], vin["sensors_live"]), ("active", [], 0))
        self.assertEqual(sol["issues"], ["not on the approved list", "SOL_002 (power) out of range: 260.0 kW"])
        self.assertTrue(self.row(rd.state(), "AGR-MEN-01")["issues"])          # without it they are listed

    def test_sequence_numbers_of_a_site(self):
        self.kupo.add(4990, "t1", vineyard_obj(rows=[[0, 345, 7], [1, 346, 8]]))
        self.kupo.add(4991, "t2", vineyard_obj(2, rows=[[2, 345, 10]]))
        self.kupo.add(4992, "t3", solar_obj(), owner=ADDR_B)
        self.poll()
        self.assertEqual(self.rd.sequence_numbers("AGR-MEN-01"), {"VIN_001": {7, 8, 10}})
        self.assertEqual(self.rd.sequence_numbers("nobody"), {})
        self.kupo.remove("t2")                                     # rolled back: its number is not on the chain
        self.kupo.checkpoint = 5001
        self.poll()
        self.assertEqual(self.rd.sequence_numbers("AGR-MEN-01"), {"VIN_001": {7, 8}})

    def test_out_of_range_latest_value(self):
        self.kupo.add(4990, "t1", solar_obj(1, other_rows=[[0, 2600, 1]]), owner=ADDR_B)
        sol = self.row(self.poll(), "ENE-LUG-01")
        self.assertEqual((sol["status"], sol["issues"]), ("issue", ["SOL_002 (power) out of range: 260.0 kW"]))
        self.assertEqual(sol["sensors_live"], 2)                   # out of range is not silent

    def test_back_in_range_clears_the_issue(self):
        self.kupo.add(4990, "t1", solar_obj(1, other_rows=[[0, 2600, 1]]), owner=ADDR_B)
        self.poll()
        self.kupo.add(4995, "t2", solar_obj(2, other_rows=[[0, 1010, 2]]), owner=ADDR_B)
        self.assertEqual(self.row(self.poll(), "ENE-LUG-01")["status"], "active")

    def test_no_new_batch_for_twice_silent_after(self):
        self.kupo.add(4990, "t1", vineyard_obj())
        self.poll()
        self.clock.t += 2 * 90                                     # exactly 2 x silent_after: not yet
        row = self.row(self.poll(), "AGR-MEN-01")
        self.assertFalse([i for i in row["issues"] if i.startswith("no new batch")])
        self.clock.t += 5
        row = self.row(self.poll(), "AGR-MEN-01")
        self.assertEqual(row["issues"][0], "no new batch for 185 s")      # the sensor is silent too, listed after it
        self.assertEqual(row["status"], "issue")

    def test_issues_come_in_a_fixed_order(self):
        rd = self.make(registry=FakeRegistry([]))
        self.kupo.add(4990, "t1", solar_obj(1, other_rows=[[0, 2600, 1]]), owner=ADDR_B)
        self.poll(rd)
        self.clock.t += 200
        issues = self.row(self.poll(rd), "ENE-LUG-01")["issues"]
        self.assertEqual(issues, ["not on the approved list", "no new batch for 200 s",
                                  "SOL_001 (power) sends no data for 200 s", "SOL_002 (power) sends no data for 200 s",
                                  "SOL_002 (power) out of range: 260.0 kW"])

    # ---------------------------------------------------------- only listed

    def add_stranger(self, t0=1760000100):
        """A batch from a wallet that is not in the gateway file, with its own sensor (two readings)."""
        self.kupo.add(4992, "tx", make_obj("ROGUE", 1, t0, [["ZZZ_001", 5, 10, [[0, 999, 1], [5, 998, 2]]]]),
                      owner=ADDR_X)

    def test_default_shows_everything(self):
        self.kupo.add(4990, "t1", vineyard_obj())
        self.add_stranger()
        state = self.poll()
        self.assertFalse(state["only_listed"])
        self.assertEqual(state["counts"]["batches"], 2)
        self.assertEqual(state["counts"]["readings"], 3)
        self.assertEqual(sorted(s["sensor"] for s in state["sensors"]), ["VIN_001", "ZZZ_001"])
        self.assertEqual([g["name"] for g in state["gateways"]], ["AGR-MEN-01", "ENE-LUG-01", None])
        self.assertEqual(state["gateways"][2]["sensors"], 1)
        self.assertEqual(state["gateways"][2]["site"], None)

    def test_only_listed_hides_everything_of_a_stranger(self):
        rd = self.make(only_listed=True)
        self.kupo.add(4990, "t1", vineyard_obj())
        self.add_stranger()
        state = self.poll(rd)
        self.assertTrue(state["only_listed"])
        self.assertEqual((state["counts"]["batches"], state["counts"]["readings"], state["counts"]["sensors"]),
                         (1, 1, 1))
        self.assertEqual([b["txid"] for b in state["batches"]], ["t1"])
        self.assertEqual([s["sensor"] for s in state["sensors"]], ["VIN_001"])
        self.assertEqual([g["name"] for g in state["gateways"]], ["AGR-MEN-01", "ENE-LUG-01"])

    def test_only_listed_history_ignores_strangers(self):
        t0 = FIRST + 100
        self.kupo.add(4990, "t1", vineyard_obj(t0=t0))
        self.add_stranger(t0)
        rows = self.poll(self.make(only_listed=True))["history"]["rows"]
        self.assertEqual(sum(r["readings"] for r in rows), 1)
        self.assertNotIn("Other", rows[0]["by_sector"])
        rows = self.poll(self.make())["history"]["rows"]                 # without the option the stranger counts
        self.assertEqual(sum(r["readings"] for r in rows), 3)
        self.assertEqual(sum(r["by_sector"]["Other"] for r in rows), 2)

    def test_only_listed_with_an_empty_list_shows_nothing(self):
        rd = self.make(gateways={}, only_listed=True)
        self.kupo.add(4990, "t1", vineyard_obj())
        state = self.poll(rd)
        self.assertEqual((state["counts"]["batches"], state["gateways"], state["sensors"], state["batches"]),
                         (0, [], [], []))

    # ---------------------------------------------------------- history

    def test_history_shape_and_empty_minutes(self):
        hist = self.poll()["history"]
        self.assertEqual(hist["minutes"], 30)
        self.assertEqual(len(hist["rows"]), 30)
        self.assertEqual([r["t"] for r in hist["rows"]], [FIRST + 60 * i for i in range(30)])
        for r in hist["rows"]:
            self.assertEqual((r["readings"], r["by_sector"]), (0, {"Agriculture": 0, "Energy": 0}))

    def test_history_counts_by_the_timestamp_of_the_reading_and_splits_by_sector(self):
        t0 = FIRST - 1
        agri = [[FIRST + 5 - t0, 340, 1], [FIRST + 50 - t0, 341, 2], [FIRST + 5 * 60 + 10 - t0, 342, 3],
                [FIRST + 29 * 60 + 59 - t0, 343, 4],
                [FIRST - 1 - t0, 344, 5],                       # one second before the history: not counted
                [FIRST + 30 * 60 - t0, 345, 6]]                 # the current, not yet whole, minute: not counted
        self.kupo.add(4990, "t1", vineyard_obj(t0=t0, rows=agri))
        self.kupo.add(4991, "t2", solar_obj(t0=FIRST + 300, rows=[[0, 1000, 1], [30, 1001, 2]], other_rows=[[59, 1, 1]]),
                      owner=ADDR_B)
        rows = self.poll()["history"]["rows"]
        self.assertEqual(rows[0], {"t": FIRST, "readings": 2, "by_sector": {"Agriculture": 2, "Energy": 0}})
        self.assertEqual(rows[5], {"t": FIRST + 300, "readings": 4, "by_sector": {"Agriculture": 1, "Energy": 3}})
        self.assertEqual(rows[29], {"t": FIRST + 29 * 60, "readings": 1, "by_sector": {"Agriculture": 1, "Energy": 0}})
        self.assertEqual(sum(r["readings"] for r in rows), 7)
        self.assertEqual([r["readings"] for i, r in enumerate(rows) if i not in (0, 5, 29)], [0] * 27)

    def test_history_moves_with_the_clock(self):
        self.kupo.add(4990, "t1", vineyard_obj(t0=FIRST + 10))
        self.assertEqual(self.poll()["history"]["rows"][0]["readings"], 1)
        self.clock.t += 60
        rows = self.rd.state()["history"]["rows"]
        self.assertEqual((rows[0]["t"], rows[0]["readings"]), (FIRST + 60, 0))
        self.clock.t += 60
        self.assertEqual(sum(r["readings"] for r in self.rd.state()["history"]["rows"]), 0)    # fell out of the window

    def test_history_skips_rolled_back_batches(self):
        self.kupo.add(4990, "t1", vineyard_obj(t0=FIRST + 10))
        self.kupo.add(4991, "t2", vineyard_obj(2, t0=FIRST + 12))
        self.assertEqual(self.poll()["history"]["rows"][0]["readings"], 2)
        self.kupo.remove("t2")
        self.assertEqual(self.poll()["history"]["rows"][0]["readings"], 1)

    def test_history_is_the_same_after_a_restart(self):
        self.kupo.add(4990, "t1", vineyard_obj(t0=FIRST + 10))
        self.kupo.add(4991, "t2", solar_obj(t0=FIRST + 700), owner=ADDR_B)
        first = self.poll()["history"]
        self.clock.t += 20                  # a new server starts a bit later (same minute); the readings keep their times
        self.assertEqual(self.poll(self.make())["history"], first)

    def test_history_without_sectors_uses_other(self):
        rd = self.make(gateways=GATEWAYS)
        self.kupo.add(4990, "t1", make_obj(t0=FIRST + 10))
        rows = self.poll(rd)["history"]["rows"]
        self.assertEqual(rows[0]["by_sector"], {"Other": 2})
        self.assertEqual(rows[1]["by_sector"], {"Other": 0})

    def test_history_sector_keys_are_the_same_in_every_row(self):
        self.kupo.add(4990, "t1", vineyard_obj(t0=FIRST + 10))
        self.add_stranger(FIRST + 20)
        rows = self.poll()["history"]["rows"]
        self.assertTrue(all(list(r["by_sector"]) == ["Agriculture", "Energy", "Other"] for r in rows))
        self.assertEqual(rows[0]["by_sector"], {"Agriculture": 1, "Energy": 0, "Other": 2})


# ---------------------------------------------------------------- the "overview" block

ADDR_C, ADDR_D = "addr_test1_gateway_c", "addr_test1_gateway_d"
FOUR_SITES = {                                  # the four sites of the presentation dashboard (file order)
    "AGR-MEN-01": {"address": ADDR_A, "name": "Vineyard", "region": "Mendrisio", "sector": "Agriculture"},
    "AGR-MAG-01": {"address": ADDR_B, "name": "Orchard", "region": "Magadino plain", "sector": "Agriculture"},
    "ENE-LUG-01": {"address": ADDR_C, "name": "Solar plant", "region": "Lugano", "sector": "Energy"},
    "ENE-BEL-01": {"address": ADDR_D, "name": "Substation", "region": "Bellinzona", "sector": "Energy"}}
VIN, ORC, LUG, BEL = "AGR-MEN-01", "AGR-MAG-01", "ENE-LUG-01", "ENE-BEL-01"


def srow(sensor_id, kind, gateway, latest, silent=False):
    """The parts of a sensor row of the state that the overview uses."""
    return {"sensor": sensor_id, "kind": kind, "gateway": gateway, "latest": latest, "silent": silent}


def overview_of(rows, sites=FOUR_SITES):
    return reader.build_overview(rows, reader.normalize_gateways(sites))


class OverviewAgricultureTest(unittest.TestCase):
    def test_site_values_are_averages_of_the_live_sensors(self):
        rows = [srow("VIN_001", "soil_moisture", VIN, 30.0), srow("VIN_004", "soil_moisture", VIN, 40.0),
                srow("VIN_009", "soil_moisture", VIN, 10.0, silent=True),      # silent: not in the average
                srow("VIN_002", "temperature", VIN, 21.3), srow("VIN_003", "humidity", VIN, 64.0),
                srow("ORC_001", "soil_moisture", ORC, 18.9), srow("ORC_002", "water_use", ORC, 41.0)]
        sites = overview_of(rows)["agriculture"]["sites"]
        self.assertEqual(sites, [
            {"gateway": VIN, "label": "Vineyard, Mendrisio", "sector": "Agriculture", "soil_moisture_pct": 35.0,
             "temperature_c": 21.3, "humidity_pct": 64.0, "water_use_lpm": None},
            {"gateway": ORC, "label": "Orchard, Magadino plain", "sector": "Agriculture", "soil_moisture_pct": 18.9,
             "temperature_c": None, "humidity_pct": None, "water_use_lpm": 41.0}])

    def test_soil_list_and_dry_rule(self):
        rows = [srow("VIN_001", "soil_moisture", VIN, 20.0), srow("ORC_003", "soil_moisture", ORC, 14.2),
                srow("ORC_001", "soil_moisture", ORC, 19.9), srow("ORC_002", "soil_moisture", ORC, 55.0)]
        ag = overview_of(rows)["agriculture"]
        self.assertEqual(ag["dry_below_pct"], 20.0)
        self.assertEqual([(s["sensor"], s["dry"]) for s in ag["soil"]],
                         [("VIN_001", False), ("ORC_001", True), ("ORC_002", False), ("ORC_003", True)])
        self.assertEqual(ag["soil"][0], {"sensor": "VIN_001", "gateway": VIN, "label": "Vineyard, Mendrisio",
                                         "value": 20.0, "dry": False, "silent": False})

    def test_advice_names_the_right_plants(self):
        sites = dict(FOUR_SITES, **{"AGR-NEW-01": {"address": "addr_x", "name": "Meadow", "region": "Faido",
                                                   "sector": "Agriculture"}})
        rows = [srow("VIN_001", "soil_moisture", VIN, 12.0), srow("ORC_003", "soil_moisture", ORC, 14.2),
                srow("MEA_001", "soil_moisture", "AGR-NEW-01", 8.5)]
        advice = overview_of(rows, sites)["agriculture"]["advice"]
        self.assertEqual([a["text"] for a in advice], [
            "Vineyard, Mendrisio: the soil at VIN_001 is dry (12.0 %), the vines need water",
            "Orchard, Magadino plain: the soil at ORC_003 is dry (14.2 %), the trees need water",
            "Meadow, Faido: the soil at MEA_001 is dry (8.5 %), the plants need water"])
        self.assertEqual((advice[1]["gateway"], advice[1]["sensor"]), (ORC, "ORC_003"))

    def test_no_dry_soil_no_advice(self):
        ag = overview_of([srow("VIN_001", "soil_moisture", VIN, 34.2)])["agriculture"]
        self.assertEqual(ag["advice"], [])

    def test_a_silent_soil_sensor_keeps_its_value_but_gives_no_advice(self):
        ag = overview_of([srow("ORC_003", "soil_moisture", ORC, 14.2, silent=True)])["agriculture"]
        self.assertEqual((ag["soil"][0]["value"], ag["soil"][0]["silent"], ag["soil"][0]["dry"]), (14.2, True, False))
        self.assertEqual(ag["advice"], [])
        self.assertIsNone(ag["sites"][0]["soil_moisture_pct"])          # no live sensor: no average
        self.assertEqual(ag["sites"][0]["gateway"], ORC)                # the site is still listed

    def test_label_is_the_gateway_id_without_a_site_name(self):
        ag = overview_of([srow("AGRI_003", "soil_moisture", "GW01", 12.0)], {"GW01": ADDR_A})["agriculture"]
        self.assertEqual(ag["sites"][0]["label"], "GW01")
        self.assertIsNone(ag["sites"][0]["sector"])
        self.assertEqual(ag["advice"][0]["text"], "GW01: the soil at AGRI_003 is dry (12.0 %), the plants need water")

    def test_a_site_without_a_region_is_labelled_with_its_name(self):
        sites = {"X-01": {"address": ADDR_A, "name": "Greenhouse", "region": None, "sector": "Agriculture"}}
        got = overview_of([srow("G_001", "humidity", "X-01", 50.0)], sites)["agriculture"]["sites"][0]
        self.assertEqual(got["label"], "Greenhouse")

    def test_sites_follow_the_file_order_then_the_unknown_gateways(self):
        rows = [srow("ZZZ_001", "humidity", "ROGUE", 50.0), srow("ORC_001", "humidity", ORC, 50.0),
                srow("VIN_001", "humidity", VIN, 50.0)]
        self.assertEqual([s["gateway"] for s in overview_of(rows)["agriculture"]["sites"]], [VIN, ORC, "ROGUE"])


class OverviewEnergyTest(unittest.TestCase):
    @staticmethod
    def solar_rows():
        """The solar plant as the dashboard runs it: 3 power, 1 voltage, 2 batteries."""
        return [srow("SOL_001", "power", LUG, 100.0), srow("SOL_002", "power", LUG, 110.5),
                srow("SOL_003", "power", LUG, 101.9), srow("SOL_004", "voltage", LUG, 230.1),
                srow("SOL_005", "battery_charge", LUG, 76.3), srow("SOL_006", "battery_temp", LUG, 24.1),
                srow("SOL_007", "battery_charge", LUG, 58.0), srow("SOL_008", "battery_temp", LUG, 26.7)]

    @staticmethod
    def substation_rows():
        return [srow("SUB_001", "consumption", BEL, 1000.0), srow("SUB_002", "frequency", BEL, 50.01),
                srow("SUB_003", "consumption", BEL, 900.5), srow("SUB_004", "frequency", BEL, 49.99),
                srow("SUB_005", "consumption", BEL, 1049.6), srow("SUB_006", "frequency", BEL, 50.02)]

    def test_totals_and_capacity(self):
        en = overview_of(self.solar_rows() + self.substation_rows())["energy"]
        self.assertEqual((en["generation_kw"], en["capacity_kw"]), (312.4, 450.0))
        self.assertEqual((en["load_kw"], en["load_scale_kw"]), (2950.1, 4500.0))
        self.assertEqual(en["voltage_v"], 230.1)
        self.assertEqual(en["frequency_hz"], 50.01)
        self.assertEqual([(s["gateway"], s["label"], s["sector"]) for s in en["sites"]],
                         [(LUG, "Solar plant, Lugano", "Energy"), (BEL, "Substation, Bellinzona", "Energy")])

    def test_normal_ranges_are_the_simulator_ranges(self):
        en = overview_of(self.solar_rows())["energy"]
        self.assertEqual(en["voltage_normal"], list(sensor.RANGES["voltage"][:2]))
        self.assertEqual(en["frequency_normal"], list(sensor.RANGES["frequency"][:2]))
        self.assertEqual((reader.DRY_SOIL_PCT, reader.POWER_CAPACITY_KW, reader.LOAD_SCALE_KW), (20.0, 150.0, 1500.0))

    def test_a_silent_power_sensor_leaves_the_sum_but_not_the_capacity(self):
        rows = self.solar_rows()
        rows[0] = srow("SOL_001", "power", LUG, 100.0, silent=True)
        en = overview_of(rows)["energy"]
        self.assertEqual((en["generation_kw"], en["capacity_kw"]), (212.4, 450.0))

    def test_all_power_sensors_silent_gives_no_generation_value(self):
        en = overview_of([srow("SOL_001", "power", LUG, 100.0, silent=True)])["energy"]
        self.assertEqual((en["generation_kw"], en["capacity_kw"]), (None, 150.0))

    def test_the_solar_plant_alone_has_no_load(self):
        en = overview_of(self.solar_rows())["energy"]
        self.assertEqual((en["load_kw"], en["load_scale_kw"], en["frequency_hz"]), (None, None, None))
        self.assertEqual([s["gateway"] for s in en["sites"]], [LUG])

    def test_batteries_are_paired_in_id_order(self):
        rows = list(reversed(self.solar_rows()))                # the order of the rows must not matter
        bats = overview_of(rows)["energy"]["batteries"]
        self.assertEqual(bats, [
            {"name": "Battery 1", "gateway": LUG, "label": "Solar plant, Lugano", "charge_pct": 76.3,
             "temperature_c": 24.1, "charge_sensor": "SOL_005", "temp_sensor": "SOL_006", "silent": False},
            {"name": "Battery 2", "gateway": LUG, "label": "Solar plant, Lugano", "charge_pct": 58.0,
             "temperature_c": 26.7, "charge_sensor": "SOL_007", "temp_sensor": "SOL_008", "silent": False}])

    def test_a_charge_sensor_without_a_temperature_partner(self):
        rows = self.solar_rows()[:-1]                           # SOL_008 is missing
        bats = overview_of(rows)["energy"]["batteries"]
        self.assertEqual((bats[1]["charge_sensor"], bats[1]["charge_pct"]), ("SOL_007", 58.0))
        self.assertEqual((bats[1]["temp_sensor"], bats[1]["temperature_c"], bats[1]["silent"]), (None, None, False))

    def test_a_temperature_sensor_without_a_charge_partner(self):
        bat = overview_of([srow("SOL_006", "battery_temp", LUG, 24.1)])["energy"]["batteries"][0]
        self.assertEqual((bat["name"], bat["charge_sensor"], bat["charge_pct"]), ("Battery 1", None, None))
        self.assertEqual((bat["temp_sensor"], bat["temperature_c"]), ("SOL_006", 24.1))

    def test_a_silent_battery_keeps_its_last_values(self):
        rows = self.solar_rows()
        rows[5] = srow("SOL_006", "battery_temp", LUG, 24.1, silent=True)
        bats = overview_of(rows)["energy"]["batteries"]
        self.assertEqual((bats[0]["silent"], bats[0]["charge_pct"], bats[0]["temperature_c"]), (True, 76.3, 24.1))
        self.assertFalse(bats[1]["silent"])

    def test_batteries_are_numbered_across_gateways_in_file_order(self):
        rows = [srow("BAT_001", "battery_charge", BEL, 50.0), srow("BAT_002", "battery_temp", BEL, 20.0)]
        bats = overview_of(rows + self.solar_rows())["energy"]["batteries"]      # the substation comes first in the rows
        self.assertEqual([(b["name"], b["gateway"]) for b in bats],
                         [("Battery 1", LUG), ("Battery 2", LUG), ("Battery 3", BEL)])

    def test_no_energy_sensors(self):
        en = overview_of([srow("VIN_001", "soil_moisture", VIN, 30.0)])["energy"]
        self.assertEqual(en["sites"], [])
        self.assertEqual(en["batteries"], [])
        for key in ("generation_kw", "capacity_kw", "load_kw", "load_scale_kw", "voltage_v", "frequency_hz"):
            self.assertIsNone(en[key], key)


class OverviewStateTest(unittest.TestCase):
    """The block inside the state of a Reader (real batches, simulated Kupo and tip)."""

    def setUp(self):
        self.kupo, self.tip, self.clock = FakeKupo(), FakeTip(), FakeClock(NOW)

    def make(self, gateways, **kw):
        args = dict(gateways=gateways, silent_after=90, clock=self.clock, log=lambda m: None)
        args.update(kw)
        rd = reader.Reader(self.kupo, self.tip, **args)
        self.assertTrue(rd.poll_tip())
        self.assertTrue(rd.poll_once())
        return rd

    @staticmethod
    def batch(gw, t0, readings, no=1):
        """readings: (sensor, kind, raw value); the scale of the kind is taken from sensor.RANGES."""
        groups = [[sid, layout.KINDS[kind], sensor.RANGES[kind][2], [[0, value, no]]] for sid, kind, value in readings]
        return make_obj(gw, no, t0, groups)

    def test_the_dashboard_sites_end_to_end(self):
        self.kupo.add(4990, "t1", self.batch(VIN, 1760000100, [("VIN_001", "soil_moisture", 342),
                                                               ("VIN_002", "temperature", 2130)]))
        self.kupo.add(4991, "t2", self.batch(ORC, 1760000100, [("ORC_003", "soil_moisture", 142)]), owner=ADDR_B)
        self.kupo.add(4992, "t3", self.batch(LUG, 1760000100, [
            ("SOL_001", "power", 1000), ("SOL_004", "voltage", 2301), ("SOL_005", "battery_charge", 763),
            ("SOL_006", "battery_temp", 2410)]), owner=ADDR_C)
        state = self.make(FOUR_SITES).state()
        json.dumps(state)                                           # plain data
        ov = state["overview"]
        self.assertEqual([s["gateway"] for s in ov["agriculture"]["sites"]], [VIN, ORC])
        self.assertEqual(ov["agriculture"]["sites"][0]["temperature_c"], 21.3)
        self.assertEqual(ov["agriculture"]["advice"][0]["sensor"], "ORC_003")
        self.assertEqual(ov["energy"]["generation_kw"], 100.0)
        self.assertEqual(ov["energy"]["batteries"][0]["charge_pct"], 76.3)
        self.assertEqual(ov["energy"]["batteries"][0]["temperature_c"], 24.1)
        self.assertEqual([s["gateway"] for s in ov["energy"]["sites"]], [LUG])

    def test_silent_sensor_after_a_gap(self):
        self.kupo.add(4990, "t1", self.batch(ORC, 1760000100, [("ORC_003", "soil_moisture", 142)]), owner=ADDR_B)
        rd = self.make(FOUR_SITES)
        self.clock.t += 95
        soil = rd.state()["overview"]["agriculture"]["soil"][0]
        self.assertEqual((soil["silent"], soil["dry"], soil["value"]), (True, False, 14.2))

    def test_the_leader_demo_has_a_sensible_block(self):
        """Old gateway file (GW01, GW02, no site names), AGRI_* sensors: agriculture by gateway id, energy empty."""
        self.kupo.add(4990, "t1", self.batch("GW01", 1760000100, [
            ("AGRI_001", "temperature", 2450), ("AGRI_002", "humidity", 625), ("AGRI_003", "soil_moisture", 301)]))
        self.kupo.add(4991, "t2", self.batch("GW02", 1760000100, [("AGRI_001", "soil_moisture", 150)]), owner=ADDR_B)
        ov = self.make(GATEWAYS).state()["overview"]
        ag = ov["agriculture"]
        self.assertEqual([(s["gateway"], s["label"], s["sector"]) for s in ag["sites"]],
                         [("GW01", "GW01", None), ("GW02", "GW02", None)])
        first = ag["sites"][0]
        self.assertEqual((first["temperature_c"], first["humidity_pct"], first["soil_moisture_pct"]),
                         (24.5, 62.5, 30.1))
        self.assertEqual([a["text"] for a in ag["advice"]],
                         ["GW02: the soil at AGRI_001 is dry (15.0 %), the plants need water"])
        en = ov["energy"]
        self.assertEqual((en["sites"], en["batteries"], en["generation_kw"]), ([], [], None))

    def test_only_listed_ignores_the_sensors_of_strangers(self):
        self.kupo.add(4990, "t1", self.batch(VIN, 1760000100, [("VIN_001", "soil_moisture", 342)]))
        self.kupo.add(4992, "tx", self.batch("ROGUE", 1760000100, [("ZZZ_001", "soil_moisture", 50),
                                                                   ("ZZZ_002", "power", 9999)]), owner=ADDR_X)
        everything = self.make(FOUR_SITES).state()["overview"]
        self.assertEqual([s["gateway"] for s in everything["agriculture"]["sites"]], [VIN, "ROGUE"])
        self.assertEqual(everything["energy"]["generation_kw"], 999.9)
        listed = self.make(FOUR_SITES, only_listed=True).state()["overview"]
        self.assertEqual([s["gateway"] for s in listed["agriculture"]["sites"]], [VIN])
        self.assertEqual([s["sensor"] for s in listed["agriculture"]["soil"]], ["VIN_001"])
        self.assertEqual(listed["agriculture"]["advice"], [])
        self.assertEqual((listed["energy"]["sites"], listed["energy"]["generation_kw"]), ([], None))

    def test_an_empty_chain_gives_an_empty_block(self):
        ag = self.make(FOUR_SITES).state()["overview"]["agriculture"]
        self.assertEqual((ag["sites"], ag["soil"], ag["advice"]), ([], [], []))
        self.assertEqual(self.make(FOUR_SITES).state()["overview"]["energy"]["sites"], [])



# ---------------------------------------------------------------- the wallets of the gateways

ADA = 1000000
CONTRACT_SCRIPTS = os.path.join(server.HERE, "..", "contract", "in-container")
TOPUP_SCRIPT = os.path.join(server.HERE, "..", "demo", "in-container", "p1-topup.sh")
OTHER_POLICY = "f" * 56


def coin(ada, receipts=0, foreign=0):
    """One coin of a wallet: (lovelace, assets as {(policy, asset name in hex): amount})."""
    assets = {}
    if receipts:
        assets[(POLICY, reader.RECEIPT_HEX)] = receipts
    if foreign:
        assets[(OTHER_POLICY, "aa")] = foreign
    return int(round(ada * ADA)), assets


def kupo_coins(coins):
    """The coins as Kupo lists them."""
    return [{"value": {"coins": lovelace, "assets": {"%s.%s" % key: n for key, n in assets.items()}}}
            for lovelace, assets in coins]


def cli_coins(coins):
    """The coins as "cardano-cli query utxo --output-json" lists them (ids t0#0, t1#0 ...)."""
    out = {}
    for i, (lovelace, assets) in enumerate(coins):
        value = {"lovelace": lovelace}
        for (policy, name), n in assets.items():
            value.setdefault(policy, {})[name] = n
        out["t%d#0" % i] = {"value": value}
    return out


# name -> (coins, state of the wallet, number of the coin that pays (None = nothing can be sent))
WALLETS = {
    "fresh": ([coin(5000), coin(5)], "ok", 0),
    "paying coin smaller than the collateral": ([coin(5), coin(3, receipts=900)], "low", 1),
    "several old coins with receipts": ([coin(4.9, receipts=1209), coin(5), coin(4.8, receipts=1),
                                         coin(5000), coin(900, receipts=7)], "ok", 3),
    "old coins only": ([coin(4.994621, receipts=1209), coin(5), coin(4.987583, receipts=1)], "low", 0),
    "the collateral coin was spent as payment": ([coin(4.994621, receipts=1209), coin(4.987583, receipts=1)],
                                                 "empty", None),
    "only the collateral": ([coin(5)], "empty", None),
    "two collateral coins": ([coin(5), coin(5)], "empty", None),
    "paying coin used up": ([coin(1.9, receipts=2000), coin(5)], "empty", None),
    "a coin with another token is not touched": ([coin(9000, foreign=1), coin(200, receipts=2), coin(5)], "ok", 1),
    "nothing": ([], "empty", None),
}


class WalletReportTest(unittest.TestCase):
    def test_states(self):
        for name, (coins, state, _) in WALLETS.items():
            with self.subTest(name):
                got = reader.wallet_report(kupo_coins(coins))
                self.assertEqual(got["state"], state)
                if state == "ok":
                    self.assertEqual((got["text"], got["command"]), (None, None))
                else:
                    self.assertTrue(got["text"].endswith("Run: " + reader.TOPUP_COMMAND), got["text"])
                    self.assertEqual(got["command"], reader.TOPUP_COMMAND)

    def test_low_means_less_than_about_a_day(self):
        day = reader.LOW_WALLET_SECONDS // reader.BATCH_SECONDS * reader.BATCH_FEE_LOVELACE
        enough = day + reader.MIN_PAY_LOVELACE
        self.assertEqual(reader.wallet_report(kupo_coins([coin(enough / ADA), coin(5)]))["state"], "ok")
        low = reader.wallet_report(kupo_coins([coin((enough - reader.BATCH_FEE_LOVELACE) / ADA), coin(5)]))
        self.assertEqual(low["state"], "low")
        self.assertIn("about 23 hours", low["text"])
        self.assertIn("less than 1 hour", reader.wallet_report(kupo_coins([coin(3), coin(5)]))["text"])

    def test_the_collateral_coin_is_not_counted_as_money(self):
        got = reader.wallet_report(kupo_coins([coin(5), coin(102, receipts=3)]))
        self.assertEqual(got["ada"], 100.0)

    def test_numbers_are_those_of_the_scripts(self):
        with open(os.path.join(CONTRACT_SCRIPTS, "p0-lib.sh"), encoding="utf-8") as f:
            lib = f.read()
        for name in ("COLL_LOVELACE", "MIN_PAY_LOVELACE"):
            self.assertEqual(int(re.search(r"^%s=(\d+)" % name, lib, re.M).group(1)), getattr(reader, name))
        self.assertIn('TOPUP_COMMAND="%s"' % reader.TOPUP_COMMAND, lib)


class WalletKupo:
    """Answers /matches/<address>?unspent from a dict address -> coins."""

    def __init__(self):
        self.coins, self.down, self.asked = {ADDR_A: [coin(5000), coin(5)], ADDR_B: []}, False, []

    def _get(self, path, **params):
        self.asked.append(path)
        if self.down:
            raise OSError("down")
        return kupo_coins(self.coins[path.split("/")[2].split("?")[0]]), {}


class WalletsPollTest(unittest.TestCase):
    def test_poll_keeps_the_last_report(self):
        kupo, logged = WalletKupo(), []
        wallets = reader.Wallets(kupo, [ADDR_A, ADDR_B], log=logged.append)
        self.assertIsNone(wallets.info(ADDR_A))                      # not read yet
        self.assertTrue(wallets.poll())
        self.assertEqual(kupo.asked[0], "/matches/%s?unspent" % ADDR_A)
        self.assertEqual((wallets.info(ADDR_A)["state"], wallets.info(ADDR_B)["state"]), ("ok", "empty"))
        self.assertIsNone(wallets.info(ADDR_X))
        kupo.down = True
        self.assertFalse(wallets.poll())
        self.assertFalse(wallets.poll())
        self.assertEqual(wallets.info(ADDR_A)["state"], "ok")
        self.assertEqual(len(logged), 1)                             # said once, not at every poll

    def test_state_of_the_page(self):
        kupo = WalletKupo()
        kupo.coins[ADDR_A] = [coin(50), coin(5)]                     # low: a warning, but the site is not a problem
        wallets = reader.Wallets(kupo, [ADDR_A, ADDR_B], log=lambda m: None)
        wallets.poll()
        chain, tip = FakeKupo(), FakeTip()
        chain.add(4990, "t1", vineyard_obj())
        chain.add(4991, "t2", solar_obj(), owner=ADDR_B)
        rd = reader.Reader(chain, tip, gateways=SITES, silent_after=90, clock=FakeClock(NOW), log=lambda m: None,
                           wallets=wallets)
        rd.poll_tip()
        rd.poll_once()
        low, empty = rd.state()["gateways"]
        self.assertEqual((low["wallet"]["state"], low["status"], low["issues"]), ("low", "active", []))
        self.assertEqual((empty["wallet"]["state"], empty["status"]), ("empty", "issue"))
        self.assertEqual(empty["issues"][0], empty["wallet"]["text"])

    def test_without_wallets(self):
        rd = reader.Reader(FakeKupo(), FakeTip(), gateways=SITES, log=lambda m: None)
        self.assertEqual([g["wallet"] for g in rd.state()["gateways"]], [None, None])


# A stand-in for cardano-cli: the wallets are the files <fake dir>/<address>.json; "build-raw" is only recorded.
FAKE_CLI = """#!%s
import json, os, sys
d, a = os.environ["FAKE_DIR"], sys.argv[1:]
def after(option):
    return a[a.index(option) + 1]
command = " ".join(a[1:3])
if command == "transaction policyid":
    print(os.environ["FAKE_POLICY"])
elif command == "query utxo":
    if "--tx-in" in a:
        print('{"lovelace": 1}')
    else:
        name = os.path.join(d, after("--address") + ".json")
        print(open(name).read() if os.path.exists(name) else "{}")
elif command == "address build":
    print("addr_genesis")
elif command == "transaction build-raw":
    open(after("--out-file"), "w").write("raw")
    open(os.path.join(d, "built.json"), "w").write(json.dumps(a))
elif command == "transaction calculate-min-fee":
    print("1000 Lovelace")
elif command == "transaction sign":
    open(after("--out-file"), "w").write("signed")
elif command == "transaction txid":
    print("c" * 64)
elif command == "transaction submit":
    open(os.path.join(d, "submitted"), "a").write("x")
elif command == "query tx-mempool":
    print("false")
elif command == "query tip":
    n = os.path.join(d, "tip")
    block = int(open(n).read()) + 1 if os.path.exists(n) else 1
    open(n, "w").write(str(block))
    print(json.dumps({"block": block}))
else:
    sys.exit("fake cardano-cli: unknown " + command)
""" % sys.executable


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "jq or bash is not installed")
class WalletScriptsTest(unittest.TestCase):
    """gw_utxos / wallet_money (p0-lib.sh) and p1-topup.sh, run with a stand-in for cardano-cli."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.write("cardano-cli", FAKE_CLI)
        self.write("flock", "#!/bin/sh\nexit 0\n")
        for name in ("cardano-cli", "flock"):
            os.chmod(os.path.join(self.dir, name), 0o755)
        for name in ("pp.json", "gateway_write.plutus"):
            self.write(name, "{}")
        for wallet in "CD":
            self.write("gw%s.addr" % wallet, "addr_%s" % wallet)
        self.env = dict(os.environ, PATH=self.dir + os.pathsep + os.environ["PATH"], FAKE_DIR=self.dir,
                        FAKE_POLICY=POLICY, P0_DIR=self.dir, P0_SCRIPTS=CONTRACT_SCRIPTS)

    def write(self, name, text):
        with open(os.path.join(self.dir, name), "w") as f:
            f.write(text)

    def wallet(self, address, coins):
        self.write(address + ".json", json.dumps(cli_coins(coins)))

    def bash(self, *args):
        return subprocess.run(["bash"] + list(args), env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, timeout=60)

    def test_coin_choice_and_messages(self):
        script = ('MAGIC=42; . "$P0_SCRIPTS/p0-lib.sh"; '
                  'if gw_utxos C; then echo "PICK $PAY $PAYLOV $PAYTOK $COLL $COLLLOV"; else echo FAILED; fi; '
                  'echo "MONEY $(wallet_money gwC.utxo.json)"')
        for name, (coins, state, pays) in WALLETS.items():
            with self.subTest(name):
                self.wallet("addr_C", coins)
                done = self.bash("-c", script)
                self.assertEqual(done.stderr, "")
                lines = done.stdout.strip().splitlines()
                if pays is None:
                    self.assertEqual(len(lines), 3, lines)           # one line says why, then FAILED and MONEY
                    self.assertTrue(lines[0].startswith("NO MONEY: wallet C "), lines[0])
                    self.assertTrue(lines[0].endswith("Run: " + reader.TOPUP_COMMAND), lines[0])
                    self.assertEqual(lines[1], "FAILED")
                else:
                    self.assertEqual(len(lines), 2, lines)
                    word, pay, lovelace, receipts, coll, coll_lovelace = lines[0].split()
                    self.assertEqual((word, pay), ("PICK", "t%d#0" % pays))
                    self.assertEqual(int(lovelace), coins[pays][0])
                    self.assertEqual(int(receipts), coins[pays][1].get((POLICY, reader.RECEIPT_HEX), 0))
                    self.assertEqual(coins[int(coll[1:-2])], coin(5))
                    self.assertEqual(int(coll_lovelace), 5 * ADA)
                money, collateral = lines[-1].split()[1:]
                self.assertEqual(collateral, "yes" if coin(5) in coins else "no")
                self.assertEqual(round(int(money) / 1e6, 1), reader.wallet_report(kupo_coins(coins))["ada"])

    def outputs(self):
        with open(os.path.join(self.dir, "built.json")) as f:
            args = json.load(f)
        return [args[i + 1] for i, x in enumerate(args) if x == "--tx-out"]

    def topup(self):
        self.write("addr_genesis.json", json.dumps({"g#0": {"value": {"lovelace": 10 ** 15}}}))
        return self.bash(TOPUP_SCRIPT, "42")          # no wallet named: every wallet with keys (C and D here)

    def test_topup_gives_only_what_is_missing(self):
        self.wallet("addr_C", [coin(4.99, receipts=1209), coin(4.98, receipts=1)])     # no collateral, almost empty
        self.wallet("addr_D", [coin(4000, receipts=3), coin(5)])                       # enough
        done = self.topup()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        added = 4995 * ADA                       # 5000 minus the 5.97 ADA left for paying, rounded up to whole ADA
        change = 10 ** 15 - added - 5 * ADA - 1000
        self.assertEqual(self.outputs(), ["addr_genesis+%d" % change,                  # the change is output #0
                                          "addr_C+%d" % added, "addr_C+%d" % (5 * ADA)])
        self.assertIn("wallet D: 3998.000000 ADA left for paying: enough, nothing to do", done.stdout)
        self.assertIn("TOPUP done: wallet(s) C,", done.stdout.splitlines()[-1])

    def test_topup_only_restores_a_missing_collateral_coin(self):
        self.wallet("addr_C", [coin(4000)])
        self.wallet("addr_D", [coin(4000), coin(5)])
        done = self.topup()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.outputs()[1:], ["addr_C+%d" % (5 * ADA)])

    def test_topup_does_nothing_when_all_have_enough(self):
        for address in ("addr_C", "addr_D"):
            self.wallet(address, [coin(5000), coin(5)])
        done = self.topup()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(done.stdout.splitlines()[-1], "TOPUP not needed: every wallet has enough")
        self.assertFalse(os.path.exists(os.path.join(self.dir, "built.json")))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "submitted")))


if __name__ == "__main__":
    unittest.main()
