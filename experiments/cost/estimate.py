#!/usr/bin/env python3
"""What would one year of writing sensor readings to the public Cardano network cost a customer?

  python3 estimate.py                      all tables, readings every 5 minutes, ADA price of 27 November 2026
  python3 estimate.py --interval 15        main tables for one reading every 15 minutes
  python3 estimate.py --usd 0.30           another ADA price in USD (the CHF price follows at the same exchange rate)
  python3 estimate.py --chf 0.25           another ADA price in CHF (--usd and --chf together set both)

Standard library only. Reads nothing from the network. The metadata bytes come from the real encoder of the gateway
(../pipeline/layout.py); everything else comes from the constants below, each with its source and date.

"measured" = read from real transactions or from cardano-cli. "computed" = derived from measured values.
1 ADA = 1,000,000 lovelace.
"""
from __future__ import annotations

import argparse
import math
import os
import sys
from functools import lru_cache
from typing import Dict, List, NamedTuple, Optional, Tuple

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "pipeline"))
import layout  # noqa: E402  (needs the path above)

# =====================================================================================================================
# Public network (mainnet) protocol parameters
# =====================================================================================================================
# Source 1, all values: https://api.koios.rest/api/v1/cli_protocol_params and /epoch_params?_epoch_no=670
#   (read 27 November 2026, epoch 670, protocol version 11).
# Source 2, partly:
#   fee per byte, fixed fee, collateral %, reference script price: developers.cardano.org, "fees" page (updated
#     29 July 2026), .../docs/developers/curriculum/fundamentals/core-concepts/fees/
#   execution unit prices, cost per UTxO byte, max tx size: cardano-course.gitbook.io, handbook "protocol
#     parameters" (undated; its execution unit LIMIT is old)
#   execution unit limit per transaction: intersectmbo.org, news of 3 August 2026 (16.5 M memory; a rise to
#     17.5 M was then up for vote, and Koios still showed 16.5 M on 27 November 2026)
MAINNET = {
    "fee_fixed": 155381,             # lovelace per transaction
    "fee_per_byte": 44,              # lovelace per byte of the transaction
    "price_mem": 0.0577,             # lovelace per unit of script memory
    "price_steps": 0.0000721,        # lovelace per script CPU step
    "ref_script_per_byte": 15,       # lovelace per byte of referenced script (first 25,600 bytes; then x 1.2)
    "utxo_cost_per_byte": 4310,      # lovelace locked per byte of an output (+ 160 bytes)
    "max_tx_size": 16384,            # bytes
    "max_tx_mem": 16500000,
    "max_tx_steps": 10000000000,
    "collateral_percent": 150,
}

# The private test chain (read with cardano-cli on seedvm, 27 November 2026). Fees there are not real money.
PRIVATE = dict(MAINNET, fee_fixed=0, fee_per_byte=1, ref_script_per_byte=0, max_tx_mem=140000000)

# =====================================================================================================================
# ADA price, 27 November 2026 about 16:58 UTC
# =====================================================================================================================
#   CoinGecko  api.coingecko.com/api/v3/simple/price      USD 0.148963   CHF 0.124454   (updated 16:57:41 UTC)
#   Coinbase   api.coinbase.com/v2/prices/ADA-xxx/spot    USD 0.148695   CHF 0.124225
#   Kraken     api.kraken.com/0/public/Ticker (last)      USD 0.148794   (no CHF pair)
#     Kraken in CHF with the rate 0.83572 of api.frankfurter.app (27 November 2026)     CHF 0.124350
# Used: the middle value of the three.
ADA_USD = 0.148794
ADA_CHF = 0.124350

