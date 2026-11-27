#!/usr/bin/env python3
"""Simulated sensors. One JSON line per reading, sent over TCP to the gateway (gateway.py).

  python3 sensor.py --sensors 5 --interval 1 --duration 20 --port 9100
  python3 sensor.py --sensors 3 --interval 1 --duration 5 --stdout        (dry run: print, send nothing)
  python3 sensor.py --sensors 6 --prefix SOL --kinds power,power,voltage --port 9123      (a solar plant)
  python3 sensor.py --sensors 4 --prefix BAT --kinds battery_charge,battery_temp --stdout   (2 batteries)
  python3 sensor.py --help                                                all options with their defaults

Sensors are named AGRI_001, AGRI_002, ... (--prefix VIN gives VIN_001, ...) and take the kinds temperature,
humidity, soil_moisture in turn (--kinds soil_moisture,power gives sensor i the kind kinds[i % 2]).
Kinds: temperature, humidity, soil_moisture, water_use, power, voltage, consumption, frequency, battery_charge,
battery_temp.
Each value is a bounded random walk, with a few per cent out-of-range outliers (--outlier-pct).

No reading is given up: the gateway answers every line once the reading is safe on its disk, and a reading stays
here until its answer has come. While the gateway cannot be reached (stopped, restarting, network cut) the readings
wait and are sent when it is back. At the end (--duration, Ctrl-C or SIGTERM) the sensor waits up to FINISH_WAIT
seconds for the last answers and prints on stderr
"sensor: sent N readings (confirmed by the gateway), M not confirmed, D dropped (queue full), X refused as bad".

What is kept (in memory only, unless --queue-file is given):
  * Up to --queue-max readings wait (default QUEUE_MAX). When the queue is full and a new reading comes, the OLDEST
    NORMAL reading that was not sent yet on the current connection is dropped. An alarm reading (a value outside the
    normal range of its kind, see RANGES) is never dropped, unless every waiting reading is an alarm: then the oldest
    one goes. Why: after a long outage the current state and the alarms matter most. The gap stays visible, because
    the sequence numbers of the dropped readings are missing (check_batches.py reports them).
    The drops are counted (D above; dropped alarms are added to the final line if there were any), and the first
    drop is logged once on stderr.
  * With --queue-file PATH the waiting readings are also kept in that file: a line is added when a reading is queued,
    and the file is written again (at most once per second, and at the end) without the readings that were answered.
    A sensor that is stopped or killed while its gateway is away reads the file at its next start and sends those
    readings first, in their order. After a crash a reading may be sent twice; the gateway answers "dup".
    A last line cut by a crash is skipped. A destroyed sensor machine takes the file with it.

Stopped (--pause-file PATH): while that file exists the sensors make no readings, as if they had failed. No sequence
number is used up, so nothing is missing afterwards. Readings made before still go to the gateway. When the file is
gone the sensors go on. The page's "Stop sensors" button writes and removes the file (control.py, demo/sites.sh).

Line format: {"sensor_id":"AGRI_001","seq":7,"ts":1760000000,"kind":"temperature","value":2450,"scale":100}
Values are integers: 2450 with scale 100 means 24.50.
"""
import argparse
import collections
import heapq
import itertools
import json
import os
import random
import signal
import socket
import sys
import threading
import time
from typing import Any, Dict, List, Optional

import layout

DEFAULT_PREFIX = "AGRI"     # sensor ids are <prefix>_001, <prefix>_002, ...
DEFAULT_KINDS = "temperature,humidity,soil_moisture"      # sensor i gets kind i % (number of kinds)
# kind: (normal low, normal high, scale). The scale is the one that goes on the chain; the units are in reader.UNITS.
RANGES = {"temperature": (10.0, 35.0, 100), "humidity": (30.0, 90.0, 10),
          "soil_moisture": (10.0, 60.0, 10), "water_use": (5.0, 25.0, 10),
          "power": (80.0, 120.0, 10), "voltage": (228.0, 232.0, 10),
          "consumption": (800.0, 1200.0, 10), "frequency": (49.95, 50.05, 100),
          "battery_charge": (20.0, 95.0, 10), "battery_temp": (18.0, 32.0, 100)}
STEP_FRACTION = 0.02    # standard deviation of one random-walk step, as a fraction of the normal range
QUEUE_MAX = 100000      # default of --queue-max: readings kept while the gateway cannot be reached
                        # (10 sensors at 1 s: almost 3 hours)
