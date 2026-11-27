"""The failure buttons of the page: stop the sensors of a site, or disconnect a site from the blockchain.

server.py (option --control-dir) writes and removes two flag files per site; the programs of the site look at them:

  <control dir>/<site id>.sensors-stopped   while it exists, sensor.py (--pause-file) makes no readings
  <control dir>/<site id>.offline           while it exists, gateway.py (--offline-file) sends nothing to the chain

After a disconnect the readings wait at the gateway. How many is read from the gateway's own files in its outbox
(buffer.jsonl and the batch files that are "pending"; server option --site-outbox), never estimated. After the
reconnect the same readings are followed until they are on the chain. "arrived" is said only when it was checked:
none of them waits at the gateway any more, and the chain has every sequence number of every sensor from the last one
that was there at the disconnect to the last one that waited.

What the server knows about a disconnect is kept in memory. A server that is restarted while a site is disconnected
looks at the files again; one that is restarted while the readings are on their way shows nothing about them.
Standard library only. Used by server.py.
"""
from __future__ import annotations

import glob
import json
import os
import threading
import time
from typing import Any, Callable, Dict, Iterable, Optional, Set, Tuple

import layout

SENSORS_FLAG = "%s.sensors-stopped"     # file name of the two flags (demo/sites.sh gives the same names to
OFFLINE_FLAG = "%s.offline"             # sensor.py and gateway.py)
# action of the page -> (flag file, True = write it, False = remove it)
ACTIONS = {"stop-sensors": (SENSORS_FLAG, True), "resume-sensors": (SENSORS_FLAG, False),
           "disconnect": (OFFLINE_FLAG, True), "reconnect": (OFFLINE_FLAG, False)}
JOURNAL = "buffer.jsonl"        # in an outbox: the readings that are not in a batch yet (gateway.JOURNAL)
RESUME_GRACE_S = 60             # after "resume sensors" a site may be without new data for this long
MISSING_AFTER_S = 180           # nothing waits at the gateway, but readings are not on the chain after this long:
                                # say so (a resend after a replaced block takes about 90 s)
ARRIVED_SHOWN_S = 120           # "all readings arrived" stays on the page this long
RESTART_JUMP = 1000             # this far above the last number on the chain = a restarted sensor, not a gap

Key = Tuple[str, int]                           # one reading: (sensor id, sequence number)
Chain = Callable[[str], Dict[str, Set[int]]]    # site id -> {sensor id: sequence numbers on the chain}


class GatewayFiles:
    """Reads the readings that a gateway holds from the files in its outbox. Changes nothing."""

    def __init__(self, outbox: str):
        self.outbox = outbox
        self.done: Set[str] = set()         # batch files whose status cannot change any more (not read again)
        self.read: Dict[str, Set[Key]] = {}     # batch file -> its readings (a batch file never changes)

    def waiting(self) -> Optional[Set[Key]]:
        """The readings that are not sent yet: those of buffer.jsonl and of the "pending" batch files. None when
        there is no outbox. The buffer is read first: a reading only moves from it into a batch file, so none is
        missed while the gateway writes (it may be seen in both places, and counts once)."""
        if not os.path.isdir(self.outbox):
            return None
        keys = self._buffered()
        for path in glob.glob(os.path.join(self.outbox, "batch-*.json")):
            if path in self.done:
                continue
            word = self._status(path)
            if word == "pending":
                keys |= self._batch(path)
            elif word in ("final", "sent"):
                self.done.add(path)
                self.read.pop(path, None)
        return keys

    def refused(self) -> Set[Key]:
        """The readings of the batches in dead/: the contract refused them, they will not reach the chain."""
        keys: Set[Key] = set()
        for path in glob.glob(os.path.join(self.outbox, "dead", "batch-*.json")):
            keys |= self._batch(path)
        return keys

    @staticmethod
    def _status(path: str) -> str:
        """First word of the status file of a batch; "pending" when there is none yet."""
        try:
            with open(path + ".status") as f:
                words = f.read().split()
        except OSError:
            return "pending"
        return words[0] if words else "pending"

    def _batch(self, path: str) -> Set[Key]:
        """The readings of a batch file; empty when it cannot be read (moved away this moment, or damaged)."""
        if path not in self.read:
            try:
                with open(path, "rb") as f:
                    obj = json.loads(f.read())
                self.read[path] = {(r["sensor"], r["seq"]) for r in layout.decode_batch(obj)}
            except (OSError, ValueError, KeyError, TypeError):
                return set()
        return self.read[path]

    def _buffered(self) -> Set[Key]:
        """The readings of buffer.jsonl; a line that is being written is left out."""
        try:
            with open(os.path.join(self.outbox, JOURNAL)) as f:
                lines = f.read().splitlines()
        except OSError:
            return set()
        keys: Set[Key] = set()
        for line in lines:
            try:
                r = json.loads(line)
                keys.add((r["sensor_id"], r["seq"]))
            except (ValueError, KeyError, TypeError):
                continue
        return keys


