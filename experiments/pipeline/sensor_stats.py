"""Statistics and graph points of selected sensors for the Sensors view (GET /api/history).

Pure functions: readings in, plain data out. The readings are the ones the page server has read back from the chain
(reader.Reader.series). A point is (time stamp in seconds, sequence number, value).

  * Statistics are computed from EVERY reading of the chosen range.
  * The graph gets at most about MAX_PLOT_POINTS points per sensor: a long series is thinned, and every step keeps
    its lowest and its highest value, so that no peak disappears.
  * A pause longer than LONG_GAP_S counts neither as time nor as energy, and the graph line breaks there.
  * Missing readings are holes in the sequence numbers. A jump that a sensor restart makes is not counted: after a
    restart the numbers start at a new value (they go back, or they jump by more than the sensor could have measured
    in that time). Limit: a sensor that takes one reading per second and starts its numbers from the clock (demo.sh)
    jumps by just the seconds it was away, which looks the same as lost readings, so those are counted.
"""
from __future__ import annotations

import bisect
from typing import Any, Dict, List, Optional, Sequence, Tuple

import reader

RANGES_S = {"300": 300, "1800": 1800, "all": None}     # the values of ?range= -> seconds (None = everything)
MAX_SENSORS = 6              # sensors in one request (the page lets you select this many)
LONG_GAP_S = 60              # a longer pause between two readings counts neither as time nor as energy
MAX_PLOT_POINTS = 600        # a longer series is thinned to about this many points
RESTART_FACTOR = 1.5         # a jump of the sequence number above (expected readings x this + RESTART_SLACK) ...
RESTART_SLACK = 2            # ... comes from a restart, not from lost readings
ENERGY_KINDS = ("power", "consumption")    # kinds in kW: their energy in kWh is shown
SECONDS_PER_HOUR = 3600.0
ENERGY_DECIMALS = 2
EXTRA_DECIMALS = 1           # an average is shown with this many decimals more than a reading
# The normal range of every kind: what the sensors measure in normal operation (the same numbers as sensor.RANGES).
NORMAL_RANGES = {"temperature": (10.0, 35.0), "humidity": (30.0, 90.0), "soil_moisture": (10.0, 60.0),
                 "water_use": (5.0, 25.0), "power": (80.0, 120.0), "voltage": (228.0, 232.0),
                 "consumption": (800.0, 1200.0), "frequency": (49.95, 50.05),
                 "battery_charge": (20.0, 95.0), "battery_temp": (18.0, 32.0)}

Point = Tuple[int, int, float]       # time stamp, sequence number, value
Key = Tuple[str, str]                # sensor id, kind


def parse_key(text: str) -> Key:
    """'VIN_001|soil_moisture' -> ('VIN_001', 'soil_moisture'). ValueError for anything else."""
    sensor, _, kind = text.partition("|")
    if not sensor or len(sensor) > 64 or kind not in NORMAL_RANGES:
        raise ValueError("a sensor is written as <id>|<kind>")
    return sensor, kind


def usual_step(points: Sequence[Point]) -> Optional[float]:
    """Seconds between two readings of this sensor: the average over the pairs with consecutive numbers (pauses left
    out). None when there is no such pair."""
    steps = [b[0] - a[0] for a, b in zip(points, points[1:]) if b[1] - a[1] == 1 and 0 <= b[0] - a[0] <= LONG_GAP_S]
    total = sum(steps)
    return total / float(len(steps)) if total > 0 else None


def missing_readings(points: Sequence[Point], step: Optional[float]) -> Tuple[Optional[int], int]:
    """(missing readings, restarts) from the holes in the sequence numbers; step = usual_step of the sensor.
    missing is None when there are holes but the step is unknown (then a restart cannot be told from a loss)."""
    missing, restarts, unknown = 0, 0, False
    for a, b in zip(points, points[1:]):
        jump = b[1] - a[1]
        if jump == 1:
            continue
        if jump <= 0:
            restarts += 1
        elif step is None:
            unknown = True
        elif jump > (b[0] - a[0]) / step * RESTART_FACTOR + RESTART_SLACK:
            restarts += 1
        else:
            missing += jump - 1
    return (None if unknown else missing), restarts


def timed_totals(points: Sequence[Point], kind: str) -> Dict[str, Optional[float]]:
    """What depends on time, over the pairs of readings that are at most LONG_GAP_S apart:
    covered_s (time with data), outside_s (outside the normal range), dry_s (soil below the dry limit; None for other
    kinds) and energy_kwh (power kinds only). A value holds until the next reading; energy uses the average of the two."""
    low, high = NORMAL_RANGES[kind]
    covered = outside = dry = energy = 0.0
    for a, b in zip(points, points[1:]):
        seconds = b[0] - a[0]
        if not 0 <= seconds <= LONG_GAP_S:
            continue
        covered += seconds
        outside += 0 if low <= a[2] <= high else seconds
        dry += seconds if a[2] < reader.DRY_SOIL_PCT else 0
        energy += (a[2] + b[2]) / 2.0 * seconds / SECONDS_PER_HOUR
    return {"covered_s": covered, "outside_s": outside,
            "dry_s": dry if kind == "soil_moisture" else None,
            "energy_kwh": round(energy, ENERGY_DECIMALS) if kind in ENERGY_KINDS else None}