QUEUE_FILE_SAVE_EVERY = 1.0     # seconds: the queue file is written again at most this often
CONNECT_TIMEOUT = 2     # seconds for one connection attempt
RECONNECT_AFTER = 1.0   # seconds between two connection attempts while the gateway cannot be reached
SOCKET_TIMEOUT = 5      # seconds a send may block before the connection counts as broken
FINISH_WAIT = 10        # seconds the sensor waits at the end for the answers to its last readings


class SimSensor:
    """One simulated sensor: a bounded random walk inside the normal range of its kind."""

    def __init__(self, sensor_id: str, kind: str, rng: random.Random, outlier_pct: float = 0.0,
                 seq_start: int = 1):
        self.sensor_id, self.kind, self.rng = sensor_id, kind, rng
        self.outlier_pct = outlier_pct
        self.seq = seq_start
        lo, hi, _ = RANGES[kind]
        self.x = rng.uniform(lo + 0.2 * (hi - lo), hi - 0.2 * (hi - lo))

    def reading(self, ts: float) -> Dict[str, Any]:
        """The next reading (as a dict, field order = line format) taken at time ts."""
        lo, hi, scale = RANGES[self.kind]
        span = hi - lo
        # bounded random walk: small steps, kept inside [lo, hi]
        self.x = min(hi, max(lo, self.x + self.rng.gauss(0, span * STEP_FRACTION)))
        v = self.x
        if self.rng.random() * 100 < self.outlier_pct:   # out-of-range value
            off = self.rng.uniform(0.2, 0.6) * span
            v = hi + off if self.rng.random() < 0.5 else lo - off
        r = {"sensor_id": self.sensor_id, "seq": self.seq, "ts": int(ts),
             "kind": self.kind, "value": int(round(v * scale)), "scale": scale}
        self.seq += 1
        return r


def is_alarm(line: str) -> bool:
    """True if the line is a reading whose value is outside the normal range of its kind. Anything that cannot be
    read as such a reading (not JSON, unknown kind, ...) counts as normal."""
    try:
        r = json.loads(line)
        lo, hi, _ = RANGES[r["kind"]]
        return not (lo * r["scale"] <= r["value"] <= hi * r["scale"])
    except (ValueError, KeyError, TypeError):
        return False


def first_normal_index(lines: List[str]) -> int:
    """Index of the first line that is not an alarm; 0 (the oldest alarm) when every line is an alarm."""
    for i, line in enumerate(lines):
        if not is_alarm(line):
            return i
    return 0


