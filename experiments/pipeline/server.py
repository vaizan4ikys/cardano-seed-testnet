#!/usr/bin/env python3
"""Web server for the sensor page: one process, three jobs.

  reader thread   asks Kupo for new batches every --poll seconds (reader.py)
  tip thread      asks the node for its tip every --tip-interval seconds (docker exec cardano-cli)
  wallet thread   asks Kupo for the money of the gateway wallets of --gateways-file (every 15 s)
  HTTP server     GET /  the page, GET /logo.png  the company logo on it,
                  GET /api/state  the data as JSON, GET /health  a short status,
                  GET /api/history?range=300|1800|all&sensor=ID|KIND (sensor= 1 to 6 times)  graphs and statistics
                  of sensors (sensor_stats.py),
                  GET /api/check?txid=...  one record twice, both read now: the gateway's copy on this machine and
                  the blockchain (record_check.py),
                  POST /api/demo  the demo script tells the page which step of the live demo is running
                  POST /api/control  a button of the page: stop or resume the sensors of a site, disconnect it from
                  the blockchain or reconnect it (control.py; only with --control-dir)
                  POST /api/refill   the "Refill balances" button: fill up the gateway wallets that run low, with the
                  top-up script inside pool 1's container (refill.py; only with --refill)
                  POST /api/tamper   the "Change one value in the copy" button of the Check panel: really changes the
                  gateway's saved copy of a record on its disk, restores it, or restores all (tamper.py; only with
                  --tamper-dir)

Runs on the chain VM (seedvm). Reads: page.html, logo.png, gateways.json or sites.json (gateway id -> wallet address,
and for a site its name, region and sector; --gateways-file), Kupo over HTTP, the node tip through `docker exec`,
and for /api/check the batch files in the folders of --copy-dir. With --control-dir it also reads the outboxes of
--site-outbox (how many readings wait at a gateway) and writes one thing: the flag files of the buttons in the control
folder. With --refill it also starts the top-up script inside pool 1's container (`docker exec`, the keys stay there).
Without these two options it writes nothing.
Environment: KUPO_URL = default of --kupo.

  python3 server.py                          # on seedvm: Kupo at http://10.150.0.71:1442, page on 127.0.0.1:8080
  python3 server.py --port 8088 --kupo http://<pool-1 container ip>:1442
  python3 server.py --help                   # all options with their defaults
  ssh -L 8080:127.0.0.1:8080 seedvm          # on the Mac, then open http://127.0.0.1:8080/

Everything is kept in memory and rebuilt from Kupo at start. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Sequence, Tuple, Type

import control
import reader
import record_check
import refill
import sensor_stats
import tamper

HERE = os.path.dirname(os.path.abspath(__file__))     # page.html, logo.png and gateways.json are looked up here
LOGO_PATH = os.path.join(HERE, "logo.png")             # the picture of GET /logo.png, the only picture served
DEFAULT_KUPO = "http://10.150.0.71:1442"               # Kupo inside pool 1's container (lab address)
DEFAULT_PORT = 8080
REGISTRY_POLL_S = 3.0                                  # seconds between reads of the gateway registry
WALLET_POLL_S = 15.0                                   # seconds between reads of the gateway wallets
DEMO_TABS = ("", "sensors", "trust", "details")        # the tabs a demo step may switch the page to
DEMO_STATES = ("running", "done", "finished", "off")   # off = no demo strip on the page
DEMO_MAX_BODY = 4096                                   # bytes: a status is a few short texts
CONTROL_HEADER = "X-CyberTel-Control"                  # POST /api/control and /api/refill need this header with the value "1". A page
                                                       # of another web site cannot send it: the browser asks the
                                                       # server first, and this server does not allow it
CONTROL_MAX_BODY = 256                                 # bytes: a site id and an action


class DemoStatus:
    """What the live demo (experiments/demo/demo.sh) is doing now; the page shows it in a strip under its header.

    demo.sh posts one small JSON object per change; the page reads it back inside /api/state as "demo".
    Kept in memory only: after a restart of the server there is no strip until demo.sh posts again.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._status: dict | None = None

    @staticmethod
    def clean(raw: dict) -> dict:
        """Check a posted status and keep only the known fields (short texts, known tab and state names).

        Raises ValueError when a field has the wrong type or value."""
        def text(key: str, limit: int = 200) -> str:
            value = raw.get(key, "")
            if not isinstance(value, str):
                raise ValueError("%s must be a string" % key)
            return value[:limit]
        step, total = raw.get("step", 0), raw.get("total", 0)
        def whole(x):           # True/False are ints in Python: refuse them
            return isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 20
        if not (whole(step) and whole(total)):
            raise ValueError("step and total must be whole numbers from 0 to 20")
        steps = raw.get("steps", [])
        if not (isinstance(steps, list) and len(steps) <= 20 and all(isinstance(x, str) for x in steps)):
            raise ValueError("steps must be a list of strings")
        tab, state = text("tab"), text("state") or "running"
        if tab not in DEMO_TABS:
            raise ValueError("tab must be one of %s" % ", ".join(t or '""' for t in DEMO_TABS))
        if state not in DEMO_STATES:
            raise ValueError("state must be one of %s" % ", ".join(DEMO_STATES))
        return {"step": step, "total": total, "steps": [x[:80] for x in steps], "title": text("title"),
                "detail": text("detail", 300), "tab": tab, "state": state}

    def set(self, raw: dict) -> None:
        """Store a new status (checked with clean) together with the time it arrived."""
        status = self.clean(raw)
        status["since"] = time.time()
        with self._lock:
            self._status = status

    def get(self) -> dict | None:
        """The current status with its age in seconds, or None when there is none (or it is "off")."""
        with self._lock:
            status = dict(self._status) if self._status else None
        if not status or status["state"] == "off":
            return None
        status["age"] = round(time.time() - status.pop("since"), 1)
        return status


