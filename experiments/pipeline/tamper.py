"""The "Change one value in the copy" button of the Check panel, made real: it changes the gateway's saved copy of a
record on its disk, so that Check really finds a difference to the blockchain. The blockchain is never touched.

What it does, in this order, for one record (transaction id):
  1. finds the gateway's batch file for it (record_check.find_copy, only inside the --copy-dir folders),
  2. refuses unless the record is on the blockchain, the file is still the original (its bytes are what the chain has)
     and the gateway has finished with the batch (status "settling", "final" or "sent", never "pending": a pending batch
     is sent again from this file, and the gateway would refuse a changed file because of its hash),
  3. saves the original in the side folder (--tamper-dir): <txid>.orig (the bytes) and <txid>.json (where it belongs),
  4. changes one value in the file (the middle reading, 5 units higher, same compact layout as the gateway writes).
"Restore" puts the saved bytes back, byte for byte, and removes the saved copy; for a record that is not changed it does
nothing. The saved copies are on disk, so Restore also works after a restart of the server. The server restores every
changed file when it starts and when it stops, and "Restore all" does it on request.

The side folder must not be inside a folder that the gateway or Check scans (server.py checks this at start): a saved
original there would look like a second batch. Used by server.py (option --tamper-dir). Standard library only.
"""
from __future__ import annotations

import glob
import json
import os
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence

import layout
import record_check

SAFE_STATUSES = ("settling", "final", "sent")   # gateway.py: the batch was submitted, its file is not read to send it again
EDIT_STEP = 5                                   # the changed value is this many units higher (as the page showed before)
TMP_SUFFIX = ".tamper-tmp"                      # does not match the gateway's "batch-*.json"


class Refused(Exception):
    """The change or the restore is not allowed; the text says why in plain words."""


def write_atomic(path: str, data: bytes) -> None:
    """Write a file so that a crash leaves either the old or the new bytes."""
    tmp = path + TMP_SUFFIX
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_bytes(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def gateway_status(path: str) -> str:
    """First word of the status file of a batch ("pending" when there is none), as gateway.py reads it."""
    try:
        with open(path + ".status") as f:
            return (f.read().split() or ["pending"])[0]
    except OSError:
        return "pending"


def with_one_value_higher(data: bytes, step: int = EDIT_STEP) -> bytes:
    """The bytes of a batch file in which the value of the middle reading is `step` units higher (a unit is
    `scale` steps of the stored integer). Raises Refused when the file holds no reading or the value would not fit."""
    obj = json.loads(data)
    readings = []                                  # (scale, [dt, value, seq]) of every reading, in file order
    for _sensor, _kind, scale, rows in obj[str(layout.LABEL)][4]:
        readings += [(scale, row) for row in rows]
    if not readings:
        raise Refused("this record has no reading to change")
    scale, reading = readings[len(readings) // 2]
    reading[1] += step * scale
    low, high = layout.LIMITS["value"]
    if not low <= reading[1] <= high:
        raise Refused("the changed value would be out of range")
    return layout.dump(obj)


class Tamper:
    """Changes and restores gateway copies. patterns = the --copy-dir patterns, kupo = as for record_check,
    batch_hash = txid -> the batch hash the page server knows for it (or None)."""

    def __init__(self, folder: str, patterns: Sequence[str], kupo: Any, batch_hash: Callable[[str], Optional[str]],
                 log: Callable[[str], None] = print):
        self.folder, self.patterns, self.kupo, self.batch_hash, self.log = folder, list(patterns), kupo, batch_hash, log
        self.lock = threading.Lock()
        os.makedirs(folder, exist_ok=True)

    # ---- the saved originals
    def _orig(self, txid: str) -> str:
        return os.path.join(self.folder, txid + ".orig")

    def _meta(self, txid: str) -> str:
        return os.path.join(self.folder, txid + ".json")

    def changed(self) -> List[str]:
        """The transaction ids whose copy is changed now (the saved originals that exist), sorted."""
        found = (os.path.basename(p)[:-len(".json")] for p in glob.glob(os.path.join(self.folder, "*.json")))
        return sorted(t for t in found if record_check.valid_txid(t))

    # ---- change
    def change(self, txid: str) -> None:
        """Change one value in the gateway's copy of this record. Raises ValueError for a bad id and Refused."""
        if not record_check.valid_txid(txid):
            raise ValueError("txid must be 64 hex digits")
        with self.lock:
            if os.path.exists(self._meta(txid)):
                raise Refused("the copy of this record is changed already: restore it first")
            path = record_check.find_copy(txid, record_check.copy_folders(self.patterns), self.batch_hash(txid))
            if path is None:
                raise Refused("no gateway on this machine has a copy of this record")
            original = read_bytes(path)
            self._check_allowed(txid, path, original)
            changed = with_one_value_higher(original)
            write_atomic(self._orig(txid), original)           # first the original is safe ...
            write_atomic(self._meta(txid), json.dumps({"txid": txid, "path": path,
                                                       "sha256": layout.batch_hash(original)}).encode())
            try:
                write_atomic(path, changed)                    # ... then the copy is changed
            except OSError:
                self._forget(txid)
                raise
            self.log("tamper: changed one value in %s (original saved)" % path)

    def _check_allowed(self, txid: str, path: str, original: bytes) -> None:
        """Refuse unless the record is on the chain, the file is the original of it, and the gateway is done with it."""
        answer = record_check.check_record(txid, self.patterns, self.kupo, self.batch_hash(txid))
        if not answer["chain"]["ok"]:
            raise Refused("this record is not on the blockchain (%s)" % answer["chain"]["error"])
        if answer["chain"]["sha256"] != layout.batch_hash(original):
            raise Refused("the copy is not the original of the record on the blockchain (it differs already)")
        word = gateway_status(path)
        if word not in SAFE_STATUSES:
            raise Refused("the gateway has not finished with this batch (status %s): it may send it again" % word)

    # ---- restore
    def restore(self, txid: str) -> bool:
        """Put the original back, byte for byte. Does nothing (False) when the copy of this record is not changed."""
        if not record_check.valid_txid(txid):
            raise ValueError("txid must be 64 hex digits")
        with self.lock:
            return self._restore(txid)

    def restore_all(self) -> int:
        """Restore every changed copy; returns how many were restored. One that cannot be restored is logged and kept."""
        restored = 0
        with self.lock:
            for txid in self.changed():
                try:
                    restored += self._restore(txid)
                except (Refused, OSError, ValueError, KeyError) as err:
                    self.log("tamper: %s not restored: %s" % (txid, err))
        return restored

    def _restore(self, txid: str) -> bool:
        if not os.path.exists(self._meta(txid)):
            return False
        with open(self._meta(txid)) as f:
            meta = json.load(f)
        original = read_bytes(self._orig(txid))
        if layout.batch_hash(original) != meta["sha256"]:
            raise Refused("the saved original of this record is damaged: it is kept, and the file is not touched")
        path = meta["path"]
        if os.path.isdir(os.path.dirname(path)):          # (a folder that is gone has nothing to restore)
            if os.path.dirname(path) not in record_check.copy_folders(self.patterns) \
                    or not os.path.basename(path).startswith("batch-") or not path.endswith(".json"):
                raise Refused("the saved original belongs to a file outside the copy folders: it is kept")
            if not os.path.exists(path) or read_bytes(path) != original:
                write_atomic(path, original)
            self.log("tamper: restored %s" % path)
        self._forget(txid)
        return True

    def _forget(self, txid: str) -> None:
        """Delete the saved original (the meta file first: without it the .orig is only a leftover)."""
        for path in (self._meta(txid), self._orig(txid)):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
