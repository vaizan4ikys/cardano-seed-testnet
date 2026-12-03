"""Reader: keeps the state of the web page in memory, rebuilt from Kupo.

Kupo is the database. This module has no files and no SQLite. After a restart the state is read again from Kupo.

What it does
  poll_once()  asks Kupo (about every 2 s): new transactions (/matches?created_after=<cursor - window>), the metadata of
               every transaction it has not seen, and the block header hash of the batches that are not final yet.
               The window (default 300 slots) is read again on every poll, so a rollback is noticed.
  poll_tip()   asks the node for its tip (block number, slot, hash). The block number of a batch is the tip block at
               the moment the batch was first seen (the batch was just included, so this is right to about one
               block). Depth = tip block - batch block + 1. Final at depth >= final_depth (default 60 = k).
               A batch that was already on the chain when the server started has no first-seen record: its depth is
               ESTIMATED from the slots and marked 'estimate'.
  state()      everything the page shows, as plain data (lists, dicts, numbers, strings). Its "overview" block (see
               build_overview) gives the Overview page its sums, averages, batteries and watering advice ready-made.
  series()     every reading of selected sensors, for the history graphs and statistics (sensor_stats.py).
  Wallets      asks Kupo for the coins of every listed gateway wallet (about every 15 s). A gateway pays a small fee
               for every batch; state() says when a wallet is low or empty, and what to run then.

Identity: the gateway id inside the metadata is only what the sender wrote. The real identity is the address of
output #0 of the transaction (the change output at the gateway wallet). A table (gateways.json or sites.json: id ->
address, plus optional site name, region and sector) gives the id of that address; a batch whose declared id does not
match the id of its signer is flagged. With only_listed=True, only the gateways of the table (their batches and sensors)
appear in the state.

Clocks: the sensor timestamps come from the sensor machine. "Silent" is decided only with the server clock: the
time since this server last saw a NEW reading arrive from the chain. The age by the sensor clock is also given,
but only for information.

Used by server.py (nothing to run here). Input: Kupo over HTTP, the node tip from `docker exec ... cardano-cli`,
gateways.json. Output: the dict returned by Reader.state() (the JSON of /api/state: its field names are the contract
with page.html). Nothing is written to disk.
"""
from __future__ import annotations

import collections
import datetime
import itertools
import json
import math
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Collection, Dict, List, Optional, Set, Tuple

import kupo_reader
import layout

RECEIPT_HEX = "52454345495054"          # "RECEIPT" as hex (asset name of the receipt token)
UNITS = {"temperature": "°C", "humidity": "%", "soil_moisture": "%", "water_use": "L/min",
         "power": "kW", "voltage": "V", "consumption": "kW", "frequency": "Hz",
         "battery_charge": "%", "battery_temp": "°C"}
# kind -> (lowest, highest) normal value; outside = "out of range" (server.py --limits changes them)
DEFAULT_LIMITS = {"temperature": (-40.0, 60.0), "humidity": (0.0, 100.0), "soil_moisture": (0.0, 100.0),
                  "water_use": (0.0, 100.0), "power": (0.0, 250.0), "voltage": (207.0, 253.0),
                  "consumption": (0.0, 3000.0), "frequency": (49.8, 50.2),
                  "battery_charge": (0.0, 100.0), "battery_temp": (-20.0, 60.0)}
SITE_FIELDS = ("name", "region", "sector")   # optional texts of a site in the site file (null in the old format)
HISTORY_MINUTES = 30         # the state has one row per whole minute for this many minutes
SECONDS_PER_MINUTE = 60      # the history is counted in whole minutes
HISTORY_OTHER = "Other"      # sector name of readings from a gateway that has no sector
SILENT_BATCH_FACTOR = 2      # a gateway is a problem when it sent no batch for this many times silent_after
LIVE_LAG_SLOTS = 30          # a batch first seen this close to the tip is "just included"
TIP_STALE_S = 10             # a tip older than this is not used as the first-seen block
DOCKER_TIMEOUT_S = 20        # seconds for one docker command (tip query, registry files)
POOL1_NAME_PART = "-Pool-1-"  # part of the name of pool 1's container
DEFAULT_MAGIC = 42           # network magic of net 1
DEFAULT_REGISTRY_DIR = "/tmp/p0n"   # folder in pool 1's container with admin.addr, policy.id, token.hex
FALLBACK_BLOCKS_PER_SLOT = 0.2      # used for depth estimates while the tip has no usable ratio yet
MIN_LOOP_SLEEP_S = 0.2       # run_loop never spins faster than this
# The wallet of a gateway. The first two numbers and the command are those of contract/in-container/p0-lib.sh
# (test_reader.py checks that they are the same).
COLL_LOVELACE = 5000000          # the collateral coin: only lovelace, exactly 5 ADA; never used to pay
MIN_PAY_LOVELACE = 2000000       # a coin below 2 ADA no longer pays
TOPUP_COMMAND = "./experiments/demo/sites.sh topup"
BATCH_FEE_LOVELACE = 13000       # one batch costs about 0.0126 ADA (rounded up)
BATCH_SECONDS = 10               # a site writes one batch every 10 s (demo/sites.sh)
LOW_WALLET_SECONDS = 86400       # "low": the money lasts less than about one day
# How long a block takes (state "seconds_per_block", for "about N minutes until final"), measured from the node tip:
BLOCK_RATE_WINDOW_S = 600    # over the new blocks of the last 10 minutes ...
BLOCK_RATE_MIN_BLOCKS = 12   # ... and only when at least this many blocks were counted
BLOCK_STALL_S = 60           # a longer time without a new block: start measuring again

# The "overview" block of the state (see build_overview). Grouping is by kind, not by sector name.
AGRICULTURE_KINDS = ("soil_moisture", "temperature", "humidity", "water_use")
ENERGY_KINDS = ("power", "voltage", "consumption", "frequency", "battery_charge", "battery_temp")
AGRICULTURE_FIELDS = (("soil_moisture", "soil_moisture_pct"), ("temperature", "temperature_c"),
                      ("humidity", "humidity_pct"), ("water_use", "water_use_lpm"))   # kind -> field of a site row
DRY_SOIL_PCT = 20.0          # a plant needs water when its soil moisture is below this (advice only, not an issue)
PLANTS_OF_SITE = {"Vineyard": "the vines", "Orchard": "the trees"}   # site name -> plants named in the advice text
OTHER_PLANTS = "the plants"  # used for every other site name
POWER_CAPACITY_KW = 150.0    # installed solar capacity of ONE power sensor (3 sensors = 450 kW)
LOAD_SCALE_KW = 1500.0       # end of the load scale for ONE consumption sensor (3 sensors = 4500 kW)
# Normal ranges of the simulator (the same numbers as sensor.RANGES; the page draws them as a band on its scales).
VOLTAGE_NORMAL = (228.0, 232.0)         # V
FREQUENCY_NORMAL = (49.95, 50.05)       # Hz
OVERVIEW_DECIMALS = 1        # averages and totals of the overview are rounded to this many decimals ...
FREQUENCY_DECIMALS = 2       # ... except the frequency
BATTERY_NAME = "Battery %d"  # batteries are numbered 1, 2, ... in gateway-file order


def default_log(msg: str) -> None:
    """Print one line with the time of day."""
    print("%s %s" % (datetime.datetime.now().strftime("%H:%M:%S"), msg), flush=True)