def history_answer(rd: reader.Reader, query: Dict[str, List[str]]) -> Dict[str, Any]:
    """The answer of /api/history for a parsed query (?range=...&sensor=ID|KIND&sensor=...).
    Raises ValueError for a bad range or a bad list of sensors."""
    wanted = query.get("sensor", [])
    if not 1 <= len(wanted) <= sensor_stats.MAX_SENSORS:
        raise ValueError("name 1 to %d sensors" % sensor_stats.MAX_SENSORS)
    series, newest = rd.series([sensor_stats.parse_key(text) for text in wanted])
    return sensor_stats.build_history(series, newest, query.get("range", [""])[0])


def check_answer(rd: reader.Reader, query: Dict[str, List[str]], copy_dirs: Sequence[str]) -> Dict[str, Any]:
    """The answer of /api/check for a parsed query (?txid=...). Raises ValueError for a bad transaction id."""
    txid = query.get("txid", [""])[0]
    return record_check.check_record(txid, copy_dirs, rd.kupo, rd.batch_hash(txid))


def state_answer(rd: reader.Reader, demo: DemoStatus, controls: control.Controls | None,
                 refiller: refill.Refill | None = None, tamperer: tamper.Tamper | None = None) -> Dict[str, Any]:
    """The answer of /api/state: the reader's state and the demo status. With the buttons, the row of every site that
    may be controlled also has "control" (control.Controls.report), and a site that is without data because of a
    button gets no "no data" issues. "refill" is the status of the refill button (refill.Refill.status), or None
    when the server has no such button. "tamper" is {"changed": [transaction ids whose copy is changed now]}, or None
    when the server cannot change copies."""
    reports = controls.reports() if controls else {}
    state = rd.state(expected_silent={site for site, report in reports.items() if control.is_quiet(report)})
    state["demo"] = demo.get()
    state["refill"] = refiller.status() if refiller else None
    state["tamper"] = {"changed": tamperer.changed()} if tamperer else None
    for row in state["gateways"]:
        if row["name"] in reports:
            row["control"] = reports[row["name"]]
    return state


