#!/usr/bin/env python3
"""Offline contract checks for the D36 summary CLI."""

import csv
import hashlib
from itertools import permutations
import json
from pathlib import Path
from statistics import median
import subprocess
import sys
import tempfile
import unittest


PROGRAM = Path(__file__).with_name("precision_replication.py")
SHA = "9a8e609313ecf2ec04c1f6d8e844c23ecf8231f8ba82384699c44dbd4bc05ac3"
RATES = {64: 1750, 4096: 6000}
ARMS = ("direct", "wrapper", "native")
BLOCK_SIZES = [(4096, 64), (64, 4096), (64, 4096), (4096, 64), (4096, 64), (64, 4096)]
ORDERS = {
    64: ("wnd", "wdn", "nwd", "ndw", "dnw", "dwn"),
    4096: ("wnd", "wdn", "dwn", "dnw", "ndw", "nwd"),
}
GUEST = "guest_cpu_us_per_request"
RUNTIME = "runtime_cpu_us_per_request"
IOKERNEL = "iokernel_cpu_us_per_request"
# Each row gives direct's levels and independently specified differences for
# native-direct, native-wrapper, and wrapper-direct in block order.
EXPECTED = {
    GUEST: ([10] * 6, [-2, 0, 1, 0, 1, -1], [-1, 0, -1, 1, 0, -1], [-1, 0, 2, -1, 1, 0]),
    RUNTIME: ([20] * 6, [-1, 0, 0, -1, 0, 2], [1, -1, 1, -1, 0, 2], [-2, 1, -1, 0, 0, 0]),
    IOKERNEL: ([200] * 6, [0, -1, 0, -1, 1, 1], [0, -2, 0, 0, 1, 0], [0, 1, 0, -1, 0, 1]),
    "achieved_rps": ([1700] * 6, [0, 0, -1, 3, 0, 2], [-2, 0, 1, -1, 0, 5], [2, 0, -2, 4, 0, -3]),
    "p99_us": ([100, 100, 100, 30, 100, 100], [0, -2, -2, 4, 0, -1], [0, 2, -4, 4, 0, -2], [0, -4, 2, 0, 0, 1]),
    "p99_from_release_us": ([95, 95, 95, 28, 95, 95], [1, -1, -3, 5, 0, -2], [2, 2, -5, 5, 0, -5], [-1, -3, 2, 0, 0, 3]),
    "p99_from_send_us": ([85, 85, 85, 18, 85, 85], [0, -1, -3, 3, 0, -2], [0, 2, -4, 3, 0, -3], [0, -3, 1, 0, 0, 1]),
}
METRICS = (*EXPECTED, "p99_shift_us")
PAIR_METRICS = tuple(f"{metric}_delta_vs_direct" for metric in METRICS)
TREATMENT = dict(purpose="performance", backend="dpdk", seed=12022026, analysis_scope="performance",
                 generator="c-poll-v1", library_sha256=SHA, pacing="spin", instrumentation="release_ns")
SUMMARY_KEYS = ("native-minus-direct", "native-minus-wrapper", "wrapper-minus-direct")
ABSENT = "client/summary.json: no such file"


def case_id(size, block, arm):
    return f"b{block}-r64-a8-s{size}-q{RATES[size]}-{arm}"


def fixture(*, only_large=False):
    schedule = dict(schema_version=1, purpose="performance", backend="dpdk", seed=12022026,
                    reps=6, warmup_seconds=5, measure_seconds=172, generator="c-poll-v1",
                    variant_order="balanced", cases=[])
    runs = []
    names = {arm[0]: arm for arm in ARMS}
    for index, sizes in enumerate(BLOCK_SIZES):
        block = index + 1
        for size in sizes:
            if size == 64 and only_large:
                continue
            rate = RATES[size]
            partial = size == 4096 and block == 6
            for initial in ORDERS[size][index]:
                arm = names[initial]
                case = dict(id=case_id(size, block, arm), size=size, registered=64, active=8,
                            rate=rate, block=block, variant=arm, warmup=5 * rate, count=172 * rate)
                schedule["cases"].append(case)
                valid = not (partial and arm == "wrapper")
                values = {}
                for metric, (direct, native, _, wrapper) in EXPECTED.items():
                    base = rate - 50 if metric == "achieved_rps" else direct[index]
                    delta = {"direct": 0, "native": native[index], "wrapper": wrapper[index]}[arm]
                    values[metric] = base + delta
                values["p99_shift_us"] = values["p99_us"] - values["p99_from_release_us"]
                run = dict(**case, **TREATMENT, **values, valid=str(valid), reason="",
                           pairing_reason="block contains an invalid trial" if partial else "")
                if not valid:
                    run.update(dict.fromkeys((*METRICS, "library_sha256", "pacing", "instrumentation"), ""))
                    run["reason"] = ABSENT
                runs.append(run)

    by_id = {row["id"]: row for row in runs}
    pairs = []
    for run in runs:
        if run["variant"] == "direct" or run["pairing_reason"]:
            continue
        direct_id = case_id(run["size"], run["block"], "direct")
        direct = by_id[direct_id]
        pair = {field: run[field] for field in schedule["cases"][0] if field != "id"}
        pair.update(TREATMENT, direct_id=direct_id, variant_id=run["id"])
        pair.update({field: run[metric] - direct[metric] for field, metric in zip(PAIR_METRICS, METRICS)})
        pairs.append(pair)
    # Deliberately shuffle the table order away from the schedule.
    return schedule, runs[::-1], pairs[::-1], dict(library_sha256=SHA)