# =====================================================================================================================
# Measured on the test chain
# =====================================================================================================================
# 10,138 real batch transactions in /tmp/p0n of pool 1 (27 November 2026): transaction bytes minus the CBOR bytes of
# the metadata value was 1260 to 1266. The spread is the width of the numbers (fee, coin, receipt count). On mainnet
# the fee and the total collateral are larger numbers (2 bytes more each), so we take 1266 + 4. (computed)
OVERHEAD_SCRIPT = 1270           # bytes besides the metadata value: today's transaction, script inside
# Same batch sent three ways, 13 November 2026 (../contract/phase3/results/costs.csv): 2289 / 1633 / 1264 bytes.
REF_SAVES_BYTES = 2289 - 1633    # a reference script instead of the script inside: 656 bytes fewer (measured)
OVERHEAD_REF = OVERHEAD_SCRIPT - REF_SAVES_BYTES
OVERHEAD_PLAIN = 245             # metadata only, no contract: 238 measured + fee width + room for tokens (computed)
SCRIPT_BYTES = 688               # compiled gateway_write script (measured)

# Script execution units: (memory, steps) with 3 keys on the registry list, and what each further key adds.
# Measured by the node, 13 November 2026 (same costs.csv; checked at 3, 10 and 50 keys). The 251 Plutus V3 cost model
# values of that kind of test chain are identical to the first 251 of mainnet's 350 (compared 27 November 2026).
UNITS_AT_3 = {"script": (81802, 25896562), "ref": (99844, 31032167)}
UNITS_PER_KEY = (5458, 1573002)
CODE_UNITS = (130000, 45000000)  # what the gateway declares today, and pays for (EXU in ../contract/in-container)
UNIT_MARGIN = 1.10               # if more is needed than CODE_UNITS: measured + 10 %

# Real batch transactions of today's run: (readings, bytes, fee paid in lovelace), measured 27 November 2026
REAL_TX = [(1, 1310, 12057), (8, 1441, 12188), (31, 1669, 12416), (100, 2394, 13141)]
REAL_MEAN = {"transactions": 10138, "readings": 33.70, "bytes": 1696.32, "fee": 12443.32,
             "meta_per_reading": 12.84}

# The parts of the median real transaction (31 readings, 6 sensors, 1669 bytes), measured
TX_PARTS = [
    ("input: the coin that pays", 41), ("collateral input (the 5 ADA coin)", 41),
    ("reference input: the registry coin", 41), ("output: change coin with the receipt tokens", 83),
    ("collateral return output", 38), ("total collateral", 4), ("fee", 4), ("required signer (gateway key hash)", 35),
    ("mint: 1 receipt token", 42), ("script data hash", 35), ("metadata hash", 35),
    ("the contract script itself", 693), ("redeemer (32-byte batch hash + execution units)", 51),
    ("signature of the gateway", 106), ("metadata: 31 readings (407) + wrapper (9)", 416), ("CBOR framing", 4),
]

# Minimum ADA of outputs (cardano-cli calculate-min-required-utxo, utxoCostPerByte 4310, measured 27 November 2026)
CHANGE_MIN = 1047330             # change coin with the receipts, up to 4 billion receipts (1,030,090 with under 24)
REF_SCRIPT_MIN = 3857450         # an output that holds the 688-byte script
COLLATERAL_COIN = 5000000        # the gateway code keeps one coin of exactly 5 ADA for collateral

# Registry transactions of today's chain (measured): the one-time mint, and a change of the list
REG_MINT_BYTES, REG_MINT_UNITS = 833, (25655, 10263075)
REG_CHANGE_BYTES_5_KEYS = 402

# =====================================================================================================================
# Scenarios
# =====================================================================================================================
CUSTOMERS = [("small", [6]), ("medium", [6, 6, 8, 6]), ("large", [10] * 20)]    # sensors at each site
WRITES = [(5, "5 minutes"), (60, "hour"), (1440, "day")]                         # a site writes every ... (minutes)
INTERVALS = [1, 5, 15]                                                           # minutes between readings of a sensor
MINUTES_PER_YEAR = 365 * 24 * 60
GATEWAY_ID = "AGR-MEN-01"
KINDS = [("soil_moisture", 10, 345), ("temperature", 100, 2450), ("humidity", 10, 625)]   # kind, scale, a value
FIRST_TS = 1795800000
FIRST_SEQ = 1796791931           # the demo starts sequence numbers from the clock: 5 bytes each
BATCH_NO = 100000                # 5 bytes


# =====================================================================================================================
# Transactions
# =====================================================================================================================
def script_fee(mem: int, steps: int, p: Dict) -> int:
    return math.ceil(mem * p["price_mem"] + steps * p["price_steps"])


