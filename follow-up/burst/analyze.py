#!/usr/bin/env python3
"""Analyze the recorded held-out Memcached burst experiment.

The raw CSV uses "ok" for a validated response and a nonempty status for
each failure. A zero timestamp means that the clock was not recorded.
"""

import argparse
from collections import Counter
import csv
import hashlib
import heapq
import json
import math
from pathlib import Path
import random
import re
from tempfile import TemporaryDirectory
from typing import NamedTuple

from make_schedule import schedule_rows


STACKS = ("linux", "junction")
GAPS = (250, 1000)
SEED_BASE = {250: 412700, 1000: 412800}
BLOCKS = tuple(range(1, 11))
ARMS = ("A", "B", "C")
CONTRASTS = (("B", "A"), ("C", "B"))
CYCLES_PER_ARM = 1000
SPACING_US = 50
PACING_NS = 10_000
SLO_NS = 200_000
EFFECT_MARGIN_NS = 10_000
BOOTSTRAP_SEED = 4126999
BOOTSTRAP_DRAWS = 50_000
SCHEDULE_HEADER = ("ordinal", "cycle", "arm", "position", "conn", "offset_ns", "key")
RAW_HEADER = SCHEDULE_HEADER + (
    "intended_ns", "release_ns", "write_ns", "completion_ns", "status",
)
RECORD_FIELDS = {
    "stack", "block", "gap_us", "seed", "epoch", "schedule", "raw",
    "schedule_sha256", "raw_sha256", "exit",
}
CELLS = tuple((stack, gap, block) for stack in STACKS for gap in GAPS for block in BLOCKS)
INF = math.inf


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate manifest field {key!r}")
        result[key] = value
    return result


def validate_manifest(manifest, directory):
    if not isinstance(manifest, dict) or manifest.keys() != {
        "schema_version", "near_us", "cycles_per_arm", "records",
    }:
        raise ValueError("expected the schema_version 1 manifest fields")
    for field, allowed in (
        ("schema_version", (1,)),
        ("near_us", (25, 50, 100)),
        ("cycles_per_arm", (CYCLES_PER_ARM,)),
    ):
        if type(manifest[field]) is not int or manifest[field] not in allowed:
            raise ValueError(f"invalid manifest {field}: expected one of {allowed}")
    if not isinstance(manifest["records"], list):
        raise ValueError("manifest records must be a list")

    records = {}
    raw_paths = set()
    pair_schedules = {}
    for number, record in enumerate(manifest["records"], 1):
        if not isinstance(record, dict) or record.keys() != RECORD_FIELDS:
            raise ValueError(f"record {number}: invalid record fields")
        stack, gap, block = (record[field] for field in ("stack", "gap_us", "block"))
        if (stack not in STACKS or type(gap) is not int or gap not in GAPS
                or type(block) is not int or block not in BLOCKS):
            raise ValueError(f"record {number}: invalid primary cell {(stack, gap, block)}")
        cell = (stack, gap, block)
        if cell in records:
            raise ValueError(f"duplicate cell {cell}")
        if type(record["seed"]) is not int or record["seed"] != SEED_BASE[gap] + block:
            raise ValueError(f"{cell}: seed does not match held-out block")
        if type(record["exit"]) is not int:
            raise ValueError(f"{cell}: exit must be an integer")
        if not isinstance(record["epoch"], str) or not record["epoch"].strip() or record["epoch"] != record["epoch"].strip():
            raise ValueError(f"{cell}: epoch must be a nonempty string without surrounding whitespace")

        for field in ("schedule", "raw"):
            path = record[field]
            if not isinstance(path, str) or not path.strip() or Path(path).is_absolute():
                raise ValueError(f"{cell}: {field} must be a nonempty relative path")
            digest = record[f"{field}_sha256"]
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
                raise ValueError(f"{cell}: malformed {field}_sha256")

        raw_path = (directory / record["raw"]).resolve()
        if raw_path in raw_paths:
            raise ValueError(f"{cell}: raw file already used by another cell")
        raw_paths.add(raw_path)
        schedule_digest = record["schedule_sha256"].lower()
        if pair_schedules.setdefault((gap, block), schedule_digest) != schedule_digest:
            raise ValueError(f"{cell}: paired stacks have different schedule hashes")
        records[cell] = record

    missing = [cell for cell in CELLS if cell not in records]
    if missing:
        raise ValueError(f"missing primary cells: {missing}")
    for stack in STACKS:
        epochs = {r["epoch"] for r in records.values() if r["stack"] == stack}
        if len(epochs) < 2:
            raise ValueError(f"{stack}: {len(epochs)} distinct recorded epoch, need at least 2")
    return records