class Sink:
    """Sends lines to the gateway over TCP, or prints them (--stdout).

    The gateway answers every line with one line ("ok", "dup" or "bad"), in order, once the reading is safe on its
    disk. A line stays in `waiting` until its answer has come. After a broken connection every waiting line is sent
    again on the next one; the gateway answers "dup" for a reading it already has. Only one thread (the main loop)
    sends; a reader thread per connection takes the answers.

    At most `queue_max` lines wait; the module docstring says which one is dropped when that is not enough.
    With `queue_file` the waiting lines are also kept in that file (read once, here, at the start)."""

    def __init__(self, host: str, port: int, to_stdout: bool, queue_max: int = QUEUE_MAX,
                 queue_file: Optional[str] = None):
        self.host, self.port, self.to_stdout = host, port, to_stdout
        self.queue_max = queue_max
        self.queue_file = None if to_stdout else queue_file
        self.lock = threading.Lock()
        self.waiting = collections.deque()  # lines without an answer, oldest first
        self.written = 0                    # how many of the first lines of `waiting` were sent on this connection
        self.sock = None
        self.conn = 0                       # number of the current connection (answers on an old one are ignored)
        self.next_connect = 0.0             # time.monotonic() before which no new connection is tried
        self.sent = self.bad = 0            # sent = stored by the gateway (answer "ok" or "dup")
        self.dropped = 0                    # normal readings dropped because the queue was full
        self.dropped_alarms = 0             # alarm readings dropped because the queue was full
        self.drop_logged = set()            # kinds of drop ("normal", "alarm") already logged on stderr
        self.file_dirty = False             # the queue file still holds readings that were answered or dropped
        self.next_save = 0.0                # time.monotonic() before which the queue file is not written again
        self.file_error_logged = False      # the queue file error was already printed on stderr
        if self.queue_file:
            self._load_queue_file()

    def send(self, line: str) -> None:
        """Keep one reading until the gateway has it, and send what is waiting (dry run: print it)."""
        if self.to_stdout:
            print(line, flush=True)
            self.sent += 1
            return
        with self.lock:
            self._queue(line)
        self._append_to_queue_file(line)
        self.save_queue_file()
        self.pump()

    def _queue(self, line: str) -> None:
        """Called with the lock held: put the line at the end of `waiting`; if that is one too many, drop one."""
        self.waiting.append(line)
        if len(self.waiting) > self.queue_max:
            self._drop_one()

    def _drop_one(self) -> None:
        """Called with the lock held: drop the oldest normal reading that was not sent on this connection yet.
        If all of those are alarms, drop the oldest of them. (Lines already sent must stay: their answers are
        still to come, and each answer removes the line at the front.)"""
        unsent = list(itertools.islice(self.waiting, self.written, None))
        victim = first_normal_index(unsent)
        alarm = is_alarm(unsent[victim])
        del self.waiting[self.written + victim]
        self.file_dirty = True
        if alarm:
            self.dropped_alarms += 1
        else:
            self.dropped += 1
        self._log_first_drop("alarm" if alarm else "normal")

    def _log_first_drop(self, kind: str) -> None:
        """Say on stderr that readings are dropped, once for normal readings and once for alarm readings."""
        if kind in self.drop_logged:
            return
        self.drop_logged.add(kind)
        if kind == "normal":
            print("sensor: queue full: dropping the oldest normal readings (alarm readings are kept; "
                  "the missing sequence numbers show the gap)", file=sys.stderr)
        else:
            print("sensor: queue full and every waiting reading is an alarm: dropping the oldest alarm readings",
                  file=sys.stderr)

    def _load_queue_file(self) -> None:
        """At the start: queue the readings of the queue file (they go first, in their order). A last line without
        its newline was cut by a crash and is skipped. Then write the file again, so it is clean."""
        try:
            with open(self.queue_file, "rb") as f:
                text = f.read().decode("utf-8", "replace")
        except FileNotFoundError:
            return
        except OSError as e:
            self._file_error(e)
            return
        lines = text.split("\n")
        lines.pop()                         # the part after the last newline: empty, or a line that was cut
        with self.lock:
            for line in lines:
                if line.strip():
                    self._queue(line)
        self.save_queue_file(force=True)

    def _append_to_queue_file(self, line: str) -> None:
        """Add one line at the end of the queue file (if there is one)."""
        if not self.queue_file:
            return
        try:
            with open(self.queue_file, "a") as f:
                f.write(line + "\n")
        except OSError as e:
            self._file_error(e)

    def save_queue_file(self, force: bool = False) -> None:
        """Write the queue file again with the waiting readings only (temp file, fsync, rename, so a crash leaves
        the old or the new file). Only if something was removed, and at most every QUEUE_FILE_SAVE_EVERY seconds,
        unless `force`."""
        if not self.queue_file or not (self.file_dirty or force):
            return
        if not force and time.monotonic() < self.next_save:
            return
        with self.lock:
            lines = list(self.waiting)
            self.file_dirty = False
        self.next_save = time.monotonic() + QUEUE_FILE_SAVE_EVERY
        tmp = self.queue_file + ".tmp"
        try:
            with open(tmp, "w") as f:
                f.write("".join(line + "\n" for line in lines))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.queue_file)
        except OSError as e:
            self.file_dirty = True
            self._file_error(e)

    def _file_error(self, error: OSError) -> None:
        """The queue file does not work: say so once on stderr. The sensor goes on with the queue in memory."""
        if not self.file_error_logged:
            self.file_error_logged = True
            print("sensor: cannot use the queue file %s: %s" % (self.queue_file, error), file=sys.stderr)

    def idle(self) -> None:
        """No new reading now (the sensors are stopped): still send what waits and keep the queue file up to date."""
        if not self.to_stdout:
            self.save_queue_file()
            self.pump()

    def pump(self) -> None:
        """Connect if needed (at most once per RECONNECT_AFTER seconds), then send the lines that were not sent on
        this connection yet. Never waits long: while the gateway cannot be reached the lines just wait."""
        with self.lock:
            if self.sock is None and not self._connect():
                return
            sock, conn = self.sock, self.conn
            todo = list(itertools.islice(self.waiting, self.written, None))
            self.written += len(todo)
        if todo:
            try:
                sock.sendall("".join(line + "\n" for line in todo).encode())
            except OSError:
                self._broken(conn)

    def _connect(self) -> bool:
        """Called with the lock held: open a connection and start its answer reader. False if that is not possible
        now. All waiting lines are sent again on the new connection."""
        if time.monotonic() < self.next_connect:
            return False
        try:
            sock = socket.create_connection((self.host, self.port), timeout=CONNECT_TIMEOUT)
        except OSError:
            self.next_connect = time.monotonic() + RECONNECT_AFTER
            return False
        sock.settimeout(SOCKET_TIMEOUT)
        self.conn += 1
        self.sock, self.written = sock, 0
        threading.Thread(target=self._read_answers, args=(sock, self.conn), daemon=True).start()
        return True

    def _read_answers(self, sock: socket.socket, conn: int) -> None:
        """Reader thread of one connection: every answer line removes the oldest waiting line."""
        rest = b""
        while True:
            try:
                chunk = sock.recv(4096)
            except socket.timeout:          # no answer for a while: fine, unless this connection was replaced
                with self.lock:
                    if conn != self.conn or self.sock is None:
                        return
                continue
            except OSError:
                break
            if not chunk:
                break
            rest += chunk
            *answers, rest = rest.split(b"\n")
            with self.lock:
                if conn != self.conn:
                    return
                for answer in answers:
                    if self.written == 0:   # an answer without a line: cannot happen
                        break
                    self.waiting.popleft()
                    self.written -= 1
                    self.file_dirty = True
                    if answer.strip() == b"bad":
                        self.bad += 1
                    else:
                        self.sent += 1
        self._broken(conn)

    def _broken(self, conn: int) -> None:
        """Connection number `conn` does not work any more: close it. The next pump() connects again."""
        with self.lock:
            if conn != self.conn or self.sock is None:
                return
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock, self.written = None, 0

    def finish(self, wait: float = FINISH_WAIT) -> int:
        """At the end: wait at most `wait` seconds until every reading has its answer. After 1 s without all
        answers the waiting readings are sent again on a new connection (Ctrl-C may have cut a send in the middle
        of a line). Returns the number of readings without an answer."""
        if not self.to_stdout:
            now = time.monotonic()
            end, fresh_at = now + wait, now + 1.0
            while self.waiting and time.monotonic() < end:
                if time.monotonic() >= fresh_at:
                    self._broken(self.conn)
                    fresh_at = end
                self.pump()
                time.sleep(0.05)
        with self.lock:
            if self.sock is not None:
                self.sock.close()
            self.sock = None
            self.conn += 1                  # the reader thread stops
            unconfirmed = len(self.waiting)
        self.save_queue_file(force=True)    # the file keeps exactly the readings without an answer
        return unconfirmed