def tx_fee(size: int, p: Dict = MAINNET, units: Tuple[int, int] = (0, 0), ref_bytes: int = 0) -> int:
    """Minimum fee in lovelace of a transaction of `size` bytes that declares `units` (memory, steps)."""
    return (p["fee_fixed"] + p["fee_per_byte"] * size + script_fee(units[0], units[1], p)
            + p["ref_script_per_byte"] * ref_bytes)


def measured_units(keys: int, variant: str = "script") -> Tuple[int, int]:
    """Execution units the contract needs with `keys` gateways on the registry list (linear, from measurements)."""
    mem, steps = UNITS_AT_3[variant]
    return mem + (keys - 3) * UNITS_PER_KEY[0], steps + (keys - 3) * UNITS_PER_KEY[1]


def declared_units(keys: int, variant: str = "script", tight: bool = False) -> Tuple[int, int]:
    """Units the transaction declares (and pays): today's fixed values while they are enough, else measured + 10 %."""
    need = measured_units(keys, variant)
    if not tight and need[0] <= CODE_UNITS[0] and need[1] <= CODE_UNITS[1]:
        return CODE_UNITS
    return math.ceil(need[0] * UNIT_MARGIN), math.ceil(need[1] * UNIT_MARGIN)


def make_readings(sensors: int, interval_min: float, count: int, start: int = 0) -> List[Dict]:
    """`count` readings as the sensors of one site would send them, in time order, from reading number `start`."""
    out = []
    for i in range(start, start + count):
        s, turn = i % sensors, i // sensors
        kind, scale, value = KINDS[s % len(KINDS)]
        out.append({"sensor_id": "VIN_%03d" % (s + 1), "seq": FIRST_SEQ + turn,
                    "ts": FIRST_TS + int(round(turn * interval_min * 60)), "kind": kind, "value": value,
                    "scale": scale})
    return out


@lru_cache(maxsize=None)
def meta_bytes(sensors: int, interval_min: float, count: int, start: int = 0) -> int:
    """CBOR bytes of the metadata value of one batch, built by the gateway's own layout code."""
    obj = layout.build_batch(GATEWAY_ID, BATCH_NO, make_readings(sensors, interval_min, count, start))
    return layout.cbor_len(obj[str(layout.LABEL)])


def code_meta_room() -> int:
    """Largest metadata the gateway puts into one transaction today (layout.fits with its default reserve)."""
    return layout.MAX_TX - layout.TX_RESERVE - layout.AUX_WRAP - 3


def ledger_meta_room(overhead: int = OVERHEAD_SCRIPT) -> int:
    """Largest metadata the network's transaction size limit allows."""
    return MAINNET["max_tx_size"] - overhead


@lru_cache(maxsize=None)
def capacity(sensors: int, interval_min: float, room: int) -> int:
    """Largest number of readings whose metadata fits into `room` bytes."""
    lo, hi = 1, room // 8 + 1                          # a reading takes more than 8 bytes
    while lo < hi:
        mid = (lo + hi + 1) // 2
        lo, hi = (mid, hi) if meta_bytes(sensors, interval_min, mid) <= room else (lo, mid - 1)
    return lo


def fingerprint_bytes(count: int) -> int:
    """Metadata of the 'fingerprint only' option: [version, gateway, batch, t0, readings, sha256 as hex text].
    NOT implemented in the gateway; a layout assumed for this estimate."""
    return layout.cbor_len([2, GATEWAY_ID, BATCH_NO, FIRST_TS, count, "f" * 64])


# =====================================================================================================================
# One year
# =====================================================================================================================
class Year(NamedTuple):
    readings: float
    transactions: float
    meta_bytes: float
    tx_bytes: float
    fee_ada: float