def read_schedule(path, record, near_us):
    rows = [
        tuple(map(str, (ordinal, *row)))
        for ordinal, row in enumerate(schedule_rows(
            record["seed"], CYCLES_PER_ARM, record["gap_us"], near_us, SPACING_US,
        ))
    ]
    if len(rows) != len(ARMS) * CYCLES_PER_ARM * 9:
        raise ValueError("regenerated schedule has the wrong row count")
    expected = "".join("\t".join(row) + "\n" for row in (SCHEDULE_HEADER, *rows)).encode("ascii")
    # A trailing byte suffices to detect a file longer than the frozen schedule.
    with path.open("rb") as stream:
        recorded = stream.read(len(expected) + 1)
    if hashlib.sha256(recorded).hexdigest() != record["schedule_sha256"].lower():
        raise ValueError(f"{path}: schedule SHA-256 mismatch")
    if recorded != expected:
        raise ValueError(f"{path}: does not match regenerated schedule byte for byte")
    return rows


class Timing(NamedTuple):
    intended: int
    release: int
    write: int
    completion: int
    ok: bool


def parse_timing(fields):
    intended, release, write, completion = fields[:-1]
    if any(not clock.isdecimal() for clock in (intended, release, write, completion)):
        raise ValueError("timestamps must be nonnegative integer nanoseconds")
    intended, release, write, completion = map(int, (intended, release, write, completion))
    if max(intended, release, write, completion) >= 2**64:
        raise ValueError("timestamp outside the unsigned 64-bit range")

    status = fields[-1]
    if not status or status != status.strip() or not status.isprintable():
        raise ValueError("invalid status")
    if ((release and (not intended or release < intended))
            or (write and (not release or write < release))
            or (completion and (not write or completion < write))):
        raise ValueError("inconsistent clocks")
    ok = status == "ok"
    if ok and not completion:
        raise ValueError("ok row is missing a clock")
    return Timing(intended, release, write, completion, ok)


def hashed_lines(stream, digest):
    for line in stream:
        digest.update(line)
        yield line.decode("ascii")