class Pause:
    """The stop switch of the sensors: they are stopped while the pause file exists (no file name: never)."""

    def __init__(self, path: Optional[str]):
        self.path = path
        self.was_on = False

    def on(self) -> bool:
        """True while the pause file exists. Says on stderr when that starts and when it ends."""
        now = bool(self.path) and os.path.exists(self.path)
        if now != self.was_on:
            self.was_on = now
            print("sensor: stopped (%s exists): no new readings" % self.path if now
                  else "sensor: resumed: new readings again", file=sys.stderr, flush=True)
        return now


def parse_prefix(text: str) -> str:
    """Argparse type of --prefix: the sensor ids made from it (PREFIX_001 ...) must be valid ids."""
    if not text or not layout.valid_id("%s_%03d" % (text, 999)):
        raise argparse.ArgumentTypeError("%r does not make valid sensor ids (A-Z a-z 0-9 _ . -, "
                                         "at most 32 characters in all, not starting with 0x)" % text)
    return text


def parse_kinds(text: str) -> List[str]:
    """Argparse type of --kinds: 'soil_moisture,temperature' -> ['soil_moisture', 'temperature'].
    A kind that is not in RANGES is an error that names the known kinds."""
    kinds = [k.strip() for k in text.split(",")]
    for kind in kinds:
        if kind not in RANGES:
            raise argparse.ArgumentTypeError("unknown kind %r (known: %s)" % (kind, ", ".join(RANGES)))
    return kinds


def make_sensors(count: int, prefix: str, kinds: List[str], first_id: int, rng: random.Random,
                 outlier_pct: float, seq_start: int) -> List[SimSensor]:
    """The simulated sensors <prefix>_<first_id>, ...; sensor i takes the kind kinds[i % len(kinds)]."""
    return [SimSensor("%s_%03d" % (prefix, first_id + i), kinds[i % len(kinds)], rng, outlier_pct, seq_start)
            for i in range(count)]