def count_missing(held: Set[Key], before: Dict[str, int], chain: Dict[str, Set[int]]) -> int:
    """How many readings are not on the chain. For every sensor of `held`, every sequence number up to the last held
    one must be there, from the first held one, or from the one after before[sensor] (the last number on the chain at
    the disconnect) when that is lower: so a reading that never reached the gateway is counted too."""
    numbers: Dict[str, Set[int]] = {}
    for sensor, seq in held:
        numbers.setdefault(sensor, set()).add(seq)
    missing = 0
    for sensor, held_numbers in numbers.items():
        low, high = min(held_numbers), max(held_numbers)
        last = before.get(sensor)
        if last is not None and 0 < low - last <= RESTART_JUMP:
            low = last + 1
        present = sum(1 for n in chain.get(sensor, ()) if low <= n <= high)
        missing += high - low + 1 - present
    return missing


def is_quiet(report: Dict[str, Any]) -> bool:
    """True when a site may be without new data because of a button (report = Controls.report): stopped,
    disconnected, just resumed, or catching up after a reconnect. That is not a problem of the site."""
    catching_up = report["backlog"] is not None and report["backlog"]["state"] in ("sending", "checking")
    return report["sensors_stopped"] or report["offline"] or report["resuming"] or catching_up


class Outage:
    """One disconnect of a site, from the click until its readings are on the chain."""

    def __init__(self, before: Dict[str, int]):
        self.before = before                    # sensor id -> last sequence number on the chain at the disconnect
        self.held: Set[Key] = set()             # every reading that was seen waiting while disconnected
        self.sent_since: Optional[float] = None     # since when none of them waits at the gateway
        self.arrived_since: Optional[float] = None  # since when all of them are on the chain
        self.told = False                       # the page was told the result ("arrived" or "missing"): the next
                                                # disconnect starts a new outage