def control_answer(controls: control.Controls, body: bytes) -> Dict[str, Any]:
    """Do what the body of a POST /api/control says ({"site": id, "action": one of control.ACTIONS}) and answer with
    the site's new report. Raises ValueError for a bad body and OSError when the flag file cannot be changed."""
    wanted = json.loads(body)
    if not isinstance(wanted, dict):
        raise ValueError("send an object with site and action")
    controls.apply(wanted.get("site"), wanted.get("action"))
    return {"site": wanted["site"], "control": controls.report(wanted["site"])}


def tamper_answer(tamperer: tamper.Tamper, body: bytes) -> Dict[str, Any]:
    """Do what the body of a POST /api/tamper says ({"action": "change" | "restore", "txid": ...} or {"action":
    "restore-all"}) and answer with the transaction ids that are changed now. Raises ValueError for a bad body and
    tamper.Refused when it is not allowed."""
    wanted = json.loads(body)
    if not isinstance(wanted, dict):
        raise ValueError("send an object with action and txid")
    action = wanted.get("action")
    if action == "restore-all":
        tamperer.restore_all()
    elif action in ("change", "restore"):
        (tamperer.change if action == "change" else tamperer.restore)(wanted.get("txid"))
    else:
        raise ValueError("action must be change, restore or restore-all")
    return {"changed": tamperer.changed()}