def site_year(sensors: int, interval_min: float, write_min: float, keys: int, mode: str = "script",
              tight: bool = False) -> Year:
    """One site for one year. A transaction is written every `write_min` minutes, or at every reading when readings
    are rarer than that. mode: "script" (today), "ref" (reference script), "plain" (no contract),
    "fingerprint" (today's transaction, only a hash of the data in the metadata)."""
    window = max(write_min, interval_min)
    turns = max(1, int(round(window / interval_min)))             # readings of each sensor in one window
    per_window = sensors * turns
    windows = MINUTES_PER_YEAR / interval_min / turns
    if mode == "fingerprint":
        batches = [(per_window, fingerprint_bytes(per_window))]
    else:
        full = capacity(sensors, interval_min, code_meta_room())
        batches = []
        for start in range(0, per_window, full):                  # split when it does not fit
            n = min(full, per_window - start)
            batches.append((n, meta_bytes(sensors, interval_min, n, start)))
    meta = size = fee = 0
    for _, m in batches:
        if mode in ("script", "fingerprint"):
            s = OVERHEAD_SCRIPT + m
            f = tx_fee(s, MAINNET, declared_units(keys, "script", tight))
        elif mode == "ref":
            s = OVERHEAD_REF + m
            f = tx_fee(s, MAINNET, declared_units(keys, "ref", tight), SCRIPT_BYTES)
        elif mode == "plain":
            s = OVERHEAD_PLAIN + m
            f = tx_fee(s, MAINNET)
        else:
            raise ValueError("unknown mode %r" % mode)
        meta, size, fee = meta + m, size + s, fee + f
    return Year(windows * per_window, windows * len(batches), windows * meta, windows * size, windows * fee / 1e6)


def customer_year(sites: List[int], interval_min: float, write_min: float, mode: str = "script",
                  tight: bool = False) -> Year:
    """All sites of one customer: one gateway per site, all gateways on the customer's own registry list."""
    years = [site_year(n, interval_min, write_min, len(sites), mode, tight) for n in sites]
    return Year(*(sum(column) for column in zip(*years)))


# =====================================================================================================================
# Locked ADA and one-time costs
# =====================================================================================================================
def registry_min(keys: int) -> int:
    """Minimum ADA (lovelace) of the registry coin: address, 1 token and the list as inline datum. This formula gives
    exactly what cardano-cli gives for 1 key (1,224,040) and 5 keys (1,741,240)."""
    datum = 30 * keys + 2                                          # 30 bytes per key hash, list start and end
    head = 1 if datum < 24 else 2 if datum < 256 else 3
    output = 1 + 32 + (1 + 51) + (1 + 1 + 1 + 2 + head + datum)    # map, address, value, datum
    return (160 + output) * MAINNET["utxo_cost_per_byte"]


def locked_ada(gateways: int, ref: bool = False) -> Dict[str, float]:
    """ADA that is tied up (not spent). "stuck": cannot be taken out again, because the contract refuses to burn the
    tokens that sit on these coins. "recoverable": the owner can spend it later."""
    stuck = (gateways * CHANGE_MIN + registry_min(gateways)) / 1e6
    back = (gateways * COLLATERAL_COIN + (REF_SCRIPT_MIN if ref else 0)) / 1e6
    return {"stuck": stuck, "recoverable": back, "total": stuck + back}


def one_time_fees(gateways: int, ref: bool = False) -> Dict[str, float]:
    """Fees in ADA to set one customer up (computed from the measured sizes of today's setup transactions)."""
    parts = {"create the registry (one-shot mint)": tx_fee(REG_MINT_BYTES + 2, MAINNET, REG_MINT_UNITS)}
    base = REG_CHANGE_BYTES_5_KEYS - 5 * 30 + 2
    parts["add the other gateways to the list (%d)" % (gateways - 1)] = sum(
        tx_fee(base + 30 * keys) for keys in range(2, gateways + 1))
    parts["fund the administrator and the wallets (2)"] = (tx_fee(345)
                                                          + tx_fee(170 + 40 * (2 * gateways + 1)))
    if ref:
        parts["publish the reference script"] = tx_fee(1000)
    return {k: v / 1e6 for k, v in parts.items()}


# =====================================================================================================================
# Printing
# =====================================================================================================================
def table(head: List[str], rows: List[List[str]], left: int = 2) -> None:
    widths = [max(len(str(r[i])) for r in [head] + rows) for i in range(len(head))]
    for n, row in enumerate([head] + rows):
        print("  ".join(str(c).ljust(w) if i < left else str(c).rjust(w)
                        for i, (c, w) in enumerate(zip(row, widths))))
        if n == 0:
            print("  ".join("-" * w for w in widths))


