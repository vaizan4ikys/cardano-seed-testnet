"""The "Refill balances" button of the page: fill up the gateway wallets that run low.

It does what `./experiments/demo/sites.sh topup` does (wallets with less than 3,500 ADA are filled up to 5,000 ADA), but
from the machine where the server runs. sites.sh runs `p1-topup.sh` inside pool 1's container with `docker exec`; the
server does the same, so the genesis key (utxo1) stays in the container and never reaches the server or the page.
The script is already in the container: `sites.sh setup` and `sites.sh topup` copy it to /tmp/p0-scripts.

Only one refill runs at a time (the script also takes a lock of its own). The server reads the balance of every wallet
from Kupo before and after the script, and the page shows the difference. Kupo is a little behind the node, so after
the script the balances are read again until the filled wallets show their new money (or for at most KUPO_WAIT_S).

Used by server.py (option --refill, POST /api/refill, the "refill" part of /api/state). Standard library only.
"""
from __future__ import annotations

import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

TOPUP_SCRIPT = "/tmp/p0-scripts/p1-topup.sh"   # where sites.sh copies it inside the container (SCRIPTS_IN_CTR there)
TOPUP_TIMEOUT_S = 300          # one refill: a transaction, its block, and one more block on top
TOPUP_BELOW_ADA = 3500         # p1-topup.sh: a wallet with less than this is filled up ...
TOPUP_TO_ADA = 5000            # ... to about this
KUPO_WAIT_S = 30               # after the script: how long to wait for Kupo to show the new money
KUPO_POLL_S = 3                # ... and how often to look
LINES_KEPT = 3                 # lines of the script's output kept for an error message
SCRIPT_MISSING = 127           # exit code of `bash` for a file that does not exist

Runner = Callable[[], Tuple[int, str]]               # runs the script: (exit code, its output)
Balances = Callable[[], Dict[str, Optional[float]]]  # reads the wallets: address -> ADA left for paying (None = unreadable)


def docker_runner(find_container: Callable[[], str], magic: int, work_dir: str,
                  timeout: float = TOPUP_TIMEOUT_S) -> Runner:
    """A runner that starts p1-topup.sh in pool 1's container, as sites.sh does (work_dir = P0_DIR, the folder with the keys)."""
    def run() -> Tuple[int, str]:
        command = ["docker", "exec", "-e", "P0_DIR=" + work_dir, find_container(), "bash", TOPUP_SCRIPT, str(magic)]
        try:
            done = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return 124, "the script did not finish within %d minutes" % (timeout // 60)
        return done.returncode, (done.stdout + done.stderr).strip()
    return run


def ada_text(ada: float) -> str:
    """1203.4 -> "1,203" (whole ADA are enough on the page)."""
    return "{:,.0f}".format(ada)


class Refill:
    """One refill at a time, run in a thread of its own; status() says what is going on and how it ended."""

    def __init__(self, runner: Runner, read_balances: Balances, labels: Dict[str, str],
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
                 log: Callable[[str], None] = print):
        """labels = wallet address -> the name of its site (the wallets that the page lists)."""
        self.runner, self.read_balances, self.labels = runner, read_balances, labels
        self.clock, self.sleep, self.log = clock, sleep, log
        self._lock = threading.Lock()
        self._status: Dict[str, Any] = {"state": "idle", "message": "", "lines": [], "finished": None}
        self.thread: Optional[threading.Thread] = None

    def status(self) -> Dict[str, Any]:
        """{"state": "idle" | "running" | "done" | "unneeded" | "failed", "message": one sentence, "lines": one text per wallet,
        "finished": the time it ended (None before)}."""
        with self._lock:
            return dict(self._status)

    def start(self) -> Dict[str, Any]:
        """Begin a refill, unless one is running already. Returns the status in both cases."""
        with self._lock:
            if self._status["state"] != "running":
                self._status = {"state": "running", "message": "Refilling: the wallets are read, then filled up. "
                                "This takes about a minute.", "lines": [], "finished": None}
                self.thread = threading.Thread(target=self._work, daemon=True)
                self.thread.start()
            return dict(self._status)

    def _finish(self, state: str, message: str, lines: List[str]) -> None:
        with self._lock:
            self._status = {"state": state, "message": message, "lines": lines, "finished": self.clock()}

    def _work(self) -> None:
        try:
            before = self.read_balances()
            code, output = self.runner()
            tail = " / ".join(output.splitlines()[-LINES_KEPT:])
            self.log("refill: exit code %d: %s" % (code, tail))
            wanted = {a for a, ada in before.items() if ada is not None and ada < TOPUP_BELOW_ADA} if code == 0 else set()
            after = self._balances_after(before, wanted)
            lines = self.wallet_lines(before, after)
            if code != 0:
                self._finish("failed", "The refill did not work: " + self.reason(code, output), lines)
            elif "TOPUP not needed" in output:
                self._finish("unneeded", "All wallets are full, nothing to do.", lines)
            else:
                self._finish("done", "Refill done.", lines)
        except Exception as err:        # a refill must always end in "done" or "failed", never stay "running"
            self.log("refill failed: %s" % err)
            self._finish("failed", "The refill did not work: %s" % err, [])

    @staticmethod
    def reason(code: int, output: str) -> str:
        """The failure in words for the page: the last line of the script's output."""
        if code == SCRIPT_MISSING:
            return ("the top-up script is not in the container yet. Run ./experiments/demo/sites.sh topup once "
                    "(it copies the script), then try again.")
        last = output.splitlines()[-1] if output.strip() else "exit code %d" % code
        return last[:300]

    def _balances_after(self, before: Dict[str, Optional[float]], filled: Set[str]) -> Dict[str, Optional[float]]:
        """The balances after the script. The wallets in `filled` were low, so they must show more money: Kupo is
        asked again until they do, for at most KUPO_WAIT_S."""
        deadline = self.clock() + KUPO_WAIT_S
        after = self.read_balances()
        while self.clock() < deadline and any(not self._grew(before, after, a) for a in filled):
            self.sleep(KUPO_POLL_S)
            after = self.read_balances()
        return after

    @staticmethod
    def _grew(before: Dict[str, Optional[float]], after: Dict[str, Optional[float]], address: str) -> bool:
        return after.get(address) is not None and after[address] > (before.get(address) or 0)

    def wallet_lines(self, before: Dict[str, Optional[float]], after: Dict[str, Optional[float]]) -> List[str]:
        """One text for each wallet: "Vineyard: filled up from 1,203 to 4,998 ADA", or what it has when nothing changed."""
        lines = []
        for address, label in self.labels.items():
            was, now = before.get(address), after.get(address)
            if now is None:
                lines.append("%s: the balance could not be read" % label)
            elif was is not None and now > was:
                lines.append("%s: filled up from %s to %s ADA" % (label, ada_text(was), ada_text(now)))
            else:
                lines.append("%s: %s ADA, nothing added" % (label, ada_text(now)))
        return lines