def make_handler(rd: reader.Reader, page_path: str, demo: DemoStatus | None = None, copy_dirs: Sequence[str] = (),
                 controls: control.Controls | None = None, refiller: refill.Refill | None = None,
                 tamperer: tamper.Tamper | None = None) -> Type[BaseHTTPRequestHandler]:
    """HTTP handler class serving GET / (page), /logo.png (the logo on it), /api/state (JSON for the page),
    /api/history (graphs and statistics), /api/check (one record: copy and chain), /health (short status),
    POST /api/demo (the step of the live demo; a new, empty DemoStatus when none is given), POST /api/control (the
    failure buttons; "not found" when controls is None) and POST /api/refill (the refill button; "not found" when
    refiller is None) and POST /api/tamper (change or restore a gateway copy; "not found" when tamperer is None).
    copy_dirs = folders (wildcards allowed) with the gateways' batch files."""
    demo = demo or DemoStatus()
    class Handler(BaseHTTPRequestHandler):
        server_version = "sensorpage"

        def _send(self, code, body, ctype):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, answer):
            self._send(200, json.dumps(answer).encode(), "application/json")

        def _send_file(self, path, ctype):
            """Send one of the page's own files, read again at every request."""
            try:
                with open(path, "rb") as f:
                    body = f.read()
            except OSError:
                self._send(500, ("%s not found" % os.path.basename(path)).encode(), "text/plain")
                return
            self._send(200, body, ctype)

        def _send_answer(self, make):
            """Send as JSON what make(parsed query) returns; a ValueError means the query was bad."""
            try:
                answer = make(urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query))
            except ValueError as err:
                self._send(400, ("bad request: %s" % err).encode(), "text/plain")
                return
            self._send_json(answer)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                self._send_file(page_path, "text/html; charset=utf-8")
            elif path == "/logo.png":
                self._send_file(LOGO_PATH, "image/png")
            elif path == "/api/state":
                self._send_json(state_answer(rd, demo, controls, refiller, tamperer))
            elif path == "/api/history":
                self._send_answer(lambda query: history_answer(rd, query))
            elif path == "/api/check":
                self._send_answer(lambda query: check_answer(rd, query, copy_dirs))
            elif path == "/health":
                s = rd.state(max_batches=0)
                body = json.dumps({"ok": True, "kupo_ok": s["kupo"]["ok"],
                                   "tip_block": (s["tip"] or {}).get("block"),
                                   "batches": s["counts"]["batches"]}).encode()
                self._send(200, body, "application/json")
            else:
                self._send(404, b"not found", "text/plain")

        def _body(self, limit):
            """The body of a POST, or None (an error is sent) when it is missing or longer than limit bytes."""
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if not 0 < length <= limit:
                self._send(400, b"body missing or too long", "text/plain")
                return None
            return self.rfile.read(length)

        def do_POST(self):
            # the server listens on 127.0.0.1, so only this machine (or an ssh tunnel) can post
            path = self.path.split("?")[0]
            if path == "/api/demo":
                self._post_demo()
            elif path == "/api/control" and controls:
                self._post_control()
            elif path == "/api/refill" and refiller:
                self._post_refill()
            elif path == "/api/tamper" and tamperer:
                self._post_tamper()
            else:
                self._send(404, b"not found", "text/plain")

        def _post_demo(self):
            body = self._body(DEMO_MAX_BODY)
            if body is None:
                return
            try:
                demo.set(json.loads(body))
            except (ValueError, TypeError, AttributeError) as err:     # bad JSON or a bad field
                self._send(400, ("bad demo status: %s" % err).encode(), "text/plain")
                return
            self._send(200, b"ok", "text/plain")

        def _control_allowed(self):
            """True when the request has the control header; else a 403 is sent."""
            if self.headers.get(CONTROL_HEADER) == "1":
                return True
            self._send(403, ("the header %s is missing" % CONTROL_HEADER).encode(), "text/plain")
            return False

        def _post_refill(self):
            """Start a refill (nothing happens when one runs already) and answer with its status."""
            if self._control_allowed() and self._body(CONTROL_MAX_BODY) is not None:
                self._send_json(refiller.start())

        def _post_tamper(self):
            if not self._control_allowed():
                return
            body = self._body(CONTROL_MAX_BODY)
            if body is None:
                return
            try:
                answer = tamper_answer(tamperer, body)
            except tamper.Refused as err:
                self._send(409, ("not allowed: %s" % err).encode(), "text/plain")
                return
            except (ValueError, RecursionError) as err:
                self._send(400, ("bad request: %s" % err).encode(), "text/plain")
                return
            except OSError as err:
                self._send(500, ("the copy could not be changed: %s" % err).encode(), "text/plain")
                return
            self._send_json(answer)

        def _post_control(self):
            if not self._control_allowed():
                return
            body = self._body(CONTROL_MAX_BODY)
            if body is None:
                return
            try:
                answer = control_answer(controls, body)
            except (ValueError, RecursionError) as err:
                self._send(400, ("bad request: %s" % err).encode(), "text/plain")
                return
            except OSError as err:
                self._send(500, ("the flag file could not be changed: %s" % err).encode(), "text/plain")
                return
            self._send_json(answer)

        def log_message(self, fmt, *args):      # no line per request
            pass

    return Handler


def parse_site_outbox(text: str) -> Tuple[str, str]:
    """Argparse type of --site-outbox: "ID=FOLDER" -> (ID, FOLDER)."""
    site, sign, folder = text.partition("=")
    if not (site and sign and folder):
        raise argparse.ArgumentTypeError("write it as ID=FOLDER, not %r" % text)
    return site, folder


def make_refiller(a: argparse.Namespace, gateways: Dict[str, reader.Site], wallets: reader.Wallets) -> refill.Refill:
    """The refill button for the wallets of the gateway file: the top-up script runs in pool 1's container."""
    work_dir = reader.DEFAULT_REGISTRY_DIR if a.registry_dir == "none" else a.registry_dir     # P0_DIR: where the keys are
    runner = refill.docker_runner(reader.DockerTip(a.container, a.magic).container_name, a.magic, work_dir)
    labels = {site["address"]: site.get("name") or gw_id for gw_id, site in gateways.items()}
    return refill.Refill(runner, wallets.balances, labels, log=reader.default_log)