def num(x: float, digits: int = 0) -> str:
    return "{:,.{}f}".format(x, digits)


def percent(x: float) -> str:
    return "%.1f %%" % (100 * x)


def title(text: str) -> None:
    print("\n" + text + "\n" + "=" * len(text))


def print_basics(usd: float, chf: float) -> None:
    title("Prices used")
    print("1 ADA = %.4f USD = %.4f CHF.  Mainnet fee = %s + %d x bytes + %s x memory + %s x steps lovelace."
          % (usd, chf, num(MAINNET["fee_fixed"]), MAINNET["fee_per_byte"], MAINNET["price_mem"],
             "%.7f" % MAINNET["price_steps"]))

    title("Check: the formula against fees really paid on the test chain")
    rows = []
    for readings, size, paid in REAL_TX:
        calc = tx_fee(size, PRIVATE, CODE_UNITS)
        rows.append([str(readings), num(size), num(paid), num(calc), str(paid - calc),
                     num(tx_fee(size + 4, MAINNET, CODE_UNITS))])
    table(["readings", "bytes", "paid (test chain)", "formula", "difference", "same on mainnet"], rows, left=0)
    print("lovelace. Mean of %s real batches: %s lovelace = %.4f ADA. Mainnet is dearer because it has a fixed fee"
          "\n(%s; test chain 0) and %d lovelace per byte (test chain 1). The script prices are the same."
          % (num(REAL_MEAN["transactions"]), num(REAL_MEAN["fee"]), REAL_MEAN["fee"] / 1e6,
             num(MAINNET["fee_fixed"]), MAINNET["fee_per_byte"]))


def print_transaction(interval: float) -> None:
    title("What one batch transaction carries today (measured, median transaction)")
    table(["part", "bytes"], [[a, str(b)] for a, b in TX_PARTS] + [["total", str(sum(b for _, b in TX_PARTS))]],
          left=1)

    title("Size and mainnet fee by batch size (6 sensors, one reading each %g min; computed)" % interval)
    rows = []
    top = capacity(6, interval, ledger_meta_room())
    code = capacity(6, interval, code_meta_room())
    for n, note in [(1, ""), (6, ""), (8, ""), (30, ""), (100, ""),
                    (code, "most the gateway code packs today"), (top, "most the network allows")]:
        m = meta_bytes(6, interval, n)
        mem, steps = measured_units(5)
        rows.append([num(n), num(m), num(m / n, 1), num(OVERHEAD_SCRIPT + m),
                     num(tx_fee(OVERHEAD_SCRIPT + m, MAINNET, CODE_UNITS) / 1e6, 4),
                     num(tx_fee(OVERHEAD_SCRIPT + m, MAINNET, CODE_UNITS) / 1e6 / n, 5), note])
    table(["readings", "metadata", "per reading", "tx bytes", "fee ADA", "ADA/reading", ""], rows, left=0)
    print("Fixed overhead: %s bytes besides the metadata (reference script: %s; no contract: %s)."
          % (num(OVERHEAD_SCRIPT), num(OVERHEAD_REF), num(OVERHEAD_PLAIN)))

    title("Script execution units by size of the registry list (they do not depend on the batch size)")
    rows = []
    for keys in (1, 4, 5, 11, 12, 20, 50):
        mem, steps = measured_units(keys)
        dm, ds = declared_units(keys)
        rows.append([str(keys), num(mem), num(steps), num(dm), num(ds),
                     "%.1f %% / %.1f %%" % (100 * dm / MAINNET["max_tx_mem"], 100 * ds / MAINNET["max_tx_steps"])])
    table(["keys", "needed memory", "needed steps", "declared memory", "declared steps", "of mainnet tx limit"], rows,
          left=0)
    print("Above 11 keys the fixed values in today's code (%s / %s) are too small and must be raised."
          % (num(CODE_UNITS[0]), num(CODE_UNITS[1])))