class Controls:
    """The flag files of the control folder, and what happens to the readings after a disconnect.

    sites = the ids that may be controlled, outboxes = site id -> outbox folder of its gateway, chain = a function
    that gives the sequence numbers on the chain (reader.Reader.sequence_numbers). Safe to use from many threads."""

    def __init__(self, directory: str, sites: Iterable[str], outboxes: Dict[str, str], chain: Chain,
                 clock: Callable[[], float] = time.time):
        self.directory, self.sites, self.chain, self.clock = directory, set(sites), chain, clock
        self.files = {site: GatewayFiles(folder) for site, folder in outboxes.items()}
        self.outages: Dict[str, Outage] = {}
        self.resumed: Dict[str, float] = {}     # site id -> when its sensors were resumed
        self.lock = threading.RLock()

    def knows(self, site: Any) -> bool:
        """True for the id of a site that may be controlled."""
        return isinstance(site, str) and site in self.sites

    def apply(self, site: str, action: str) -> None:
        """Do one action of ACTIONS for a known site. Raises ValueError for anything else and OSError when the
        flag file cannot be written or removed."""
        if not self.knows(site):
            raise ValueError("unknown site")
        if not isinstance(action, str) or action not in ACTIONS:
            raise ValueError("unknown action")
        name, write = ACTIONS[action]
        with self.lock:
            if action == "disconnect":
                self._begin_outage(site)
            elif action == "reconnect":
                self.report(site)               # a last look at what waits, before the gateway may send again
            elif action == "resume-sensors" and self._flagged(site, SENSORS_FLAG):
                self.resumed[site] = self.clock()
            self._set_flag(os.path.join(self.directory, name % site), write)

    def report(self, site: str) -> Dict[str, Any]:
        """What the page shows of a site:
          sensors_stopped, offline   which flag files exist
          resuming                   the sensors were resumed less than RESUME_GRACE_S ago
          waiting                    while offline: readings that wait at the gateway (None = not known)
          backlog                    after the reconnect, else None: {"state", "total", "waiting", "missing",
                                     "refused"}; state = "sending" (some still wait at the gateway), "checking" (all
                                     sent, not all seen on the chain yet), "arrived" (all checked on the chain) or
                                     "missing" (some are not on the chain: refused, or not seen for a long time)"""
        with self.lock:
            offline = self._flagged(site, OFFLINE_FLAG)
            resumed = self.resumed.get(site)
            out = {"sensors_stopped": self._flagged(site, SENSORS_FLAG), "offline": offline,
                   "resuming": resumed is not None and self.clock() - resumed < RESUME_GRACE_S,
                   "waiting": None, "backlog": None}
            if offline:
                out["waiting"] = self._collect(site)
            elif site in self.outages:
                out["backlog"] = self._follow(site)
            return out

    def reports(self) -> Dict[str, Dict[str, Any]]:
        """{site id: its report} for every site."""
        return {site: self.report(site) for site in self.sites}

    # ------------------------------------------------------------- inside

    def _flagged(self, site: str, name: str) -> bool:
        return os.path.exists(os.path.join(self.directory, name % site))

    def _set_flag(self, path: str, write: bool) -> None:
        """Write a flag file (the time of the click is its content) or remove it."""
        if write:
            os.makedirs(self.directory, exist_ok=True)
            with open(path, "w") as f:
                f.write("%d\n" % self.clock())
        else:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass

    def _begin_outage(self, site: str) -> Outage:
        """The outage of a site that is disconnected now. One that is still catching up goes on (its readings stay
        followed); else a new one starts, with the newest sequence numbers on the chain."""
        outage = self.outages.get(site)
        if outage is None or outage.told:
            outage = Outage({sensor: max(numbers) for sensor, numbers in self.chain(site).items() if numbers})
            self.outages[site] = outage
        outage.sent_since = None
        return outage

    def _collect(self, site: str) -> Optional[int]:
        """While disconnected: add what waits at the gateway to the outage and return how many wait (None when the
        gateway's files cannot be read)."""
        outage = self.outages.get(site)
        if outage is None or outage.told:           # the flag was put there without a click on this server
            outage = self._begin_outage(site)
        files = self.files.get(site)
        waiting = files.waiting() if files else None
        if waiting is None:
            return None
        outage.held |= waiting
        outage.sent_since = None
        return len(waiting)

    def _follow(self, site: str) -> Optional[Dict[str, Any]]:
        """After the reconnect: where the readings that waited are now (the "backlog" of report). The outage is
        forgotten (None) when nothing waited, when the files cannot be read, and ARRIVED_SHOWN_S after all arrived."""
        outage, files, now = self.outages[site], self.files.get(site), self.clock()
        if outage.arrived_since is not None:
            if now - outage.arrived_since >= ARRIVED_SHOWN_S:
                del self.outages[site]
                return None
            return self._backlog("arrived", outage)
        waiting = files.waiting() if files else None
        if waiting is None or not outage.held:
            del self.outages[site]
            return None
        still = len(outage.held & waiting)
        if still:
            outage.sent_since = None
            return self._backlog("sending", outage, waiting=still)
        if outage.sent_since is None:
            outage.sent_since = now
        missing = count_missing(outage.held, outage.before, self.chain(site))
        if not missing:
            outage.arrived_since, outage.told = now, True
            return self._backlog("arrived", outage)
        refused = len(outage.held & files.refused())
        outage.told = refused > 0 or now - outage.sent_since >= MISSING_AFTER_S
        return self._backlog("missing" if outage.told else "checking", outage, missing=missing, refused=refused)

    @staticmethod
    def _backlog(state: str, outage: Outage, waiting: int = 0, missing: int = 0, refused: int = 0) -> Dict[str, Any]:
        return {"state": state, "total": len(outage.held), "waiting": waiting, "missing": missing, "refused": refused}