def make_tamperer(a: argparse.Namespace, rd: reader.Reader) -> tamper.Tamper:
    """The Tamper for --tamper-dir. Exits with a message when there is no --copy-dir or the folder is among the
    folders that the gateways or Check read."""
    if not a.copy_dir:
        sys.exit("--tamper-dir needs --copy-dir: the folders with the gateways' copies")
    side = os.path.realpath(a.tamper_dir)
    scanned = record_check.copy_folders(a.copy_dir) + [os.path.realpath(folder) for _, folder in a.site_outbox]
    for folder in scanned:
        if side == folder or side.startswith(folder + os.sep):
            sys.exit("--tamper-dir %s is inside %s, which the gateway or Check reads: choose another folder" % (side, folder))
    return tamper.Tamper(side, a.copy_dir, rd.kupo, rd.batch_hash, log=reader.default_log)


def main() -> None:
    """Read the options, start the polling threads and the HTTP server, run until Ctrl-C or SIGTERM."""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1",
                    help="address to listen on (default 127.0.0.1: use an ssh tunnel)")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help="port of the page")
    ap.add_argument("--kupo", default=os.environ.get("KUPO_URL", DEFAULT_KUPO),
                    help="URL of Kupo (default: $KUPO_URL, else the lab address)")
    ap.add_argument("--gateways-file", default=os.path.join(HERE, "gateways.json"),
                    help="gateway id -> wallet address (json). Either {\"GW01\": \"addr_test1...\"} or, as in "
                         "sites.json, {\"AGR-MEN-01\": {\"address\": \"addr_test1...\", \"name\": \"Vineyard\", "
                         "\"region\": \"Mendrisio\", \"sector\": \"Agriculture\"}}")
    ap.add_argument("--only-listed", action="store_true",
                    help="show only the gateways of --gateways-file: their batches and sensors, in every count, list "
                         "and in the history (default: every batch on the chain is shown)")
    ap.add_argument("--final-depth", type=int, default=60, help="blocks after which a batch is final (k)")
    ap.add_argument("--window", type=int, default=300, help="slots read again on every poll (rollback check)")
    ap.add_argument("--poll", type=float, default=2.0, help="seconds between Kupo polls")
    ap.add_argument("--tip-interval", type=float, default=2.0, help="seconds between node tip queries")
    ap.add_argument("--silent-after", type=float, default=90.0,
                    help="seconds without a new reading arriving from the chain (server clock) = silent; keep it "
                         "above the gateway batch time T")
    ap.add_argument("--limits", default="", help="out-of-range limits, e.g. temperature=-40:60,humidity=0:100")
    ap.add_argument("--container", default=None, help="pool 1 container name (default: found with docker ps)")
    ap.add_argument("--magic", type=int, default=42, help="network magic of the testnet (net 1 = 42)")
    ap.add_argument("--receipt-policy", default=None, help="policy id of the RECEIPT token (default: any policy)")
    ap.add_argument("--registry-dir", default="/tmp/p0n",
                    help="directory in pool 1's container with admin.addr, policy.id, token.hex (the registry coin "
                         "is read through Kupo so the page can show who is approved); "
                         "'none' = do not read the registry")
    ap.add_argument("--copy-dir", action="append", default=[], metavar="FOLDER",
                    help="folder with the batch files a gateway on this machine wrote (its outbox), for \"Check\" on the "
                         "page; wildcards allowed (quote them); may be given more than once. Only files in these "
                         "folders are read")
    ap.add_argument("--control-dir", default=None, metavar="FOLDER",
                    help="folder for the flag files of the page's buttons (stop sensors, disconnect), the one that "
                         "sensor.py --pause-file and gateway.py --offline-file look into; without it the page has no "
                         "buttons")
    ap.add_argument("--refill", action="store_true",
                    help="the page gets a \"Refill balances\" button: it runs the top-up script (p1-topup.sh, copied "
                         "into pool 1's container by demo/sites.sh) there with docker exec, for the wallets of "
                         "--gateways-file; the keys stay in the container")
    ap.add_argument("--tamper-dir", default=None, metavar="FOLDER",
                    help="the Check panel gets \"Change one value in the copy\" and \"Restore\": the gateway's saved "
                         "copy (a file in a --copy-dir folder) is really changed, and the original is kept in FOLDER "
                         "(not inside a --copy-dir or --site-outbox folder). Everything changed is restored when "
                         "the server starts and when it stops")
    ap.add_argument("--site-outbox", action="append", default=[], type=parse_site_outbox, metavar="ID=FOLDER",
                    help="outbox of the gateway of a site, so the page can say how many readings wait there; may be "
                         "given more than once (only used with --control-dir)")
    ap.add_argument("--page", default=os.path.join(HERE, "page.html"))
    a = ap.parse_args()
    if a.poll < 1 or a.tip_interval < 1:
        ap.error("--poll and --tip-interval must be at least 1 second")

    gateways = reader.load_gateways(a.gateways_file)
    kc = reader.KupoClient(a.kupo)
    registry = None if a.registry_dir == "none" else reader.Registry(kc, a.registry_dir, a.container)
    wallets = reader.Wallets(kc, [g["address"] for g in gateways.values()])
    rd = reader.Reader(kc, reader.DockerTip(a.container, a.magic), gateways=gateways, registry=registry,
                       final_depth=a.final_depth, window=a.window, silent_after=a.silent_after,
                       limits=reader.parse_limits(a.limits), receipt_policy=a.receipt_policy, kupo_url=a.kupo,
                       only_listed=a.only_listed, wallets=wallets)
    print("gateways: %s" % (", ".join(sorted(gateways)) or "none (file %s)" % a.gateways_file), flush=True)
    if a.only_listed:
        print("only the listed gateways are shown%s" % ("" if gateways else " (the list is empty: nothing will show)"),
              flush=True)
    stop = threading.Event()
    rd.poll_tip()           # first tip before the first Kupo round, so old batches get a depth estimate at once

    def loop_thread(fn, interval):
        return threading.Thread(target=reader.run_loop, args=(fn, interval, stop), daemon=True)
    threads = [loop_thread(rd.poll_once, a.poll)]
    if registry:
        threads.append(loop_thread(registry.poll, REGISTRY_POLL_S))
    threads.append(loop_thread(rd.poll_tip, a.tip_interval))
    threads.append(loop_thread(wallets.poll, WALLET_POLL_S))
    for t in threads:
        t.start()
    print("copies for Check: %s" % (", ".join(a.copy_dir) or "none (no --copy-dir)"), flush=True)
    controls = (control.Controls(a.control_dir, gateways, dict(a.site_outbox), rd.sequence_numbers)
                if a.control_dir else None)
    print("buttons: %s" % ("flag files in %s" % a.control_dir if controls else "none (no --control-dir)"), flush=True)
    refiller = make_refiller(a, gateways, wallets) if a.refill else None
    print("refill button: %s" % ("on (docker exec in pool 1's container)" if refiller else "none (no --refill)"), flush=True)
    tamperer = make_tamperer(a, rd) if a.tamper_dir else None
    if tamperer:
        tamperer.restore_all()          # a copy left changed by an earlier run (or a kill) is put back first
    print("change a copy (Check): %s" % ("on, originals in %s" % a.tamper_dir if tamperer else "none (no --tamper-dir)"), flush=True)
    httpd = ThreadingHTTPServer((a.host, a.port), make_handler(rd, a.page, DemoStatus(), a.copy_dir, controls, refiller, tamperer))
    httpd.daemon_threads = True

    def shutdown(signum, frame):        # httpd.shutdown() blocks, so it runs in its own thread
        stop.set()
        threading.Thread(target=httpd.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    print("page on http://%s:%d/   Kupo %s" % (a.host, a.port, a.kupo), flush=True)
    httpd.serve_forever()
    httpd.server_close()
    stop.set()
    if tamperer:
        tamperer.restore_all()          # the server stops: no copy stays changed


if __name__ == "__main__":
    main()