def parse_limits(text: Optional[str]) -> Dict[str, Tuple[float, float]]:
    """'temperature=-40:60,humidity=0:100' -> dict kind -> (lo, hi). Starts from the defaults."""
    out = dict(DEFAULT_LIMITS)
    for part in filter(None, (text or "").split(",")):
        kind, rng = part.split("=")
        lo, hi = rng.split(":")
        if kind not in layout.KINDS:
            raise ValueError("unknown kind: %s" % kind)
        out[kind] = (float(lo), float(hi))
    return out


Site = Dict[str, Optional[str]]      # one gateway: address, name, region, sector (the last three may be None)


def _site_text(value: Any) -> Optional[str]:
    """A text of the site file, or None when it is missing or not a text."""
    return value if isinstance(value, str) and value else None


def normalize_gateways(data: Any) -> Dict[str, Site]:
    """The content of a gateway file -> {gateway id: {"address", "name", "region", "sector"}}.

    Two formats are understood, also mixed:
      old   {"GW01": "addr_test1..."}                      name, region and sector are None
      sites {"AGR-MEN-01": {"address": "addr_test1...", "name": "Vineyard", "region": "Mendrisio",
                            "sector": "Agriculture"}}
    An entry without an address is left out."""
    out: Dict[str, Site] = {}
    if not isinstance(data, dict):
        return out
    for gw_id, entry in data.items():
        if isinstance(entry, dict):
            address = _site_text(entry.get("address"))
            fields = {f: _site_text(entry.get(f)) for f in SITE_FIELDS}
        else:
            address, fields = _site_text(entry), {f: None for f in SITE_FIELDS}
        if address:
            out[str(gw_id)] = dict(address=address, **fields)
    return out


def load_gateways(path: str) -> Dict[str, Site]:
    """Read gateways.json or sites.json (see normalize_gateways). Returns {} if the file is missing or not JSON."""
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return normalize_gateways(data)


# ---------------------------------------------------------------- the layout check

def _is_int(x: Any) -> bool:
    """True for integers, but not for True/False."""
    return isinstance(x, int) and not isinstance(x, bool)


def parse_our_batch(obj: Dict[str, Any]) -> Dict[str, Any]:
    """Metadata object of label 1000 -> dict (gateway, batch_no, t0, readings).
    ValueError if it is not our layout."""
    v = obj.get(str(layout.LABEL))
    if not isinstance(v, list) or len(v) != 5:
        raise ValueError("label 1000 is not a list of 5")
    version, gw, batch_no, t0, groups = v
    if version != layout.VERSION or not isinstance(gw, str) or not _is_int(batch_no) or not _is_int(t0):
        raise ValueError("header fields do not match")
    if not isinstance(groups, list):
        raise ValueError("groups is not a list")
    for g in groups:
        if not isinstance(g, list) or len(g) != 4:
            raise ValueError("bad group")
        sensor, kind, scale, rows = g
        if not isinstance(sensor, str) or kind not in layout.KIND_NAMES or not _is_int(kind):
            raise ValueError("bad sensor or kind")
        if not _is_int(scale) or scale < 1 or not isinstance(rows, list):
            raise ValueError("bad scale or rows")
        for r in rows:
            if not isinstance(r, list) or len(r) != 3 or not all(_is_int(x) for x in r):
                raise ValueError("bad reading")
    return {"gateway": gw, "batch_no": batch_no, "t0": t0, "readings": layout.decode_batch(obj)}


# ---------------------------------------------------------------- Kupo and node access

def parse_prometheus(text: str) -> Dict[str, float]:
    """Prometheus text ("name value" per line, # = comment) -> {name: value}."""
    out = {}
    for line in text.splitlines():
        if line and not line.startswith("#"):
            parts = line.split()
            if len(parts) == 2:
                try:
                    out[parts[0]] = float(parts[1])
                except ValueError:
                    pass
    return out


def parse_health(text: str) -> Dict[str, Any]:
    """Kupo's /health answer. Without an Accept header it is JSON, with Accept: text/plain it is Prometheus text."""
    if text.lstrip().startswith("{"):
        d = json.loads(text)
        return {"checkpoint": int(d.get("most_recent_checkpoint") or 0),
                "node_tip": int(d.get("most_recent_node_tip") or 0),
                "connected": d.get("connection_status") == "connected",
                "synced": float(d.get("network_synchronization") or 0)}
    m = parse_prometheus(text)
    return {"checkpoint": int(m.get("kupo_most_recent_checkpoint", 0)),
            "node_tip": int(m.get("kupo_most_recent_node_tip", 0)),
            "connected": m.get("kupo_connection_status", 0) >= 1,
            "synced": m.get("kupo_network_synchronization", 0)}


class KupoClient(kupo_reader.Kupo):
    """kupo_reader.Kupo plus /health and the raw /matches list."""

    def health(self) -> Dict[str, Any]:
        """{'checkpoint': slot, 'node_tip': slot, 'connected': bool, 'synced': float}.
        Raises if Kupo cannot be reached."""
        try:
            with urllib.request.urlopen(self.base + "/health", timeout=self.timeout) as r:
                text = r.read().decode()
        except urllib.error.HTTPError as e:      # Kupo answers 503 without a node connection; the body is still there
            text = e.read().decode()
        return parse_health(text)

    def matches(self, after_slot: int) -> List[Dict[str, Any]]:
        """Raw /matches list (all outputs created from after_slot on), oldest first."""
        data, _ = self._get("/matches", created_after=max(after_slot, 1), order="oldest_first")
        return data


class DockerTip:
    """Node tip from cardano-cli inside the pool 1 container: get() -> {'block', 'slot', 'hash'}."""

    def __init__(self, container: Optional[str] = None, magic: int = DEFAULT_MAGIC, timeout: int = DOCKER_TIMEOUT_S):
        self.container, self.magic, self.timeout = container, magic, timeout

    def _find(self) -> str:
        """Name of pool 1's container (found with docker ps)."""
        r = subprocess.run(["docker", "ps", "--format", "{{.Names}}"],
                           capture_output=True, text=True, timeout=self.timeout)
        for name in r.stdout.split():
            if POOL1_NAME_PART in name:
                return name
        raise RuntimeError("no pool 1 container found")

    def container_name(self) -> str:
        """Name of pool 1's container: the one given, else the one found with docker ps (and remembered)."""
        if not self.container:
            self.container = self._find()
        return self.container

    def get(self) -> Dict[str, Any]:
        """Ask the node for its tip. Raises RuntimeError when docker or cardano-cli fails."""
        cmd = ["docker", "exec", self.container_name(), "cardano-cli", "conway", "query", "tip",
               "--socket-path", "/node.socket", "--testnet-magic", str(self.magic)]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout)
        except subprocess.TimeoutExpired:
            raise RuntimeError("cardano-cli tip timed out")
        if r.returncode != 0:
            self.container = None          # look again next time
            raise RuntimeError("tip query failed: %s" % (r.stderr.strip()[-200:] or r.returncode))
        d = json.loads(r.stdout)
        return {"block": int(d["block"]), "slot": int(d["slot"]), "hash": d["hash"]}