def print_main(interval: float, usd: float, chf: float) -> None:
    title("One year, one reading per sensor every %g minutes, today's transaction (full data on chain)" % interval)
    rows = []
    for name, sites in CUSTOMERS:
        for write, label in WRITES:
            y = customer_year(sites, interval, write)
            sensors = sum(sites)
            rows.append(["%s (%d %s, %d sensors)" % (name, len(sites), "site" if len(sites) == 1 else "sites", sensors), label, num(y.readings),
                         num(y.transactions), num(y.meta_bytes / 1e6, 2), num(y.fee_ada),
                         num(y.fee_ada * usd), num(y.fee_ada * chf), num(y.fee_ada * chf / sensors, 1),
                         num(y.fee_ada * chf / 2), num(y.fee_ada * chf * 2)])
    table(["customer", "write every", "readings", "transactions", "metadata MB", "fee ADA", "USD", "CHF",
           "CHF/sensor", "CHF, ADA x0.5", "CHF, ADA x2"], rows)
    if interval > WRITES[0][0]:
        print("Readings are rarer than every 5 minutes: '5 minutes' then means one transaction per reading time.")


def print_intervals(chf: float, usd: float) -> None:
    title("Reading every 1, 5 or 15 minutes (full data on chain)")
    rows = []
    for name, sites in CUSTOMERS:
        for interval in INTERVALS:
            for write, label in WRITES:
                y = customer_year(sites, interval, write)
                rows.append([name, "%g min" % interval, label, num(y.readings), num(y.transactions),
                             num(y.meta_bytes / 1e6, 2), num(y.fee_ada), num(y.fee_ada * usd), num(y.fee_ada * chf),
                             num(y.fee_ada * chf / sum(sites), 1)])
    table(["customer", "reading", "write every", "readings", "transactions", "metadata MB", "fee ADA", "USD",
           "CHF", "CHF/sensor"], rows, left=3)


def print_fingerprint(interval: float, usd: float, chf: float) -> None:
    title("Option: only a fingerprint (hash) on chain, reading every %g minutes -- NOT in today's code" % interval)
    rows = []
    for name, sites in CUSTOMERS:
        for write, label in WRITES[1:]:
            y = customer_year(sites, interval, write, "fingerprint")
            full = customer_year(sites, interval, write)
            rows.append([name, label, num(y.transactions), num(y.meta_bytes / 1e6, 2), num(y.fee_ada),
                         num(y.fee_ada * usd), num(y.fee_ada * chf), num(y.fee_ada * chf / sum(sites), 1),
                         num(y.fee_ada * chf / 2), num(y.fee_ada * chf * 2),
                         percent(1 - y.fee_ada / full.fee_ada)])
    table(["customer", "write every", "transactions", "metadata MB", "fee ADA", "USD", "CHF", "CHF/sensor",
           "CHF, ADA x0.5", "CHF, ADA x2", "cheaper than full data"], rows)
    print("Lost: the readings cannot be read from the chain. Whoever wants to check them needs the company's copy;\n"
          "if that copy is lost, the fingerprint proves nothing. The contract cannot check the readings (today's\n"
          "contract does not read them either: it checks who signed). Gateway and page would need new code.")


def print_locked(interval: float, usd: float, chf: float) -> None:
    title("ADA tied up (not spent) and one-time fees, per customer")
    rows = []
    for name, sites in CUSTOMERS:
        k = len(sites)
        lock = locked_ada(k)
        setup = sum(one_time_fees(k).values())
        month = customer_year(sites, interval, WRITES[0][0]).fee_ada / 12
        month_h = customer_year(sites, interval, 60).fee_ada / 12
        rows.append([name, str(k), num(lock["stuck"], 1), num(lock["recoverable"], 1), num(lock["total"], 1),
                     num(lock["total"] * chf, 2), num(setup, 2), num(setup * chf, 2), num(month), num(month_h)])
    table(["customer", "gateways", "stuck ADA", "recoverable ADA", "tied up ADA", "tied up CHF",
           "setup fees ADA", "setup CHF", "1 month of fees, 5-min writes", "hourly writes"], rows, left=1)
    extra = one_time_fees(1, ref=True)["publish the reference script"]
    print("The last two columns are the ADA to keep on the wallets for one month (it is spent, not locked).\n"
          "Reference script (optional, once): fee %.2f ADA and %.2f ADA tied up (recoverable)."
          % (extra, REF_SCRIPT_MIN / 1e6))
    print("Receipt tokens: every batch adds 1 to a counter on the same coin, so the number of coins and the locked\n"
          "ADA do NOT grow with the batches (change coin: 1.03 to 1.05 ADA). The contract only allows minting exactly\n"
          "+1, so receipts cannot be burned. Today's top-up adds a coin each time; each can keep up to about 2 ADA\n"
          "back until somebody merges the coins (the code does not).")