def main() -> None:
    """Read the options, then send readings in time order until --duration is over or Ctrl-C."""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sensors", type=int, default=5, help="number of simulated sensors")
    ap.add_argument("--interval", type=float, default=5.0, help="seconds between readings of one sensor")
    ap.add_argument("--jitter", type=float, default=0.2, help="interval varies by +- this fraction")
    ap.add_argument("--duration", type=float, default=0, help="seconds to run; 0 = until Ctrl-C")
    ap.add_argument("--outlier-pct", type=float, default=2.0, help="per cent of out-of-range values")
    ap.add_argument("--silent-sensor", default=None, help="id of a sensor that goes silent, e.g. AGRI_002")
    ap.add_argument("--silent-after", type=float, default=10.0, help="seconds after start")
    ap.add_argument("--seq-start", type=int, default=1, help="first sequence number of every sensor")
    ap.add_argument("--first-id", type=int, default=1,
                    help="number of the first sensor id (<prefix>_%%03d); gateways at different sites use different "
                         "ranges")
    ap.add_argument("--prefix", type=parse_prefix, default=DEFAULT_PREFIX,
                    help="start of the sensor ids: VIN gives VIN_001, VIN_002, ... (default %(default)s)")
    ap.add_argument("--kinds", type=parse_kinds, default=parse_kinds(DEFAULT_KINDS),
                    help="comma-separated kinds, sensor i gets kinds[i %% number of kinds]; known: "
                         + ", ".join(RANGES) + " (default %s)" % DEFAULT_KINDS)
    ap.add_argument("--seed", type=int, default=None, help="random seed (default: different every run)")
    ap.add_argument("--host", default="127.0.0.1", help="gateway address")
    ap.add_argument("--port", type=int, default=9100, help="gateway TCP port")
    ap.add_argument("--queue-max", type=int, default=QUEUE_MAX,
                    help="readings kept while the gateway cannot be reached; when full, the oldest normal "
                         "reading is dropped (alarm readings are kept)")
    ap.add_argument("--queue-file", default=None,
                    help="also keep the waiting readings in this file; they are sent after a restart of the sensor "
                         "(default: memory only)")
    ap.add_argument("--pause-file", default=None, metavar="PATH",
                    help="while this file exists the sensors are stopped and make no readings (default: never)")
    ap.add_argument("--stdout", action="store_true", help="print the lines instead of sending them")
    a = ap.parse_args()

    rng = random.Random(a.seed)
    sensors = make_sensors(a.sensors, a.prefix, a.kinds, a.first_id, rng, a.outlier_pct, a.seq_start)
    sink = Sink(a.host, a.port, a.stdout, a.queue_max, a.queue_file)
    pause = Pause(a.pause_file)

    def on_sigterm(*_):                     # SIGTERM ends the run like Ctrl-C (the last readings are delivered)
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_sigterm)
    start = time.time()
    # first reading of each sensor at a random time inside the first interval
    heap = [(start + rng.uniform(0, a.interval), i) for i in range(len(sensors))]
    heapq.heapify(heap)
    try:
        while heap:
            due, i = heapq.heappop(heap)
            now = time.time()
            if a.duration and due - start >= a.duration:
                break
            if due > now:
                time.sleep(due - now)
            s = sensors[i]
            if s.sensor_id == a.silent_sensor and due - start >= a.silent_after:
                continue                        # silent: send nothing, never schedule again
            if pause.on():          # stopped: no reading is made, so no sequence number is used up
                sink.idle()
            else:
                sink.send(json.dumps(s.reading(due), separators=(",", ":")))
            nxt = due + a.interval * (1 + rng.uniform(-a.jitter, a.jitter))
            heapq.heappush(heap, (nxt, i))
    except KeyboardInterrupt:
        pass
    unconfirmed = sink.finish()
    alarms = ""                             # the alarm part of the line only appears when alarm readings were dropped
    if sink.dropped_alarms:
        alarms = ", %d alarm readings dropped (queue full)" % sink.dropped_alarms
    print("sensor: sent %d readings (confirmed by the gateway), %d not confirmed, %d dropped (queue full)%s, "
          "%d refused as bad" % (sink.sent, unconfirmed, sink.dropped, alarms, sink.bad), file=sys.stderr)


if __name__ == "__main__":
    main()
