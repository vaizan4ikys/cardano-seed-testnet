"""The two sides of "Check a record" on the Trust view (GET /api/check?txid=...).

  copy    the batch file the gateway wrote for this transaction, read from its outbox folder NOW. The gateway keeps
          every batch file after sending it, and writes the transaction id into <file>.tx next to it (gateway.py).
  chain   the same record read AGAIN from the blockchain through Kupo at the moment of the request (nothing is taken
          from the memory of the page server).

This module only reads the two sides. The page compares them (so that it can also compare a copy that was changed in
the browser). One side is never filled from the other: a side that cannot be read says why.

It reads only batch files inside the configured folders (server.py --copy-dir) and writes nothing.
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
from typing import Any, Dict, List, Optional, Sequence

import kupo_reader
import layout
import reader

TXID_RE = re.compile(r"[0-9a-f]{64}")     # a transaction id (and a batch hash): 64 lower case hex digits
MAX_COPY_BYTES = 256 * 1024     # a batch file is far smaller (a whole transaction has at most 16 kB)
MAX_TX_RECORD_BYTES = 4096      # a .tx file holds a few short fields

Side = Dict[str, Any]           # {"ok": True, "gateway", "batch_no", "readings", "sha256"} or {"ok": False, "error"}


def valid_txid(txid: Any) -> bool:
    """True for a text of exactly 64 lower case hex digits."""
    return isinstance(txid, str) and TXID_RE.fullmatch(txid) is not None


def copy_folders(patterns: Sequence[str]) -> List[str]:
    """The folders named by the patterns (each a folder, wildcards allowed), as real paths. Higher names come first:
    the run folders of sites.sh carry their start time, so the newest run is searched first."""
    found = set()
    for pattern in patterns:
        found.update(os.path.realpath(p) for p in glob.glob(pattern) if os.path.isdir(p))
    return sorted(found, reverse=True)


def _inside(path: str, folder: str) -> bool:
    """True if path is a regular file that really lies in this folder (a link that leads elsewhere does not)."""
    real = os.path.realpath(path)
    return os.path.dirname(real) == folder and os.path.isfile(real)


def _txid_in(tx_path: str) -> Optional[str]:
    """The transaction id written in a .tx file, or None when the file cannot be read."""
    try:
        with open(tx_path, "rb") as f:
            return json.loads(f.read(MAX_TX_RECORD_BYTES))["txid"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def find_copy(txid: str, folders: List[str], batch_hash: Optional[str] = None) -> Optional[str]:
    """Path of the batch file of this transaction, or None.

    First the gateway's own record: the .tx file that names this transaction id. A batch that has just been sent has
    no .tx file yet, so then the file whose NAME carries the batch hash of the record is taken (batch_hash)."""
    for folder in folders:
        for tx_path in glob.glob(os.path.join(glob.escape(folder), "batch-*.json.tx")):
            path = tx_path[:-len(".tx")]
            if _inside(tx_path, folder) and _txid_in(tx_path) == txid and _inside(path, folder):
                return path
    if batch_hash and TXID_RE.fullmatch(batch_hash):
        for folder in folders:
            for path in glob.glob(os.path.join(glob.escape(folder), "batch-*-%s.json" % batch_hash)):
                if _inside(path, folder):
                    return path
    return None


def _failed(why: str) -> Side:
    """A side that cannot be shown."""
    return {"ok": False, "error": why}


def _record(obj: Any, sha256: str) -> Side:
    """A side that was read: the header and the readings of a batch, each reading with its unit.
    Raises ValueError (or KeyError, TypeError, AttributeError) when obj is not our batch layout."""
    batch = reader.parse_our_batch(obj)
    readings = [dict(r, unit=reader.UNITS.get(r["kind"], "")) for r in batch["readings"]]
    return {"ok": True, "gateway": batch["gateway"], "batch_no": batch["batch_no"], "readings": readings,
            "sha256": sha256}


def read_copy(txid: str, patterns: Sequence[str], batch_hash: Optional[str] = None) -> Side:
    """The normal copy: the batch file as it is on disk now. "sha256" is the fingerprint of the bytes of that file."""
    if not patterns:
        return _failed("this page server was started without a folder for copies (option --copy-dir)")
    path = find_copy(txid, copy_folders(patterns), batch_hash)
    if path is None:
        return _failed("no gateway on this machine has a copy of this record")
    name = "%s/%s" % (os.path.basename(os.path.dirname(path)), os.path.basename(path))
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_COPY_BYTES + 1)
        if len(data) > MAX_COPY_BYTES:
            return _failed("the copy file %s is far too large to be a record" % name)
        side = _record(json.loads(data), hashlib.sha256(data).hexdigest())
    except OSError as e:
        return _failed("the copy file %s cannot be read: %s" % (name, e.strerror or e))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return _failed("the copy file %s is damaged: it does not hold a record any more" % name)
    side["file"] = name
    return side


def read_chain(txid: str, kupo: kupo_reader.Kupo) -> Side:
    """The record as the blockchain has it now. "sha256" is the fingerprint of the data rebuilt from the chain."""
    try:
        found = kupo.find_transaction(txid)
        if found is None:
            return _failed("the blockchain has no transaction with this id (it may have been rolled back)")
        obj, sha256, _ = kupo.batch(found[0], txid)
        if obj is None:
            return _failed("this transaction carries no sensor record")
        return _record(obj, sha256)
    except (ValueError, KeyError, TypeError, AttributeError):
        return _failed("the answer from the blockchain indexer is not a sensor record")
    except Exception as e:      # network and HTTP errors of any kind
        return _failed("the blockchain indexer cannot be reached: %s" % e)


def check_record(txid: str, patterns: Sequence[str], kupo: kupo_reader.Kupo,
                 batch_hash: Optional[str] = None) -> Dict[str, Any]:
    """The answer of /api/check: both sides of one record, each read now and each on its own.
    batch_hash (optional) only helps to find the file of a batch that has no .tx file yet (see find_copy).
    Raises ValueError for a bad transaction id."""
    if not valid_txid(txid):
        raise ValueError("txid must be 64 hex digits")
    if batch_hash is not None and not TXID_RE.fullmatch(batch_hash):
        batch_hash = None
    return {"txid": txid, "copy": read_copy(txid, patterns, batch_hash), "chain": read_chain(txid, kupo)}