def statistics(points: Sequence[Point], kind: str, step: Optional[float], digits: int) -> Dict[str, Any]:
    """The statistics of the readings of one sensor in the chosen range (oldest first). Without readings every value
    is None and count is 0."""
    if not points:
        empty = dict.fromkeys(("average", "min", "max", "change", "covered_s", "outside_s", "dry_s", "energy_kwh",
                               "missing", "restarts"))
        return dict(empty, count=0)
    values = [p[2] for p in points]
    missing, restarts = missing_readings(points, step)
    out = {"count": len(points), "average": round(sum(values) / len(values), digits + EXTRA_DECIMALS),
           "min": min(values), "max": max(values), "change": round(values[-1] - values[0], digits),
           "missing": missing, "restarts": restarts}
    out.update(timed_totals(points, kind))
    return out


def split_at_gaps(points: Sequence[Point]) -> List[List[Point]]:
    """The series cut into the pieces between the long pauses (no line is drawn across a pause)."""
    pieces: List[List[Point]] = []
    for p in points:
        if not pieces or p[0] - pieces[-1][-1][0] > LONG_GAP_S:
            pieces.append([])
        pieces[-1].append(p)
    return pieces


def _thin_piece(piece: List[Point], start: int, bucket_s: float) -> List[Point]:
    """The first and the last point of a piece and, in every time bucket, its lowest and its highest one."""
    keep = {0, len(piece) - 1}
    extremes: Dict[int, List[int]] = {}         # bucket -> [index of the lowest, index of the highest]
    for i, p in enumerate(piece):
        best = extremes.setdefault(int((p[0] - start) / bucket_s), [i, i])
        if p[2] < piece[best[0]][2]:
            best[0] = i
        if p[2] > piece[best[1]][2]:
            best[1] = i
    for best in extremes.values():
        keep.update(best)
    return [piece[i] for i in sorted(keep)]


def plot_segments(points: Sequence[Point], start: int, end: int,
                  max_points: int = MAX_PLOT_POINTS) -> Tuple[List[List[List[float]]], bool]:
    """(segments, thinned) for the graph: each segment is a list of [time stamp, value] without a long pause inside."""
    pieces = split_at_gaps(points)
    thinned = len(points) > max_points
    if thinned:
        bucket_s = max(end - start, 1) / float(max(max_points // 2, 1))     # two points stay per bucket
        pieces = [_thin_piece(piece, start, bucket_s) for piece in pieces]
    return [[[p[0], p[2]] for p in piece] for piece in pieces], thinned


def _in_range(points: Sequence[Point], start: int, end: int) -> Sequence[Point]:
    """The points with start <= time stamp <= end (points are sorted by time stamp)."""
    times = [p[0] for p in points]
    return points[bisect.bisect_left(times, start):bisect.bisect_right(times, end)]


def _series_answer(one: Dict[str, Any], start: int, end: int) -> Dict[str, Any]:
    """One sensor of the answer: its description, the graph segments and the statistics of the range."""
    kind, digits = one["kind"], one["digits"]
    chosen = _in_range(one["points"], start, end)
    segments, thinned = plot_segments(chosen, start, end)
    return {"key": "%s|%s" % (one["sensor"], kind), "sensor": one["sensor"], "kind": kind,
            "gateway": one["gateway"], "unit": reader.UNITS.get(kind, ""), "digits": digits,
            "normal": list(NORMAL_RANGES[kind]), "segments": segments, "thinned": thinned,
            "stats": statistics(chosen, kind, usual_step(one["points"]), digits)}


def build_history(series: List[Dict[str, Any]], newest: Optional[int], range_key: str) -> Dict[str, Any]:
    """The answer of /api/history.

    series = [{"sensor", "kind", "gateway", "digits", "points"}] of the selected sensors (reader.Reader.series),
    newest = time stamp of the newest reading of ANY sensor on the chain. The range ends there (not at the server
    clock: the time stamps come from the sensor machines), so "5 min" means the last 5 minutes of data.
    Raises ValueError for an unknown range."""
    if range_key not in RANGES_S:
        raise ValueError("range must be one of %s" % ", ".join(RANGES_S))
    seconds = RANGES_S[range_key]
    start = end = newest
    if newest is not None:
        firsts = [one["points"][0][0] for one in series if one["points"]]
        start = newest - seconds if seconds else min(firsts, default=newest)
    answers = [] if newest is None else [_series_answer(one, start, end) for one in series]
    return {"range": range_key, "from": start, "to": end, "gap_s": LONG_GAP_S,
            "dry_below_pct": reader.DRY_SOIL_PCT, "series": answers}