def read_raw(path, record, schedule):
    digest = hashlib.sha256()
    timings = [None] * len(schedule)
    row_statuses = [None] * len(schedule)
    statuses = Counter()
    origin = None
    with path.open("rb") as stream:
        reader = csv.reader(hashed_lines(stream, digest), strict=True)
        try:
            if tuple(next(reader, ())) != RAW_HEADER:
                raise ValueError("invalid raw CSV header")
            for row in reader:
                if len(row) != len(RAW_HEADER) or not row[0].isdecimal():
                    raise ValueError("malformed raw row")
                ordinal = int(row[0])
                if ordinal >= len(schedule) or tuple(row[:len(SCHEDULE_HEADER)]) != schedule[ordinal]:
                    raise ValueError(f"raw row {ordinal} does not match schedule")
                if timings[ordinal] is not None:
                    raise ValueError(f"duplicate raw ordinal {ordinal}")
                timing = parse_timing(row[len(SCHEDULE_HEADER):])
                if timing.intended:
                    row_origin = timing.intended - int(row[5])
                    if row_origin <= 0:
                        raise ValueError("intended clock implies an invalid origin")
                else:
                    row_origin = 0
                if origin is None:
                    origin = row_origin
                if origin != row_origin:
                    raise ValueError("inconsistent intended clock origin")
                timings[ordinal] = timing
                status = row[-1]
                row_statuses[ordinal] = status
                statuses[status] += 1
        except (ValueError, csv.Error) as error:
            raise ValueError(f"{path}:{reader.line_num}: {error}") from error

    if digest.hexdigest() != record["raw_sha256"].lower():
        raise ValueError(f"{path}: raw SHA-256 mismatch")
    missing = timings.count(None)
    if missing:
        raise ValueError(f"{path}: missing {missing} raw rows")
    if statuses["ok"] != len(schedule) and record["exit"] == 0:
        raise ValueError(f"{path}: statuses disagree with recorded exit {record['exit']}")

    # Requests and responses are FIFO on each socket. Track send and response
    # order independently so a send can overlap an earlier response.
    last_clocks = {}
    rows_digest = hashlib.sha256()
    for ordinal, (row, timing, status) in enumerate(zip(schedule, timings, row_statuses)):
        conn = row[4]
        last_send, last_completion = last_clocks.get(conn, (0, 0))
        if timing.write and timing.write < last_send:
            raise ValueError(f"{path}: raw row {ordinal} reverses same-connection write order")
        if timing.release and timing.release < last_send:
            raise ValueError(f"{path}: raw row {ordinal} reverses same-connection first-attempt order")
        if timing.completion and timing.completion < last_completion:
            raise ValueError(f"{path}: raw row {ordinal} reverses same-connection completion order")
        last_clocks[conn] = (
            timing.write or timing.release or last_send, timing.completion or last_completion,
        )
        # Hash normalized rows in ordinal order. The validated fields contain
        # neither tabs nor newlines, so this encoding preserves field boundaries.
        fields = (*row, *map(str, timing[:4]), status)
        rows_digest.update(("\t".join(fields) + "\n").encode("ascii"))
    return timings, statuses, origin, rows_digest.hexdigest()


class P99:
    """Keep exactly the upper tail needed for the nearest-rank p99."""

    def __init__(self, size):
        self.size = size
        self.count = 0
        self.keep = size // 100 + 1
        self.tail = []

    def add(self, value):
        self.count += 1
        if len(self.tail) < self.keep:
            heapq.heappush(self.tail, value)
        elif value > self.tail[0]:
            heapq.heapreplace(self.tail, value)

    def value(self):
        if self.count != self.size:
            raise ValueError(f"expected {self.size} observations, got {self.count}")
        return self.tail[0]


def latency_us(value):
    return "unresolved" if value == INF else value / 1000


class Probes:
    def __init__(self, size):
        self.intended = P99(size)
        self.release = P99(size)
        self.lag = P99(size)
        self.unresolved = 0
        self.misses = 0
        self.attempted = 0
        self.paced = 0
        self.precursors = Counter()

    def add(self, from_intended, from_release, lag):
        self.intended.add(from_intended)
        self.release.add(from_release)
        self.lag.add(lag)
        self.unresolved += from_intended == INF
        self.misses += from_intended > SLO_NS
        self.attempted += lag != INF
        self.paced += lag <= PACING_NS

    def pacing_passes(self):
        return self.paced * 100 >= self.intended.size * 99

    def report(self):
        n = self.intended.size
        intended = self.intended.value()
        report = {
            "scheduled": n,
            "completed": n - self.unresolved,
            "unresolved": self.unresolved,
            "slo_misses": self.misses,
            "slo_miss_fraction": self.misses / n,
            "intended_p99_meets_200us_slo": intended <= SLO_NS,
            "intended_p99_us": latency_us(intended),
            "release_p99_us": latency_us(self.release.value()),
            "first_attempts": self.attempted,
            "first_attempt_lag_p99_us": latency_us(self.lag.value()),
            "fraction_first_attempt_lag_le_10us": self.paced / n,
            "precursor_completed_by_intended_first": "",
            "precursor_completed_after_intended_first": "",
            "precursor_unresolved": "",
            "precursor_completed_by_intended_first_fraction": "",
        }
        if self.precursors:
            report.update(
                precursor_completed_by_intended_first=self.precursors["by_first"],
                precursor_completed_after_intended_first=self.precursors["after_first"],
                precursor_unresolved=self.precursors["unresolved"],
                precursor_completed_by_intended_first_fraction=self.precursors["by_first"] / n,
            )
        return report