# ---------------------------------------------------------------- how deep is a transaction?
# One method for the web page (Reader below) and for the gateway (confirm.py): Kupo gives the slot of a transaction,
# the node gives the tip (block number and slot). Kupo does not give block numbers, so the block of a transaction
# is the tip block at the moment it was first seen, or an estimate from the slots when it was seen late.

def blocks_per_slot(tip: Optional[Dict[str, Any]]) -> float:
    """Average number of blocks per slot on this chain (from the tip), for depth estimates."""
    if tip and tip["slot"] > 0 and tip["block"] > 0:
        return tip["block"] / float(tip["slot"])
    return FALLBACK_BLOCKS_PER_SLOT


class BlockRate:
    """Seconds per block as seen by this server: the times at which the node tip showed a new block."""

    def __init__(self) -> None:
        self.block = None                       # newest block number seen
        self.seen = collections.deque()         # (time, block number) of each new block, oldest first

    def add(self, now: float, block: int) -> None:
        """Take one look at the tip. The first look is not used (when its block appeared is not known). After a chain
        that went back or stood still the measuring starts again."""
        previous, self.block = self.block, block
        if previous is None or block == previous:
            return
        if block < previous or (self.seen and now - self.seen[-1][0] > BLOCK_STALL_S):
            self.seen.clear()
        self.seen.append((now, block))
        while now - self.seen[0][0] > BLOCK_RATE_WINDOW_S:
            self.seen.popleft()

    def seconds_per_block(self, now: float) -> Optional[float]:
        """Average seconds per block, or None while it is not known well enough."""
        if not self.seen or now - self.seen[-1][0] > BLOCK_STALL_S:
            return None
        (first_time, first_block), (last_time, last_block) = self.seen[0], self.seen[-1]
        blocks = last_block - first_block
        if blocks < BLOCK_RATE_MIN_BLOCKS:
            return None
        return round((last_time - first_time) / float(blocks), 2)


def estimated_block(tip: Optional[Dict[str, Any]], slot: int) -> Optional[int]:
    """Block number of a transaction in `slot`, guessed from the tip and the blocks-per-slot ratio."""
    if not tip:
        return None
    back = int(round(max(tip["slot"] - slot, 0) * blocks_per_slot(tip)))
    return max(tip["block"] - back, 1)


def first_seen_block(tip: Optional[Dict[str, Any]], tip_is_fresh: bool, slot: int) -> Tuple[Optional[int], bool]:
    """(block, estimate) for a transaction that has just been found in `slot`.
    A transaction found close to a fresh tip is in the tip block (or the next one); otherwise it is estimated."""
    if not tip:
        return None, True
    if tip_is_fresh and tip["slot"] - slot <= LIVE_LAG_SLOTS:
        # a tip that is older than the transaction means the transaction is in a newer block than the tip
        return (tip["block"] + 1 if tip["slot"] < slot else tip["block"]), False
    return estimated_block(tip, slot), True


# ---------------------------------------------------------------- the registry (who may send)

_B32 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"      # the 32 characters of the bech32 alphabet


def address_key_hash(addr: str) -> Optional[str]:
    """bech32 Cardano address -> payment key hash (28 bytes, hex), or None.
    The checksum is not verified (the address comes from our own file)."""
    try:
        _, data = addr.rsplit("1", 1)
        vals = [_B32.index(c) for c in data[:-6]]
        acc, bits, out = 0, 0, []
        for v in vals:
            acc = (acc << 5) | v
            bits += 5
            while bits >= 8:
                bits -= 8
                out.append((acc >> bits) & 0xFF)
        return bytes(out[1:29]).hex() if len(out) >= 29 else None
    except (ValueError, AttributeError):
        return None


def parse_key_list(cbor_hex: str) -> List[str]:
    """The registry datum (CBOR: a list of 28-byte strings, definite or indefinite) -> [hex, ...].
    Raises ValueError on anything else."""
    b = bytes.fromhex(cbor_hex)
    pos = 0

    def head():
        """Read one CBOR head at pos: (major type, length or number; None = indefinite length)."""
        nonlocal pos
        ib = b[pos]
        pos += 1
        major, info = ib >> 5, ib & 31
        if info < 24:
            return major, info
        if info in (24, 25, 26, 27):
            n = 1 << (info - 24)
            v = int.from_bytes(b[pos:pos + n], "big")
            pos += n
            return major, v
        if info == 31:
            return major, None
        raise ValueError("bad CBOR")

    if b and b[0] >> 5 == 6:                  # a constructor tag around the list: skip it
        head()
    major, n = head()
    if major != 4:
        raise ValueError("registry datum is not a list")
    keys = []
    while True:
        if n is None and b[pos] == 0xFF:
            break
        if n is not None and len(keys) >= n:
            break
        major, ln = head()
        if major != 2 or ln is None:
            raise ValueError("registry list item is not a byte string")
        keys.append(b[pos:pos + ln].hex())
        pos += ln
    return keys


class Registry:
    """Reads the gateway list from the chain through Kupo: the one coin at the administrator address that holds
    the registry token."""

    def __init__(self, kupo: kupo_reader.Kupo, directory: str = DEFAULT_REGISTRY_DIR,
                 container: Optional[str] = None, clock: Callable[[], float] = time.time,
                 log: Callable[[str], None] = default_log):
        self.kupo, self.directory, self.container, self.clock, self.log = kupo, directory, container, clock, log
        self.ident = None                    # (address, "policy.token")
        self.keys, self.last_ok, self.error = None, None, "not asked yet"

    def _identity(self) -> Tuple[str, str]:
        """(administrator address, "policy.token") of the registry coin, read once from the files in the container."""
        if self.ident:
            return self.ident
        if not self.container:
            self.container = DockerTip()._find()
        read_files = "cd %s && for f in admin.addr policy.id token.hex; do cat $f; echo; done" % self.directory
        r = subprocess.run(["docker", "exec", self.container, "sh", "-c", read_files],
                           capture_output=True, text=True, timeout=DOCKER_TIMEOUT_S)
        parts = r.stdout.split()
        if r.returncode != 0 or len(parts) != 3:
            raise RuntimeError("registry files not found in %s" % self.directory)
        self.ident = (parts[0], parts[1] + "." + parts[2])
        return self.ident

    def poll(self) -> bool:
        """Read the registry coin and its datum from Kupo. Returns True on success; an error is kept in self.error."""
        try:
            addr, asset = self._identity()
            data, _ = self.kupo._get("/matches/" + addr + "?unspent")
            hits = [m for m in data if asset in (m.get("value", {}).get("assets") or {})]
            if len(hits) != 1:
                raise RuntimeError("%d registry coins found (expected 1)" % len(hits))
            h = hits[0].get("datum_hash")
            if not h:
                raise RuntimeError("registry coin has no datum")
            d, _ = self.kupo._get("/datums/" + h)
            self.keys, self.last_ok, self.error = set(parse_key_list(d["datum"])), self.clock(), None
        except Exception as e:
            if self.error is None:
                self.log("registry unreadable: %s" % e)
            self.error = str(e)
            return False
        return True

    def info(self) -> Dict[str, Any]:
        """The 'registry' part of the page state."""
        return {"known": self.keys is not None, "size": len(self.keys) if self.keys is not None else None,
                "error": self.error, "age": None if self.last_ok is None else round(self.clock() - self.last_ok, 1)}

    def approved(self, address):
        """True / False, or None if the list is not known (yet) or the address has no key hash."""
        if self.keys is None:
            return None
        h = address_key_hash(address)
        return None if h is None else h in self.keys