def levers(interval: float = 5) -> List[Tuple[str, float, str]]:
    """The medium customer, compared with today's transaction written every 5 minutes: (what, ADA a year, remark)."""
    sites = CUSTOMERS[1][1]
    total = [sum(sites)]
    return [
        ("baseline: write every 5 minutes", customer_year(sites, interval, 5).fee_ada, "today's code"),
        ("write once an hour", customer_year(sites, interval, 60).fee_ada, "settings only (--B, --T)"),
        ("write once a day", customer_year(sites, interval, 1440).fee_ada, "settings only; data a day late"),
        ("a reading every %g minutes (one transaction per reading)" % (interval * 3),
         customer_year(sites, interval * 3, 5).fee_ada, "less data"),
        ("fingerprint only, once a day", customer_year(sites, interval, 1440, "fingerprint").fee_ada,
         "new code; data not on chain"),
        ("one gateway for all 4 sites (every 5 minutes)", site_year(total[0], interval, 5, 1).fee_ada,
         "one key for all sites"),
        ("no contract, plain metadata transaction (5 minutes)",
         customer_year(sites, interval, 5, "plain").fee_ada, "no on-chain check of the gateway"),
        ("reference script (5 minutes)", customer_year(sites, interval, 5, "ref").fee_ada, "new gateway code"),
        ("declare only the units needed + 10 % (5 minutes)",
         customer_year(sites, interval, 5, tight=True).fee_ada, "setting (EXU), per list size"),
    ]


def print_levers(interval: float, chf: float) -> None:
    title("Which change saves most (medium customer, reading every %g minutes)" % interval)
    rows = levers(interval)
    base = rows[0][1]
    table(["change", "fee ADA a year", "CHF a year", "saves", "price of the change"],
          [[a, num(b), num(b * chf), percent(1 - b / base), c] for a, b, c in rows], left=1)


def print_not_included() -> None:
    title("Not included")
    print("Sensors and gateway hardware, servers and storage, a Cardano node or a paid API service, internet,\n"
          "development, operation and support, buying/exchanging ADA, taxes, margin, resent or failed transactions.\n"
          "Alternative: a private chain run by the company has no fee in real money, but the company has to run and\n"
          "secure the servers itself.")


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser(description="Yearly cost of sensor readings on the public Cardano network.")
    ap.add_argument("--interval", type=float, default=5.0, help="minutes between two readings of a sensor (5)")
    ap.add_argument("--usd", type=float, help="ADA price in USD")
    ap.add_argument("--chf", type=float, help="ADA price in CHF")
    a = ap.parse_args(argv)
    if not 0.1 <= a.interval <= 1440:
        ap.error("--interval must be between 0.1 and 1440 minutes")
    for price in (a.usd, a.chf):
        if price is not None and not price > 0:
            ap.error("a price must be above 0")
    usd, chf = a.usd, a.chf
    if usd is None:
        usd = ADA_USD if chf is None else chf * ADA_USD / ADA_CHF
    if chf is None:
        chf = usd * ADA_CHF / ADA_USD
    print_basics(usd, chf)
    print_transaction(a.interval)
    print_main(a.interval, usd, chf)
    print_intervals(chf, usd)
    print_fingerprint(a.interval, usd, chf)
    print_locked(a.interval, usd, chf)
    print_levers(a.interval, chf)
    print_not_included()


if __name__ == "__main__":
    main()