def probe_groups(cycles_per_arm):
    return {
        (arm, position): Probes(cycles_per_arm * (8 if position == 0 else 1))
        for arm in ARMS for position in range(9)
    }


def precursor_relation(precursor, first):
    if not precursor.ok:
        return "unresolved"
    return "by_first" if precursor.completion <= first.intended else "after_first"


def add_cell(schedule, timings, block_groups, pooled_groups):
    for start in range(0, len(schedule), 9):
        cycle, arm = str(start // 9), schedule[start][2]
        if arm not in ARMS or any(
            row[1:4] != (cycle, arm, str(position))
            for row, position in zip(schedule[start:start + 9], (-1, *range(1, 9)))
        ):
            raise ValueError(f"invalid regenerated schedule shape in cycle {cycle}")

        relation = precursor_relation(timings[start], timings[start + 1])
        block_groups[arm, 1].precursors[relation] += 1
        pooled_groups[arm, 1].precursors[relation] += 1
        for position in range(1, 9):
            timing = timings[start + position]
            lag = timing.release - timing.intended if timing.release else INF
            from_intended = timing.completion - timing.intended if timing.ok else INF
            from_release = timing.completion - timing.release if timing.ok else INF
            for groups in (block_groups, pooled_groups):
                for endpoint in (position, 0):
                    groups[arm, endpoint].add(from_intended, from_release, lag)


def arm_rows(stack, gap, block, epoch, groups):
    for (arm, position), probes in groups.items():
        endpoint = ("all", "first")[position] if position < 2 else "later"
        yield {
            "stack": stack, "gap_us": gap, "block": block, "epoch": epoch,
            "arm": arm, "endpoint": endpoint, "position": position or "",
            **probes.report(),
        }


def difference(treatment, reference):
    if treatment == reference == INF:
        return None
    return treatment - reference


def mean(values):
    if None in values:
        return None
    total = sum(values)
    # A resample containing both +infinity and -infinity is indeterminate.
    return None if math.isnan(total) else total / len(values)


def bootstrap(vectors):
    """Resample the same block indices across all stacks, gaps and clocks."""
    generator = random.Random(BOOTSTRAP_SEED)
    samples = [[] for _ in vectors]
    for _ in range(BOOTSTRAP_DRAWS):
        indices = tuple(generator.randrange(len(BLOCKS)) for _ in BLOCKS)
        for vector, sample in zip(vectors, samples):
            sample.append(mean(tuple(vector[index] for index in indices)))

    summaries = []
    for sample in samples:
        indeterminate = sample.count(None)
        if indeterminate:
            bounds = (None, None, None, None)
        else:
            sample.sort()
            # Empirical nearest-rank percentiles, including the 1/320 tails
            # for the two-sided 0.05 family-wise level over eight contrasts.
            bounds = tuple(
                sample[(len(sample) * numerator + denominator - 1) // denominator - 1]
                for numerator, denominator in ((1, 40), (39, 40), (1, 320), (319, 320))
            )
        summaries.append((*bounds, indeterminate))
    return summaries


def effect_us(value):
    if value is None:
        return "indeterminate"
    if value == INF:
        return "positive_infinity"
    if value == -INF:
        return "negative_infinity"
    return value / 1000


def finite(value):
    return value is not None and math.isfinite(value)


def threshold_flags(estimate, bounds):
    low, high = bounds
    resolved = all(finite(value) for value in (estimate, low, high))
    return {
        "practically_important_directional_effect": (
            resolved and abs(estimate) >= EFFECT_MARGIN_NS and (low > 0 or high < 0)
        ),
        "equivalent_within_10us": resolved and -EFFECT_MARGIN_NS < low <= high < EFFECT_MARGIN_NS,
    }


def effect_rows(first, pooled):
    block_rows, series, identities = [], [], []
    for stack in STACKS:
        for gap in GAPS:
            for treatment, reference in CONTRASTS:
                identity = {"stack": stack, "gap_us": gap, "contrast": f"{treatment}-{reference}"}
                identities.append((identity, treatment, reference))
                intended, release = [], []
                for block in BLOCKS:
                    treated = first[stack, gap, block, treatment]
                    control = first[stack, gap, block, reference]
                    intended.append(difference(treated[0], control[0]))
                    release.append(difference(treated[1], control[1]))
                    block_rows.append({
                        **identity, "block": block,
                        "intended_difference_us": effect_us(intended[-1]),
                        "release_difference_us": effect_us(release[-1]),
                    })
                series.extend((intended, release))

    estimates = [mean(vector) for vector in series]
    intervals = bootstrap(series)
    reports = []
    for index, (identity, treatment, reference) in enumerate(identities):
        row = dict(identity)
        for offset, clock in enumerate(("intended", "release")):
            estimate = estimates[2 * index + offset]
            low, high, simultaneous_low, simultaneous_high, indeterminate = intervals[2 * index + offset]
            row.update({
                f"{clock}_estimate_us": effect_us(estimate),
                f"{clock}_ordinary_low_us": effect_us(low),
                f"{clock}_ordinary_high_us": effect_us(high),
                f"{clock}_simultaneous_low_us": effect_us(simultaneous_low),
                f"{clock}_simultaneous_high_us": effect_us(simultaneous_high),
                f"{clock}_indeterminate_draws": indeterminate,
            })
        intended, release = estimates[2 * index:2 * index + 2]
        bounds = intervals[2 * index][2:4]
        groups = pooled[identity["stack"], identity["gap_us"]]
        row.update(
            **threshold_flags(intended, bounds),
            measured_arms_pacing_pass=all(
                groups[arm, 1].pacing_passes() for arm in (treatment, reference)
            ),
            intended_and_release_same_direction=(
                (intended > 0 and release > 0) or (intended < 0 and release < 0)
                if finite(intended) and finite(release) else "indeterminate"
            ),
            service_localization_established=False,
        )
        reports.append(row)
    return block_rows, reports


def write_csv(path, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def analyze(manifest_path, outdir):
    source = manifest_path.read_bytes()
    manifest = json.loads(source, object_pairs_hook=unique_object)
    directory = manifest_path.parent
    records = validate_manifest(manifest, directory)
    arm_metrics, run_metadata, first = [], [], {}
    timed_raw_cells, timed_row_cells = {}, {}
    pooled = {
        (stack, gap): probe_groups(CYCLES_PER_ARM * len(BLOCKS))
        for stack in STACKS for gap in GAPS
    }
    for cell in CELLS:
        stack, gap, block = cell
        record = records[cell]
        schedule = read_schedule(directory / record["schedule"], record, manifest["near_us"])
        timings, statuses, origin, rows_digest = read_raw(directory / record["raw"], record, schedule)
        raw_digest = record["raw_sha256"].lower()
        # Paired setup failures can have identical rows with no clocks.
        if origin:
            if raw_digest in timed_raw_cells:
                raise ValueError(
                    f"{cell}: timed raw SHA-256 already used by cell {timed_raw_cells[raw_digest]}"
                )
            if rows_digest in timed_row_cells:
                raise ValueError(
                    f"{cell}: validated raw rows SHA-256 already used by cell {timed_row_cells[rows_digest]}"
                )
            timed_raw_cells[raw_digest] = cell
            timed_row_cells[rows_digest] = cell
        groups = probe_groups(CYCLES_PER_ARM)
        add_cell(schedule, timings, groups, pooled[stack, gap])
        arm_metrics.extend(arm_rows(stack, gap, block, record["epoch"], groups))
        for arm in ARMS:
            probes = groups[arm, 1]
            first[stack, gap, block, arm] = probes.intended.value(), probes.release.value()
        run_metadata.append({
            **record, "schedule_sha256": record["schedule_sha256"].lower(),
            "raw_sha256": raw_digest, "raw_rows_sha256": rows_digest,
            "status_counts": dict(statuses), "intended_origin_ns": origin or None,
            "setup_unresolved": origin == 0, "run_failed": record["exit"] != 0,
        })
    for (stack, gap), groups in pooled.items():
        arm_metrics.extend(arm_rows(stack, gap, "pooled", "", groups))
    block_effects, effects = effect_rows(first, pooled)

    metadata = {
        "schema_version": 1,
        "manifest_sha256": hashlib.sha256(source).hexdigest(),
        "near_us": manifest["near_us"],
        "cycles_per_arm": CYCLES_PER_ARM,
        "spacing_us": SPACING_US,
        "blocks": list(BLOCKS),
        "bootstrap": {
            "seed": BOOTSTRAP_SEED, "draws": BOOTSTRAP_DRAWS,
            "unit": "shared matched block indices",
            "percentile_rule": "empirical nearest rank",
            "ordinary_tail": 0.025, "bonferroni_tail": 0.05 / (2 * 8),
            "indeterminate_draw_policy": "Any indeterminate draw leaves the interval indeterminate.",
        },
        "records": run_metadata,
        "scope": {
            "primary": "Mean of ten within-block first-probe intended-to-completion p99 differences.",
            "B-A": "Changes the timing of a predecessor on a different socket.",
            "C-B": "Changes the socket of a recent predecessor.",
            "sign": "A negative difference favors recent activity.",
            "p99_slo": "A 200 µs p99 is the proposed operational SLO.",
            "directional_effect": (
                "A practically important directional effect requires an absolute primary estimate "
                "of at least 10 µs with the simultaneous interval excluding zero."
            ),
            "equivalence": (
                "Equivalence within ±10 µs requires the whole simultaneous interval inside that margin."
            ),
            "pacing": (
                "Measured-arm pacing uses all scheduled first probes in each corresponding arm. "
                "At least 99% must have a first write attempted within 10 µs of intended arrival."
            ),
            "overlap": (
                "Precursor completion is compared with the intended first probe. "
                "The fraction includes all scheduled first probes in its denominator."
            ),
            "attribution": (
                "Service localization also requires the high-headroom pacing control, "
                "agreement in direction for a claimed effect, and evidence that treatment-specific "
                "release delay cannot account for it."
            ),
            "capacity": (
                "A capacity recommendation requires separate deployment measurements with "
                "at least 99% of isolated SLO-limited peak, first and overall p99 at or below "
                "200 µs, and normalized useful-work recovery of at least 0.50 core."
            ),
            "inference": "With ten blocks inference is conditional on the chosen machine and schedule.",
        },
    }
    reports = {
        "arm_metrics.csv": arm_metrics, "block_effects.csv": block_effects, "effects.csv": effects,
    }
    # Validate every cell before opening any report. Protect inputs if OUTDIR
    # happens to be the directory containing the manifest or its recordings.
    inputs = {manifest_path.resolve()}
    inputs.update(
        (directory / record[field]).resolve() for record in records.values() for field in ("raw", "schedule")
    )
    output_names = (*reports, "metadata.json")
    for filename in output_names:
        path = outdir / filename
        if path.resolve() in inputs:
            raise ValueError(f"output would overwrite an input: {path}")
        if path.is_dir():
            raise ValueError(f"output path is a directory: {path}")
    outdir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=outdir) as temp:
        staged = Path(temp)
        for filename, rows in reports.items():
            write_csv(staged / filename, rows)
        with (staged / "metadata.json").open("w", encoding="utf-8") as stream:
            json.dump(metadata, stream, indent=2, sort_keys=True, allow_nan=False)
            stream.write("\n")
        for filename in output_names:
            (staged / filename).replace(outdir / filename)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("manifest", type=Path, metavar="MANIFEST.json")
    parser.add_argument("outdir", type=Path, metavar="OUTDIR")
    args = parser.parse_args()
    try:
        analyze(args.manifest, args.outdir)
    except (OSError, ValueError) as error:
        parser.exit(2, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()