# ---------------------------------------------------------------- the wallets of the gateways

def wallet_report(coins: List[Dict[str, Any]]) -> Dict[str, Any]:
    """What is left in a gateway wallet; coins = its unspent outputs as Kupo lists them. The same rules as gw_utxos in
    p0-lib.sh: the collateral coin never pays; a coin that pays holds only lovelace and RECEIPT tokens.

    -> {"state": "ok" | "low" | "empty", "ada": money left for paying, "seconds_left": about how long it lasts,
        "text": plain words for the page (None when all is well), "command": what to run (None when all is well)}"""
    collateral, money, biggest = False, 0, 0
    for coin in coins:
        value = coin.get("value") or {}
        lovelace, assets = value.get("coins", 0), value.get("assets") or {}
        if not assets and lovelace == COLL_LOVELACE:
            collateral = True
        elif all(asset.partition(".")[2] == RECEIPT_HEX for asset in assets):
            money += max(lovelace - MIN_PAY_LOVELACE, 0)
            biggest = max(biggest, lovelace)
    seconds = money // BATCH_FEE_LOVELACE * BATCH_SECONDS
    state, text = "ok", None
    if biggest < MIN_PAY_LOVELACE:
        state, text = "empty", "the wallet is empty, so no data reaches the blockchain"
    elif not collateral:
        state, text = "empty", "the wallet has no collateral coin, so no data reaches the blockchain"
    elif seconds < LOW_WALLET_SECONDS:
        hours = seconds // 3600
        left = "less than 1 hour" if hours < 1 else "about %d hour%s" % (hours, "" if hours == 1 else "s")
        state, text = "low", "the wallet is low: money for %s" % left
    if text:
        text += ". Run: " + TOPUP_COMMAND
    return {"state": state, "ada": round(money / 1e6, 1), "seconds_left": seconds, "text": text,
            "command": TOPUP_COMMAND if text else None}


class Wallets:
    """Reads the coins of the gateway wallets from Kupo and keeps one wallet_report for each address."""

    def __init__(self, kupo: kupo_reader.Kupo, addresses: List[str], log: Callable[[str], None] = default_log):
        self.kupo, self.addresses, self.log = kupo, list(addresses), log
        self.reports: Dict[str, Dict[str, Any]] = {}
        self.error: Optional[str] = None

    def _read(self, address: str) -> Dict[str, Any]:
        """Ask Kupo for the coins of one wallet and keep its new report."""
        coins, _ = self.kupo._get("/matches/" + address + "?unspent")
        self.reports[address] = wallet_report(coins)
        return self.reports[address]

    def balances(self) -> Dict[str, Optional[float]]:
        """Read every wallet now (not the report of the last poll): address -> ADA left for paying, None for a
        wallet that Kupo could not give."""
        out: Dict[str, Optional[float]] = {}
        for address in self.addresses:
            try:
                out[address] = self._read(address)["ada"]
            except Exception:
                out[address] = None
        return out

    def poll(self) -> bool:
        """Read every wallet. Returns True when all were read; one that could not be read keeps its last report."""
        error = None
        for address in self.addresses:
            try:
                self._read(address)
            except Exception as e:
                error = str(e)
        if error and not self.error:
            self.log("wallets unreadable: %s" % error)
        self.error = error
        return error is None

    def info(self, address: str) -> Optional[Dict[str, Any]]:
        """The report of a wallet, or None when it has not been read (or is not a listed gateway)."""
        return self.reports.get(address)


# ---------------------------------------------------------------- the overview block
# Built from the sensor rows of the state (the latest value of each sensor). With only_listed the rows of other
# gateways are not there, so they do not count here either. The functions have no state: rows in, plain data out.

Row = Dict[str, Any]         # one sensor row of the state


def _site_label(gw_id: str, site: Optional[Site]) -> str:
    """"<site>, <region>" from the site file; just the site name when there is no region; the gateway id when there
    is no site name."""
    name = (site or {}).get("name")
    if not name:
        return gw_id
    region = (site or {}).get("region")
    return "%s, %s" % (name, region) if region else name


def _average(values: List[float], decimals: int = OVERVIEW_DECIMALS) -> Optional[float]:
    """Average rounded to `decimals`; None for an empty list."""
    return round(sum(values) / len(values), decimals) if values else None


def _one_decimal(value: float) -> float:
    """A value rounded like the averages of the overview (a temperature has 2 decimals in its sensor row)."""
    return round(value, OVERVIEW_DECIMALS)


def _total(values: List[float], decimals: int = OVERVIEW_DECIMALS) -> Optional[float]:
    """Sum rounded to `decimals`; None for an empty list."""
    return round(sum(values), decimals) if values else None


def _live(rows: List[Row], kind: str) -> List[float]:
    """Latest values of the sensors of this kind that are not silent."""
    return [r["latest"] for r in rows if r["kind"] == kind and not r["silent"]]


def _count(rows: List[Row], kind: str) -> int:
    """How many sensors of this kind there are (silent ones included)."""
    return sum(1 for r in rows if r["kind"] == kind)


def _of_kind(rows: List[Row], kind: str) -> List[Row]:
    """The rows of this kind, sorted by sensor id."""
    return sorted((r for r in rows if r["kind"] == kind), key=lambda r: r["sensor"])


def _gateway_order(gateways: Dict[str, Site], rows: List[Row]) -> List[str]:
    """Gateway ids that have sensor rows: the gateways of the site file first (file order), then the others by id."""
    with_rows = {r["gateway"] for r in rows}
    listed = [g for g in gateways if g in with_rows]
    return listed + sorted(with_rows - set(listed))


def _sites_with(kinds: Tuple[str, ...], order: List[str], by_gw: Dict[str, List[Row]],
                gateways: Dict[str, Site]) -> List[Dict[str, Any]]:
    """One entry (gateway, label, sector) per gateway that has a sensor of one of these kinds."""
    return [{"gateway": gw, "label": _site_label(gw, gateways.get(gw)),
             "sector": (gateways.get(gw) or {}).get("sector")}
            for gw in order if any(r["kind"] in kinds for r in by_gw[gw])]


def _plants(site: Optional[Site]) -> str:
    """The plants named in the advice of this site: "the vines", "the trees" or "the plants"."""
    return PLANTS_OF_SITE.get((site or {}).get("name") or "", OTHER_PLANTS)


def _soil_rows(order: List[str], by_gw: Dict[str, List[Row]], gateways: Dict[str, Site]) -> List[Dict[str, Any]]:
    """One entry per soil moisture sensor, gateways in `order`, sensors by id. A silent sensor keeps its last value
    but is never "dry" (an old value gives no advice)."""
    out = []
    for gw in order:
        label = _site_label(gw, gateways.get(gw))
        for r in _of_kind(by_gw[gw], "soil_moisture"):
            out.append({"sensor": r["sensor"], "gateway": gw, "label": label, "value": r["latest"],
                        "dry": not r["silent"] and r["latest"] < DRY_SOIL_PCT, "silent": r["silent"]})
    return out


def _water_advice(soil: List[Dict[str, Any]], gateways: Dict[str, Site]) -> List[Dict[str, Any]]:
    """One sentence for every dry soil sensor."""
    return [{"gateway": s["gateway"], "sensor": s["sensor"],
             "text": "%s: the soil at %s is dry (%.1f %%), %s need water"
                     % (s["label"], s["sensor"], s["value"], _plants(gateways.get(s["gateway"])))}
            for s in soil if s["dry"]]