def emit(path, rows, fields):
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


class PrecisionReplicationChecks(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.study = Path(directory.name) / "study"
        (self.study / "analysis").mkdir(parents=True)
        self.output = self.study.parent / "summary.json"
        self.schedule = self.study / "study.json"
        self.runs = self.study / "analysis/runs.csv"
        self.pairs = self.study / "analysis/paired.csv"
        self.library = self.study / "client-library.json"
        self.write_fixture()

    def write_fixture(self, *, only_large=False):
        schedule, runs, pairs, library = fixture(only_large=only_large)
        self.run_fields = list(runs[0])
        self.pair_fields = list(pairs[0])
        self.schedule.write_text(json.dumps(schedule), encoding="utf-8")
        self.library.write_text(json.dumps(library), encoding="utf-8")
        emit(self.runs, runs, self.run_fields)
        emit(self.pairs, pairs, self.pair_fields)

    def call(self, path=None):
        return subprocess.run([sys.executable, "-B", PROGRAM, self.study, path or self.output],
                              capture_output=True, text=True, timeout=10)

    def success(self):
        result = self.call()
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(self.output.read_bytes())

    def reject(self, message):
        result = self.call()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(message, result.stderr)
        self.assertFalse(self.output.exists())

    def test_signed_summaries_and_timing(self):
        report = self.success()
        self.assertEqual(report["input_sha256"], {
            path.relative_to(self.study).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (self.schedule, self.runs, self.pairs, self.library)
        })
        self.assertEqual(report["treatment"]["library_sha256"], SHA)
        self.assertEqual([setting["size"] for setting in report["settings"]], [64, 4096])
        for setting, count in zip(report["settings"], (6, 5)):
            size = setting["size"]
            self.assertEqual((setting["registered"], setting["active"], setting["rate"]),
                             (64, 8, RATES[size]))
            self.assertEqual(setting["complete_blocks"], list(range(1, count + 1)))
            self.assertEqual({tuple(entry["order"]) for entry in setting["blocks"]}, set(permutations(ARMS)))
            for block, entry in enumerate(setting["blocks"], 1):
                self.assertEqual(entry["block"], block)
                self.assertEqual("".join(arm[0] for arm in entry["order"]), ORDERS[size][block - 1])
                self.assertEqual(entry["trial_ids"], {arm: case_id(size, block, arm) for arm in ARMS})
            self.assertEqual(setting["invalid_trials"], [] if count == 6 else [
                dict(id=case_id(size, 6, "wrapper"), reason=ABSENT),
            ])
            self.assertEqual(set(setting["contrasts"]), set(SUMMARY_KEYS))
            joint = ((2 if count == 6 else 1, 1), (3 if count == 6 else 2, 0), (2, 1))
            for index, name in enumerate(SUMMARY_KEYS, 1):
                contrast = setting["contrasts"][name]
                self.assertEqual(contrast["block_deltas"], [
                    dict(block=block, deltas={metric: series[index][block - 1] for metric, series in EXPECTED.items()})
                    for block in range(1, count + 1)
                ])
                self.assertEqual(set(contrast["metrics"]), set(EXPECTED))
                for metric, series in EXPECTED.items():
                    deltas = series[index][:count]
                    self.assertEqual(contrast["metrics"][metric], dict(
                        min=min(deltas), max=max(deltas), median=median(deltas),
                        lower=sum(x < 0 for x in deltas), equal=deltas.count(0), higher=sum(x > 0 for x in deltas),
                    ))
                self.assertEqual(contrast["joint_cpu_lower_and_intended_p99_no_higher"],
                                 dict(zip((GUEST, RUNTIME), joint[index - 1])))
            timing = setting["timing_bound_by_arm"]
            self.assertEqual(timing["direct"], dict(valid=6, passed=6, failed=0, failed_ids=[]))
            self.assertEqual(timing["wrapper"], dict(valid=count, passed=count - 1, failed=1,
                                                    failed_ids=[case_id(size, 1, "wrapper")]))
            self.assertEqual(timing["native"], dict(valid=6, passed=4, failed=2,
                                                   failed_ids=[case_id(size, b, "native") for b in (3, 6)]))

    def test_large_only_and_immutable_output(self):
        self.write_fixture(only_large=True)
        report = self.success()
        self.assertEqual([setting["size"] for setting in report["settings"]], [4096])
        saved = self.output.read_bytes()
        repeat = self.output.with_name("repeat.json")
        result = self.call(repeat)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(repeat.read_bytes(), saved)
        self.assertNotEqual(self.call().returncode, 0)
        self.assertEqual(self.output.read_bytes(), saved)

    def test_timing_absolute_and_inclusive(self):
        _, runs, pairs, _ = fixture()
        edge = {case_id(4096, 6, "native"): (39.577, 2.083),
                case_id(4096, 6, "direct"): (39.576, 2.084)}
        for run in runs:
            if run["id"] in edge:
                release, shift = edge[run["id"]]
                # At 41.66 us, the exact 5% boundary is 2.083 us.
                run.update(p99_us=41.66, p99_from_release_us=release, p99_from_send_us=39, p99_shift_us=shift)
        emit(self.runs, runs, self.run_fields)
        by_id = {run["id"]: run for run in runs}
        for pair in pairs:
            direct, variant = by_id[pair["direct_id"]], by_id[pair["variant_id"]]
            for metric in METRICS:
                pair[metric + "_delta_vs_direct"] = variant[metric] - direct[metric]
        emit(self.pairs, pairs, self.pair_fields)
        timing = self.success()["settings"][1]["timing_bound_by_arm"]
        self.assertEqual(timing["native"]["failed_ids"], [case_id(4096, 3, "native")])
        self.assertEqual(timing["direct"]["failed_ids"], [case_id(4096, 6, "direct")])

    def test_origins_and_pair_header(self):
        _, runs, pairs, _ = fixture()
        for drop in ("p99_us_delta_vs_direct", "p99_from_send_us_delta_vs_direct"):
            fields = [name for name in self.pair_fields if name != drop]
            emit(self.pairs, [{k: row[k] for k in fields} for row in pairs], fields)
            self.reject("missing columns")
        emit(self.pairs, pairs, self.pair_fields)
        for field, value, message in [
            ("p99_shift_us", 0.123, "differs from the two recorded origins"),
            ("p99_from_send_us", 10000, "contradict request timestamp order"),
        ]:
            bad_runs = [dict(row) for row in runs]
            bad_runs[0][field] = value
            emit(self.runs, bad_runs, self.run_fields)
            self.reject(message)

    def test_no_complete_blocks(self):
        _, runs, _, _ = fixture(only_large=True)
        self.write_fixture(only_large=True)
        for run in runs:
            run["pairing_reason"] = "block contains an invalid trial"
            if run["variant"] == "native":
                run.update(valid="False", reason=ABSENT)
                run.update(dict.fromkeys(METRICS, ""))
        emit(self.runs, runs, self.run_fields)
        emit(self.pairs, [], self.pair_fields)
        setting, = self.success()["settings"]
        self.assertEqual(setting["complete_blocks"], [])
        self.assertEqual(len(setting["invalid_trials"]), 7)
        for contrast in setting["contrasts"].values():
            self.assertEqual(contrast["block_deltas"], [])
            for summary in contrast["metrics"].values():
                self.assertEqual(summary, dict(median=None, min=None, max=None, lower=0, equal=0, higher=0))

    def test_schedule_and_library_validation(self):
        _, _, _, library = fixture()
        for field, bad in (("seed", 12022027), ("reps", 5), ("schema_version", True),
                           ("warmup_seconds", 4), ("measure_seconds", 171), ("generator", "python"),
                           ("backend", "tap"), ("purpose", "development"), ("variant_order", "")):
            with self.subTest(field=field):
                schedule, _, _, _ = fixture()
                schedule[field] = bad
                self.schedule.write_text(json.dumps(schedule), encoding="utf-8")
                self.reject(field)
        for field, bad in (("rate", 1750), ("active", 7), ("registered", 63), ("block", 2),
                           ("warmup", 1), ("count", 1), ("id", "arbitrary")):
            with self.subTest(case_field=field):
                schedule, _, _, _ = fixture()
                schedule["cases"][0][field] = bad
                self.schedule.write_text(json.dumps(schedule), encoding="utf-8")
                self.reject("case 1")
        for order in ("repeat-case", "reorder", "repeat-permutation", "small-only"):
            with self.subTest(order=order):
                schedule, _, _, _ = fixture()
                cases = schedule["cases"]
                if order == "repeat-case":
                    cases[1] = cases[0].copy()
                elif order == "reorder":
                    cases[0], cases[1] = cases[1], cases[0]
                elif order == "repeat-permutation":
                    # The second block's 4 KiB triplet is now in the first block's order.
                    cases[10], cases[11] = cases[11], cases[10]
                else:
                    schedule["cases"] = [case for case in cases if case["size"] == 64]
                self.schedule.write_text(json.dumps(schedule), encoding="utf-8")
                self.reject("seeded position")
        self.write_fixture()
        for raw, message in (
            (json.dumps(dict(library_sha256="b" * 64)), "D25 library"),
            (json.dumps([library]), "expected a JSON object"),
            ('{"library_sha256":"a","library_sha256":"b"}', "duplicate JSON key"),
            ('{"x":Infinity}', "nonfinite"),
            ('{"x":1e500}', "nonfinite"),
            ('{', "client-library.json"),
        ):
            with self.subTest(manifest=raw):
                self.library.write_text(raw, encoding="utf-8")
                self.reject(message)

    def test_run_validation(self):
        for field, bad, message in (
            ("id", "unscheduled", "unscheduled case"),
            ("size", 64, "size differs"),
            ("count", 0, "count differs"),
            ("seed", 7, "seed must be"),
            ("valid", "true", "expected valid="),
            ("reason", "failed", "valid run carries"),
            ("generator", "python", "generator must be"),
            ("pacing", "selector", "pacing must be"),
            ("instrumentation", "", "instrumentation must be"),
            ("library_sha256", "b" * 64, "library_sha256 must be"),
            ("p99_from_release_us", "nonnumeric", "invalid p99_from_release_us"),
            ("p99_from_send_us", "", "invalid p99_from_send_us"),
            ("p99_shift_us", "nan", "nonfinite"),
            ("achieved_rps", "inf", "nonfinite"),
            (IOKERNEL, "-1", "must be nonnegative"),
        ):
            with self.subTest(field=field):
                _, runs, _, _ = fixture()
                run = next(row for row in runs if row["size"] == 4096 and row["valid"] == "True")
                run[field] = bad
                emit(self.runs, runs, self.run_fields)
                self.reject(message)
        _, runs, _, _ = fixture()
        for damaged, message in ((runs + [runs[0]], "duplicate run"), (runs[1:], "missing canonical rows")):
            emit(self.runs, damaged, self.run_fields)
            self.reject(message)
        invalid = next(row for row in runs if row["valid"] == "False")
        invalid["reason"] = ""
        emit(self.runs, runs, self.run_fields)
        self.reject("requires a reason")
        invalid.update(reason=ABSENT, p99_shift_us="NaN")
        emit(self.runs, runs, self.run_fields)
        self.reject("nonfinite")
        self.runs.write_text("id,id\n", encoding="utf-8")
        self.reject("duplicate column names")
        self.runs.write_text(",".join(self.run_fields) + "\nshort\n", encoding="utf-8")
        self.reject("row width differs")

    def test_pair_validation(self):
        for field, bad, message in (
            ("variant_id", "unscheduled", "unscheduled case"),
            ("direct_id", case_id(4096, 5, "direct"), "cross-linked pair"),
            ("warmup", 0, "warmup differs"),
            ("analysis_scope", "development", "analysis_scope must be"),
            ("library_sha256", "b" * 64, "library_sha256 must be"),
            ("p99_us_delta_vs_direct", 800, "differs from the linked run values"),
            ("p99_shift_us_delta_vs_direct", "-inf", "nonfinite"),
        ):
            with self.subTest(field=field):
                _, _, pairs, _ = fixture()
                pairs[0][field] = bad
                emit(self.pairs, pairs, self.pair_fields)
                self.reject(message)
        _, _, pairs, _ = fixture()
        false_pair = dict(pairs[0], size=4096, rate=6000, warmup=30000, count=1032000, block=6,
                          variant="native", direct_id=case_id(4096, 6, "direct"),
                          variant_id=case_id(4096, 6, "native"))
        for damaged, message in (
            (pairs + [pairs[0]], "duplicate pair"),
            (pairs[1:], "missing links"),
            (pairs + [false_pair], "unexpected or cross-linked pair"),
        ):
            emit(self.pairs, damaged, self.pair_fields)
            self.reject(message)


if __name__ == "__main__":
    unittest.main()