def _agriculture_block(order: List[str], by_gw: Dict[str, List[Row]], gateways: Dict[str, Site]) -> Dict[str, Any]:
    """The agriculture part of the overview: values per site, soil moisture per sensor, advice."""
    sites = _sites_with(AGRICULTURE_KINDS, order, by_gw, gateways)
    for site in sites:
        for kind, field in AGRICULTURE_FIELDS:
            site[field] = _average(_live(by_gw[site["gateway"]], kind))
    soil = _soil_rows(order, by_gw, gateways)
    return {"sites": sites, "soil": soil, "dry_below_pct": DRY_SOIL_PCT, "advice": _water_advice(soil, gateways)}


def _battery(number: int, gw: str, label: str, charge: Optional[Row], temp: Optional[Row]) -> Dict[str, Any]:
    """One battery from its charge sensor and its temperature sensor (either may be None)."""
    partners = [r for r in (charge, temp) if r]
    return {"name": BATTERY_NAME % number, "gateway": gw, "label": label,
            "charge_pct": _one_decimal(charge["latest"]) if charge else None,
            "temperature_c": _one_decimal(temp["latest"]) if temp else None,
            "charge_sensor": charge["sensor"] if charge else None, "temp_sensor": temp["sensor"] if temp else None,
            "silent": any(r["silent"] for r in partners)}


def _batteries(order: List[str], by_gw: Dict[str, List[Row]], gateways: Dict[str, Site]) -> List[Dict[str, Any]]:
    """Per gateway the charge sensors (by id) are paired with the temperature sensors (by id): 1st with 1st, and so
    on. A sensor without a partner gives a battery with the other value None. Numbered across all gateways."""
    out: List[Dict[str, Any]] = []
    for gw in order:
        charge, temp = _of_kind(by_gw[gw], "battery_charge"), _of_kind(by_gw[gw], "battery_temp")
        for c, t in itertools.zip_longest(charge, temp):
            out.append(_battery(len(out) + 1, gw, _site_label(gw, gateways.get(gw)), c, t))
    return out


def _energy_block(rows: List[Row], order: List[str], by_gw: Dict[str, List[Row]],
                  gateways: Dict[str, Site]) -> Dict[str, Any]:
    """The energy part of the overview: totals over all energy sensors, voltage, frequency, batteries.
    Capacity and load scale come from the NUMBER of sensors (silent ones too); values from the live ones."""
    n_power, n_load = _count(rows, "power"), _count(rows, "consumption")
    return {"sites": _sites_with(ENERGY_KINDS, order, by_gw, gateways),
            "generation_kw": _total(_live(rows, "power")),
            "capacity_kw": POWER_CAPACITY_KW * n_power if n_power else None,
            "load_kw": _total(_live(rows, "consumption")),
            "load_scale_kw": LOAD_SCALE_KW * n_load if n_load else None,
            "voltage_v": _average(_live(rows, "voltage")), "voltage_normal": list(VOLTAGE_NORMAL),
            "frequency_hz": _average(_live(rows, "frequency"), FREQUENCY_DECIMALS),
            "frequency_normal": list(FREQUENCY_NORMAL),
            "batteries": _batteries(order, by_gw, gateways)}


def build_overview(rows: List[Row], gateways: Dict[str, Site]) -> Dict[str, Any]:
    """The "overview" block of the state, from the sensor rows and the site table (id -> site, see normalize_gateways).
    Averages are over the sensors that are not silent; totals are sums; a value is None when no such sensor is live."""
    order = _gateway_order(gateways, rows)
    by_gw = {gw: [r for r in rows if r["gateway"] == gw] for gw in order}
    return {"agriculture": _agriculture_block(order, by_gw, gateways),
            "energy": _energy_block(rows, order, by_gw, gateways)}


# ---------------------------------------------------------------- the reader

def _decimals(scale: int) -> int:
    """Decimals to show for values stored with this scale: scale 100 -> 2."""
    return len(str(scale - 1)) if scale > 1 else 0


class Reader:
    """The state of the page: every batch found on the chain, the node tip, Kupo's health. Thread safe (self.lock)."""

    def __init__(self, kupo: KupoClient, tip_source: DockerTip, gateways: Optional[Dict[str, Any]] = None,
                 final_depth: int = 60, window: int = 300, silent_after: float = 30,
                 limits: Optional[Dict[str, Tuple[float, float]]] = None, receipt_policy: Optional[str] = None,
                 clock: Callable[[], float] = time.time, log: Callable[[str], None] = default_log,
                 kupo_url: str = "", registry: Optional[Registry] = None, only_listed: bool = False,
                 wallets: Optional[Wallets] = None):
        self.kupo, self.tip_source = kupo, tip_source
        self.registry = registry                                # Registry or None
        self.wallets = wallets                                  # Wallets or None
        self.gateways = normalize_gateways(gateways)           # id -> site (both file formats are accepted)
        self.names = {g["address"]: n for n, g in self.gateways.items()}  # address -> id
        self.only_listed = only_listed          # True: only the gateways of the table appear in the state
        self.final_depth, self.window, self.silent_after = final_depth, window, silent_after
        self.limits = limits or dict(DEFAULT_LIMITS)
        self.receipt_policy, self.clock, self.log, self.kupo_url = receipt_policy, clock, log, kupo_url
        self.lock = threading.RLock()
        self.batches = {}          # txid -> record (insertion order = oldest first)
        self.foreign = {}          # txid -> slot of transactions that are not our batches
        self.skipped = set()       # txids with label 1000 that is not our layout
        self.logged_skip = False
        self.cursor = 0            # highest slot of a transaction seen
        self.first_poll_done = False
        self.arrival = {}          # (sensor, kind) -> server time of the last NEW reading
        self.tip, self.tip_time, self.tip_error = None, None, None
        self.block_rate = BlockRate()
        self.kupo_state = {"ok": False, "error": "not asked yet", "last_ok": None, "health": None}
        self.started = clock()
        self.rev = 0               # grows when the set of live batches changes
        self._cache = (None, None)

    # ----------------------------------------------------------- tip

    def poll_tip(self) -> bool:
        """Ask the node for its tip. Returns True on success; an error is kept for the page."""
        try:
            t = self.tip_source.get()
        except Exception as e:
            with self.lock:
                self.tip_error = str(e)
            return False
        with self.lock:
            self.tip, self.tip_time, self.tip_error = t, self.clock(), None
            self.block_rate.add(self.tip_time, t["block"])
            for rec in self.batches.values():       # batches found before the first tip was known
                if rec["block"] is None:
                    rec["block"] = self._estimated_block(rec["slot"])
            self._latch()
        return True

    def _first_seen_block(self, slot: int) -> Tuple[Optional[int], bool]:
        """(block, estimate) for a batch that has just been found."""
        fresh = (self.first_poll_done and self.tip_time is not None
                 and self.clock() - self.tip_time <= TIP_STALE_S)
        return first_seen_block(self.tip, fresh, slot)

    def _estimated_block(self, slot: int) -> Optional[int]:
        """Block number of a batch in `slot`, guessed from the tip and the blocks-per-slot ratio."""
        return estimated_block(self.tip, slot)

    def _depth(self, rec: Dict[str, Any]) -> Optional[int]:
        """Blocks on top of the batch (1 = in the tip block); None if rolled back or not known."""
        if rec["rolled_back"] or rec["block"] is None or self.tip is None:
            return None
        return max(self.tip["block"] - rec["block"] + 1, 1)

    def _latch(self):
        """Mark batches that reached final_depth as final (and keep them final)."""
        for rec in self.batches.values():
            if not rec["rolled_back"] and not rec["final"]:
                d = self._depth(rec)
                if d is not None and d >= self.final_depth:
                    rec["final"] = True

    # ----------------------------------------------------------- Kupo

    def _kupo_failed(self, e: Exception) -> None:
        with self.lock:
            if self.kupo_state["ok"] or self.kupo_state["error"] is None:
                self.log("indexer unreachable: %s" % e)
            self.kupo_state["ok"], self.kupo_state["error"] = False, str(e)

    def poll_once(self):
        """One round with Kupo. Returns True if Kupo answered. On a failure the old data stays."""
        try:
            health = self.kupo.health()
            after = max(self.cursor - self.window, 0)
            txs = self._group(self.kupo.matches(after))
            listed = set()
            for tx in txs:
                listed.add(tx["txid"])
                self._handle(tx)
            self._recheck(listed, health["checkpoint"])
        except Exception as e:      # network, HTTP, bad JSON: keep what we have
            self._kupo_failed(e)
            return False
        with self.lock:
            if txs:
                self.cursor = max(self.cursor, max(t["slot"] for t in txs))
            self.first_poll_done = True
            self.kupo_state = {"ok": True, "error": None, "last_ok": self.clock(), "health": health}
            self._latch()
        return True

    @staticmethod
    def _group(matches):
        """Raw Kupo matches -> one entry per transaction (oldest first): slot, txid, header hash, output #0."""
        order, by = [], {}
        for m in matches:
            key = (m["created_at"]["slot_no"], m["transaction_id"])
            if key not in by:
                by[key] = {"slot": key[0], "txid": key[1], "header": m["created_at"].get("header_hash"), "out0": None}
                order.append(by[key])
            if m.get("output_index") == 0:
                by[key]["out0"] = m
        return order

    def _receipts(self, out0: Optional[Dict[str, Any]]) -> Optional[int]:
        """Amount of the RECEIPT token in output #0 (None if there is none)."""
        if not out0:
            return None
        for asset, qty in (out0.get("value", {}).get("assets") or {}).items():
            policy, _, name = asset.partition(".")
            if name == RECEIPT_HEX and (not self.receipt_policy or policy == self.receipt_policy):
                return int(qty)
        return None

    def _handle(self, tx: Dict[str, Any]) -> None:
        """Take one transaction from the Kupo list: new batch, known batch (check for a rollback) or foreign."""
        slot, txid, header = tx["slot"], tx["txid"], tx["header"]
        with self.lock:
            rec = self.batches.get(txid)
            if rec is not None:
                if rec["final"]:
                    return
                if rec["rolled_back"] or rec["slot"] != slot or rec["header"] != header:
                    self._reincluded(rec, slot, header)
                return
            if self.foreign.get(txid) == slot:
                return
        obj, h, header2 = self.kupo.batch(slot, txid)       # outside the lock: network
        with self.lock:
            if obj is None:
                self.foreign[txid] = slot                     # no metadata under label 1000
                return
            if header2 and header and header2 != header:
                return                                        # the chain moved between the two questions; next poll
            try:
                parsed = parse_our_batch(obj)
            except (ValueError, KeyError, TypeError) as e:
                self.foreign[txid] = slot
                self.skipped.add(txid)
                if not self.logged_skip:
                    self.logged_skip = True
                    self.log("skipping a label-1000 transaction that is not our layout (%s...): %s; "
                             "later ones are only counted" % (txid[:12], e))
                return
            block, estimate = self._first_seen_block(slot)
            out0 = tx["out0"]
            now = self.clock()
            rec = {"txid": txid, "slot": slot, "header": header or header2, "hash": layout.batch_hash(layout.dump(obj)),
                   "declared": parsed["gateway"], "batch_no": parsed["batch_no"], "t0": parsed["t0"],
                   "readings": parsed["readings"], "signer": out0["address"] if out0 else None,
                   "receipts": self._receipts(out0), "block": block, "estimate": estimate,
                   "seen_at": now, "rolled_back": False, "final": False, "reorgs": 0,
                   "t_last": max((r["ts"] for r in parsed["readings"]), default=parsed["t0"])}
            self.batches[txid] = rec
            for key in {(r["sensor"], r["kind"]) for r in rec["readings"]}:
                self.arrival[key] = now
            self.rev += 1
            self._latch()

    def _reincluded(self, rec, slot, header):
        """The batch is on the chain again (or in another block) after a rollback: count the depth again."""
        was = "rolled back" if rec["rolled_back"] else "moved to another block"
        if slot != rec["slot"]:         # a new slot is recent: count the depth again. The same slot keeps its block.
            rec["block"], rec["estimate"] = self._first_seen_block(slot)
        rec.update({"slot": slot, "header": header, "rolled_back": False})
        rec["reorgs"] += 1
        self.rev += 1
        self.log("batch %s... was %s; it is in a block again" % (rec["txid"][:12], was))

    def _recheck(self, listed, checkpoint):
        """Ask again for the header hash of every batch that is not final and was not in the list just read."""
        with self.lock:
            todo = [r for r in self.batches.values()
                    if not r["final"] and not r["rolled_back"] and r["txid"] not in listed and r["slot"] <= checkpoint]
        for rec in todo:
            obj, _, header = self.kupo.batch(rec["slot"], rec["txid"])
            with self.lock:
                if rec["final"] or rec["rolled_back"]:
                    continue
                if obj is None:
                    rec["rolled_back"] = True
                    self.rev += 1
                    self.log("batch %s... (slot %d) is no longer on the chain: rolled back"
                             % (rec["txid"][:12], rec["slot"]))
                elif header and header != rec["header"]:
                    self._reincluded(rec, rec["slot"], header)

    # ----------------------------------------------------------- what the page shows

    def _signer_name(self, addr: Optional[str]) -> Optional[str]:
        """Name of the gateway that owns this wallet address (None if unknown)."""
        return self.names.get(addr) if addr else None

    def _warnings(self, rec: Dict[str, Any]) -> List[str]:
        """Texts for the page when the signer is unknown or differs from the gateway id inside the batch."""
        w = []
        name = self._signer_name(rec["signer"])
        if rec["signer"] is None:
            w.append("signer unknown (no output #0 found)")
        elif name is None:
            w.append("unknown signer")
        elif name != rec["declared"]:
            w.append("identity mismatch: metadata says %s, signer is %s" % (rec["declared"], name))
        return w

    def _listed(self, rec: Dict[str, Any]) -> bool:
        """False for a batch that must not appear anywhere: only_listed is on and its signer is not in the table."""
        return not self.only_listed or self._signer_name(rec["signer"]) is not None

    def _sensor_table(self):
        """Per (sensor, kind): all points of the live batches, oldest first. Rebuilt only when the batches change.
        Also the gateway and the signer address of the newest batch that carries the sensor."""
        if self._cache[0] == self.rev:
            return self._cache[1]
        table = {}
        for rec in self.batches.values():
            if rec["rolled_back"] or not self._listed(rec):
                continue
            for r in rec["readings"]:
                s = table.setdefault((r["sensor"], r["kind"]), {"scale": r["scale"], "points": {}})
                s["scale"] = r["scale"]
                s["gateway"] = self._signer_name(rec["signer"]) or rec["declared"]   # the newest batch wins
                s["signer"] = rec["signer"]
                s["points"][(r["ts"], r["seq"], r["value"])] = 1
        for s in table.values():
            s["points"] = sorted(s["points"])
        self._cache = (self.rev, table)
        return table

    def _in_range(self, kind: str, value: float) -> bool:
        lo, hi = self.limits.get(kind, (-1e18, 1e18))
        return lo <= value <= hi

    def _batch_status(self, rec: Dict[str, Any]) -> str:
        """Text shown on the page: "rolled back", "final" or "in a block"."""
        if rec["rolled_back"]:
            return "rolled back"
        if rec["final"]:
            return "final"
        return "in a block"

    def _batch_row(self, rec: Dict[str, Any], depth: Optional[int], now: float) -> Dict[str, Any]:
        """One batch as the page shows it (field names are the contract with page.html)."""
        return {
            "txid": rec["txid"], "slot": rec["slot"], "header": rec["header"], "hash": rec["hash"],
            "declared": rec["declared"], "batch_no": rec["batch_no"], "signer": rec["signer"],
            "signer_name": self._signer_name(rec["signer"]), "receipts": rec["receipts"],
            "readings": len(rec["readings"]), "block": rec["block"], "depth": depth,
            "progress": None if depth is None else min(depth / float(self.final_depth), 1.0),
            "status": self._batch_status(rec), "estimate": rec["estimate"], "reorgs": rec["reorgs"],
            "seen_age": round(now - rec["seen_at"], 1), "warnings": self._warnings(rec)}

    def state(self, max_batches: int = 100, max_points: int = 200,
              expected_silent: Collection[str] = ()) -> Dict[str, Any]:
        """Everything the page shows, as plain data: the answer of /api/state.
        max_batches = newest batches listed, max_points = newest points per sensor, expected_silent = ids of gateways
        that are without data on purpose (a button of the page): that is not listed as a problem of theirs."""
        with self.lock:
            now = self.clock()
            tip = dict(self.tip) if self.tip else None
            if tip:
                tip["age"] = round(now - self.tip_time, 1)
            batches = []
            counts = {"batches": 0, "final": 0, "rolled_back": 0, "estimate": 0, "readings": 0,
                      "final_readings": 0}
            per_gw = {}                 # signer address -> totals over its batches
            for rec in reversed(list(self.batches.values())):          # newest first
                if not self._listed(rec):
                    continue
                counts["batches"] += 1
                if rec["rolled_back"]:
                    counts["rolled_back"] += 1
                else:
                    counts["readings"] += len(rec["readings"])
                    counts["final"] += 1 if rec["final"] else 0
                    counts["final_readings"] += len(rec["readings"]) if rec["final"] else 0
                    counts["estimate"] += 1 if rec["estimate"] else 0
                    g = per_gw.setdefault(rec["signer"], {"batches": 0, "readings": 0, "last_seen": 0,
                                                          "last_slot": 0, "receipts": None})
                    g["batches"] += 1
                    g["readings"] += len(rec["readings"])
                    if rec["seen_at"] >= g["last_seen"]:
                        g["last_seen"] = rec["seen_at"]
                    if rec["slot"] >= g["last_slot"]:
                        g["last_slot"] = rec["slot"]
                        g["receipts"] = rec["receipts"]
                if len(batches) < max_batches:
                    batches.append(self._batch_row(rec, self._depth(rec), now))
            sensors, sensors_of = self._sensor_rows(now, max_points)
            gws = self._gateway_rows(per_gw, sensors_of, now, expected_silent)
            ks = dict(self.kupo_state)
            ks["url"] = self.kupo_url
            ks["last_ok_age"] = None if ks["last_ok"] is None else round(now - ks["last_ok"], 1)
            del ks["last_ok"]
            registry = (self.registry.info() if self.registry
                        else {"known": False, "size": None, "error": "not configured", "age": None})
            counts = dict(counts, skipped_foreign=len(self.skipped),
                          other_transactions=len(self.foreign) - len(self.skipped), sensors=len(sensors))
            return {"server_time": now, "started": self.started, "tip": tip, "tip_error": self.tip_error,
                    "kupo": ks, "final_depth": self.final_depth, "silent_after": self.silent_after,
                    "seconds_per_block": self.block_rate.seconds_per_block(now),
                    "limits": {k: list(v) for k, v in self.limits.items()},
                    "counts": counts, "registry": registry,
                    "gateways": gws, "batches": batches, "sensors": sensors,
                    "only_listed": self.only_listed, "history": self._history(now),
                    "overview": build_overview(sensors, self.gateways)}

    def _sensor_rows(self, now: float, max_points: int) -> Tuple[List[Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]:
        """All sensor rows, and the same rows grouped by the wallet address of their gateway: (rows, {address: rows})."""
        rows: List[Dict[str, Any]] = []
        rows_of: Dict[str, List[Dict[str, Any]]] = {}
        for (sensor, kind), s in sorted(self._sensor_table().items()):
            row = self._sensor_row(sensor, kind, s, now, max_points)
            rows.append(row)
            rows_of.setdefault(s["signer"], []).append(row)
        return rows, rows_of

    def _gateway_rows(self, per_gw: Dict[str, Dict[str, Any]], sensors_of: Dict[str, List[Dict[str, Any]]],
                      now: float, expected_silent: Collection[str] = ()) -> List[Dict[str, Any]]:
        """One row per gateway: the gateways of the file first (file order), then signers that are not in the file.
        per_gw = totals per signer address (entries are taken out of it as they are used)."""
        rows = []
        for name, site in self.gateways.items():
            addr = site["address"]
            rows.append(self._gateway_row(name, addr, per_gw.pop(addr, None), now, sensors_of.get(addr, []),
                                          name in expected_silent))
        for addr, totals in per_gw.items():
            rows.append(self._gateway_row(None, addr, totals, now, sensors_of.get(addr, [])))
        return rows

    def _gateway_row(self, name: Optional[str], addr: str, g: Optional[Dict[str, Any]], now: float,
                     sensors: List[Dict[str, Any]], quiet: bool = False) -> Dict[str, Any]:
        """One gateway as the page shows it; g = its totals (None if it has sent no batch), sensors = the sensor
        rows of this gateway. "name" is the gateway id; "site", "region" and "sector" come from the site file;
        "wallet" is the wallet_report of its address (None when it is not known)."""
        site = self.gateways.get(name) or {}
        row = {"name": name, "address": addr, "batches": g["batches"] if g else 0,
               "readings": g["readings"] if g else 0,
               "last_batch_age": round(now - g["last_seen"], 1) if g else None,
               "last_slot": g["last_slot"] if g else None, "receipts": g["receipts"] if g else None,
               "approved": self.registry.approved(addr) if self.registry else None,
               "site": site.get("name"), "region": site.get("region"), "sector": site.get("sector"),
               "sensors": len(sensors), "sensors_live": sum(1 for s in sensors if not s["silent"]),
               "wallet": self.wallets.info(addr) if self.wallets else None}
        row["issues"] = self._gateway_issues(row, sensors, quiet)
        row["status"] = self._gateway_status(row)
        return row

    def _gateway_issues(self, row: Dict[str, Any], sensors: List[Dict[str, Any]], quiet: bool = False) -> List[str]:
        """Short plain-English texts, one per problem of a gateway, most important first: an empty wallet (a wallet
        that is only low is no problem yet: the page shows it from row["wallet"]), not on the approved list, no new
        batch for a long time, a silent sensor, a latest value out of range. quiet = the gateway is without data on
        purpose: the two "no data" problems are left out."""
        issues = []
        wallet = row.get("wallet")
        if wallet and wallet["state"] == "empty":
            issues.append(wallet["text"])
        if row["approved"] is False:
            issues.append("not on the approved list")
        age = row["last_batch_age"]
        if not quiet and age is not None and age > SILENT_BATCH_FACTOR * self.silent_after:
            issues.append("no new batch for %d s" % age)
        for s in sensors:
            if s["silent"] and not quiet:
                issues.append("%s (%s) sends no data for %d s" % (s["sensor"], s["kind"], s["seen_age"]))
        for s in sensors:
            if s["out_of_range"]:
                issues.append("%s (%s) out of range: %s %s" % (s["sensor"], s["kind"], s["text"], s["unit"]))
        return issues

    @staticmethod
    def _gateway_status(row: Dict[str, Any]) -> str:
        """"issue" when there is any issue, else "waiting" while it has sent no batch, else "active"."""
        if row["issues"]:
            return "issue"
        return "waiting" if row["batches"] == 0 else "active"

    # ----------------------------------------------------------- readings per minute

    def _sector_of(self, signer: Optional[str]) -> str:
        """Sector of the gateway that owns this wallet address; HISTORY_OTHER when there is none."""
        site = self.gateways.get(self._signer_name(signer)) or {}
        return site.get("sector") or HISTORY_OTHER

    def _history(self, now: float) -> Dict[str, Any]:
        """The readings on the chain per whole minute, for the last HISTORY_MINUTES minutes before the current one,
        oldest first, minutes without readings included. A reading counts in the minute of its own timestamp (not
        of the time it was seen), so a restart of the server gives the same picture. Batches that were rolled back
        (and, with only_listed, batches of unknown gateways) do not count. Every row has the same sector keys:
        the sectors of the gateway file in file order, plus "Other" when needed."""
        span = HISTORY_MINUTES * SECONDS_PER_MINUTE
        first = int(now // SECONDS_PER_MINUTE) * SECONDS_PER_MINUTE - span      # start of the oldest minute
        last = first + span                                                     # end of the newest minute
        tally = [collections.Counter() for _ in range(HISTORY_MINUTES)]         # per minute: sector -> readings
        for rec in self.batches.values():
            if rec["rolled_back"] or not self._listed(rec) or rec["t_last"] < first:
                continue
            sector = self._sector_of(rec["signer"])
            for r in rec["readings"]:
                if first <= r["ts"] < last:
                    tally[(r["ts"] - first) // SECONDS_PER_MINUTE][sector] += 1
        sectors = list(dict.fromkeys(s["sector"] for s in self.gateways.values() if s["sector"]))
        needs_other = not sectors or any(minute[HISTORY_OTHER] for minute in tally)
        if needs_other and HISTORY_OTHER not in sectors:
            sectors.append(HISTORY_OTHER)
        rows = [{"t": first + SECONDS_PER_MINUTE * i, "readings": sum(minute.values()),
                 "by_sector": {name: minute[name] for name in sectors}}
                for i, minute in enumerate(tally)]
        return {"minutes": HISTORY_MINUTES, "rows": rows}

    # ----------------------------------------------------------- single records and whole series

    def batch_hash(self, txid: str) -> Optional[str]:
        """The batch hash of a record this reader has found on the chain, or None."""
        with self.lock:
            rec = self.batches.get(txid)
            return rec["hash"] if rec else None

    def sequence_numbers(self, gateway: str) -> Dict[str, Set[int]]:
        """{sensor id: its sequence numbers on the chain} for the sensors whose newest batch was signed by this listed
        gateway; batches that were rolled back do not count."""
        address = (self.gateways.get(gateway) or {}).get("address")
        numbers: Dict[str, Set[int]] = {}
        with self.lock:
            for (sensor, _), s in self._sensor_table().items():
                if s["signer"] == address:
                    numbers.setdefault(sensor, set()).update(point[1] for point in s["points"])
        return numbers

    def series(self, keys: List[Tuple[str, str]]) -> Tuple[List[Dict[str, Any]], Optional[int]]:
        """(series, newest) for the history graphs. series = for every (sensor, kind) of `keys` that is shown: sensor,
        kind, gateway, digits and ALL its points (time stamp, sequence number, value), oldest first.
        newest = time stamp of the newest reading of any sensor shown, None while there is none."""
        with self.lock:
            table = self._sensor_table()         # its point lists are replaced on a change, never altered
            newest = max((s["points"][-1][0] for s in table.values()), default=None)
            found = [(key, table[key]) for key in dict.fromkeys(keys) if key in table]
        out = []
        for (sensor, kind), s in found:
            scale = s["scale"]
            digits = _decimals(scale)
            points = [(ts, seq, round(raw / float(scale), digits)) for ts, seq, raw in s["points"]]
            out.append({"sensor": sensor, "kind": kind, "gateway": s.get("gateway"), "digits": digits,
                        "points": points})
        return out, newest

    def _sensor_row(self, sensor: str, kind: str, s: Dict[str, Any], now: float,
                    max_points: int) -> Dict[str, Any]:
        """One sensor as the page shows it. Points are [ts, value, out-of-range flag 0/1, seq]."""
        pts = s["points"]
        scale = s["scale"]
        digits = _decimals(scale)
        ts, seq, raw = pts[-1]
        value = raw / float(scale)
        recent = [[p[0], round(p[2] / float(scale), digits),
                   0 if self._in_range(kind, p[2] / float(scale)) else 1, p[1]]
                  for p in pts[-max_points:]]
        out_count = sum(1 for p in pts if not self._in_range(kind, p[2] / float(scale)))
        arrived = self.arrival.get((sensor, kind), self.started)
        since = now - arrived
        return {"sensor": sensor, "kind": kind, "gateway": s.get("gateway"), "unit": UNITS.get(kind, ""),
                "scale": scale, "latest": round(value, digits), "text": "%.*f" % (digits, value),
                "last_ts": ts, "count": len(pts),
                "out_of_range": not self._in_range(kind, value), "out_of_range_count": out_count,
                "seen_age": round(since, 1), "silent": since > self.silent_after,
                "age_sensor_clock": round(now - ts, 1), "silent_sensor_clock": now - ts > self.silent_after,
                "points": recent}


# ---------------------------------------------------------------- threads

def run_loop(fn: Callable[[], Any], interval: float, stop: threading.Event) -> None:
    """Call fn() every `interval` seconds until the stop event is set (an error in fn never ends the loop)."""
    while not stop.is_set():
        started = time.time()
        try:
            fn()
        except Exception as e:      # should not happen; keep going
            default_log("reader error: %r" % (e,))
        stop.wait(max(interval - (time.time() - started), MIN_LOOP_SLEEP_S))
