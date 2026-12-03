#!/usr/bin/env python3
"""Synthetic fixtures for the frozen Memcached burst analyzer."""

import copy
import csv
import hashlib
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import analyze
from make_schedule import schedule_rows


ORIGIN = 2_000_000_000


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def manifest_template(cycles):
    return {
        "schema_version": 1, "cycles_per_arm": cycles, "near_us": 50,
        "records": [
            {
                "stack": stack, "gap_us": gap, "block": block,
                "seed": (412700 if gap == 250 else 412800) + block,
                "epoch": f"{stack}-epoch-{(block + 1) // 2}",
                "schedule": f"schedule-{gap}-{block}.tsv",
                "raw": f"{stack}-{gap}-{block}.csv",
                "schedule_sha256": "a" * 64, "raw_sha256": "b" * 64, "exit": 0,
            }
            for stack in ("linux", "junction")
            for gap in (250, 1000)
            for block in range(1, 11)
        ],
    }


def write_table(path, header, rows, delimiter=","):
    with path.open("w", encoding="ascii", newline="") as stream:
        writer = csv.writer(stream, delimiter=delimiter, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def write_schedule(directory, record, cycles):
    path = directory / record["schedule"]
    rows = [
        (ordinal, *row) for ordinal, row in enumerate(schedule_rows(
            record["seed"], cycles, record["gap_us"], 50, 50,
        ))
    ]
    write_table(path, analyze.SCHEDULE_HEADER, rows, "\t")
    record["schedule_sha256"] = sha256(path)
    return rows


def raw_rows(schedule, origin=ORIGIN):
    for ordinal, cycle, arm, position, conn, offset, key in schedule:
        intended = origin + offset
        lag = {"A": 9_000, "B": 4_000, "C": 10_000}[arm]
        release = intended + lag
        # Precursor completion: A and B finish by intended first, C overlaps it.
        latency = (
            {"A": 60_000, "B": 50_000, "C": 51_000}[arm] if position == -1
            else {"A": 100_000, "B": 80_000, "C": 95_000}[arm] + position
        )
        yield [ordinal, cycle, arm, position, conn, offset, key,
               intended, release, release + 200, intended + latency, "ok"]


def write_raw(directory, record, rows):
    path = directory / record["raw"]
    write_table(path, analyze.RAW_HEADER, rows)
    record["raw_sha256"] = sha256(path)
    return path


def write_fixture_runs(directory, manifest, setup_failures=()):
    for number, record in enumerate(manifest["records"]):
        schedule = write_schedule(directory, record, manifest["cycles_per_arm"])
        rows = raw_rows(schedule, origin=ORIGIN + number * 1_000_000_000)
        if record in setup_failures:
            rows = (row[:7] + [0, 0, 0, 0, "setup_failed"] for row in rows)
        write_raw(directory, record, rows)
    source = directory / "manifest.json"
    source.write_text(json.dumps(manifest), encoding="ascii")
    return source


def read_report(directory, file):
    with (directory / file).open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.directory = Path(self.tempdir.name)
        self.cycles = patch.object(analyze, "CYCLES_PER_ARM", 2)
        self.cycles.start()
        self.addCleanup(self.cycles.stop)
        self.manifest = manifest_template(2)
        self.record = self.manifest["records"][0]
        self.rows = write_schedule(self.directory, self.record, 2)
        self.raw = list(raw_rows(self.rows))
        self.schedule_path = self.directory / self.record["schedule"]
        self.schedule = analyze.read_schedule(self.schedule_path, self.record, 50)

    def read_raw(self, rows):
        path = write_raw(self.directory, self.record, rows)
        return analyze.read_raw(path, self.record, self.schedule)

    def test_manifest_requires_exact_held_out_cells(self):
        original = manifest_template(2)
        self.assertEqual(len(analyze.validate_manifest(original, self.directory)), 40)
        for error, modify in (
            ("missing primary cells", lambda records: records.pop()),
            ("duplicate cell", lambda records: records.append(records[-1])),
            ("seed does not match", lambda records: records[0].update(seed=412600)),
            ("invalid primary cell", lambda records: records[0].update(gap_us=10_000)),
            ("invalid primary cell", lambda records: records[0].update(block=True)),
            ("different schedule hashes", lambda records: records[-1].update(schedule_sha256="c" * 64)),
            ("already used", lambda records: records[1].update(raw=records[0]["raw"])),
        ):
            with self.subTest(error=error):
                manifest = copy.deepcopy(original)
                modify(manifest["records"])
                with self.assertRaisesRegex(ValueError, error):
                    analyze.validate_manifest(manifest, self.directory)

    def test_epoch_rejects_surrounding_whitespace(self):
        manifest = manifest_template(2)
        manifest["records"][0]["epoch"] += " "
        with self.assertRaisesRegex(ValueError, "surrounding whitespace"):
            analyze.validate_manifest(manifest, self.directory)

    def test_single_epoch_with_full_grid(self):
        for stack in analyze.STACKS:
            manifest = manifest_template(2)
            for record in manifest["records"]:
                if record["stack"] == stack:
                    record["epoch"] = "one-epoch"
            with self.assertRaisesRegex(ValueError, f"{stack}: 1 distinct recorded epoch"):
                analyze.validate_manifest(manifest, self.directory)

    def test_cli_rejects_missing_cells_before_report_creation(self):
        manifest = manifest_template(1000)
        manifest["records"].pop()
        source = self.directory / "manifest.json"
        source.write_text(json.dumps(manifest), encoding="ascii")
        output = self.directory / "output"
        run = subprocess.run(
            [sys.executable, "-B", str(Path(analyze.__file__)), str(source), str(output)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(run.returncode, 2)
        self.assertIn("missing primary cells", run.stderr)
        self.assertFalse(output.exists())

    def test_hash_and_bytewise_schedule_validation(self):
        recorded = self.schedule_path.read_bytes()
        self.schedule_path.write_bytes(recorded.replace(b"\n", b"\r\n", 1))
        with self.assertRaisesRegex(ValueError, "schedule SHA-256 mismatch"):
            analyze.read_schedule(self.schedule_path, self.record, 50)
        self.record["schedule_sha256"] = sha256(self.schedule_path)
        with self.assertRaisesRegex(ValueError, "byte for byte"):
            analyze.read_schedule(self.schedule_path, self.record, 50)

        self.schedule_path.write_bytes(recorded)
        self.record["schedule_sha256"] = sha256(self.schedule_path)
        with self.assertRaisesRegex(ValueError, "byte for byte"):
            analyze.read_schedule(self.schedule_path, self.record, 25)

    def test_raw_hash_and_row_identity(self):
        path = write_raw(self.directory, self.record, self.raw)
        self.record["raw_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "raw SHA-256 mismatch"):
            analyze.read_raw(path, self.record, self.schedule)
        with self.assertRaisesRegex(ValueError, "missing 1 raw rows"):
            self.read_raw(self.raw[:-1])
        with self.assertRaisesRegex(ValueError, "duplicate raw ordinal"):
            self.read_raw(self.raw + self.raw[:1])

        for column, replacement in ((1, 30), (3, 9), (4, 7), (5, 3), (6, 100)):
            changed = copy.deepcopy(self.raw)
            changed[1][column] = replacement
            with self.subTest(column=column), self.assertRaisesRegex(ValueError, "does not match schedule"):
                self.read_raw(changed)
        with self.assertRaisesRegex(ValueError, "malformed raw row"):
            self.read_raw([self.raw[0][:-1], *self.raw[1:]])

        timings, statuses, origin, _ = self.read_raw(reversed(self.raw))
        self.assertEqual(len(timings), len(self.rows))
        self.assertEqual(timings[0].intended, self.raw[0][7])
        self.assertEqual(statuses, {"ok": len(self.rows)})
        self.assertEqual(origin, ORIGIN)

    def test_clock_chain_and_intended_origin(self):
        for column, value, error in (
            (7, self.raw[1][7] - 1, "intended clock origin"),
            (8, 0, "inconsistent clocks"),
            (8, self.raw[1][7] - 1, "inconsistent clocks"),
            (9, self.raw[1][8] - 1, "inconsistent clocks"),
            (10, self.raw[1][9] - 1, "inconsistent clocks"),
            (10, 0, "missing a clock"),
            (10, -1, "nonnegative integer"),
        ):
            changed = copy.deepcopy(self.raw)
            changed[1][column] = value
            with self.subTest(column=column, value=value), self.assertRaisesRegex(ValueError, error):
                self.read_raw(changed)

    def test_fifo_uses_schedule_order_on_each_connection(self):
        precursor = next(i for i, row in enumerate(self.raw) if row[2:4] == ["C", -1])
        first = precursor + 1
        self.assertEqual(self.raw[precursor][4], self.raw[first][4])
        overlap = copy.deepcopy(self.raw)
        overlap[precursor][9:11] = [overlap[first][8], overlap[first][9] + 1]
        timings, _, _, _ = self.read_raw(reversed(overlap))
        self.assertLess(timings[first].write, timings[precursor].completion)
        self.assertLess(timings[precursor].completion, timings[first].completion)

        for error, new_write, new_completion in (
            ("completion", self.raw[precursor][9], self.raw[first][10] + 1),
            ("write", self.raw[first][9] + 1, self.raw[first][10]),
        ):
            changed = copy.deepcopy(self.raw)
            changed[precursor][9:11] = [new_write, new_completion]
            self.assertLessEqual(changed[precursor][8], new_write)
            self.assertLessEqual(new_write, new_completion)
            with self.subTest(clock=error), self.assertRaisesRegex(ValueError, f"same-connection {error} order"):
                self.read_raw(reversed(changed))

        other_socket = copy.deepcopy(self.raw)
        precursor = next(i for i, row in enumerate(other_socket) if row[2:4] == ["B", -1])
        first = precursor + 1
        self.assertNotEqual(other_socket[precursor][4], other_socket[first][4])
        other_socket[precursor][10] = other_socket[first][10] + 1
        timings, _, _, _ = self.read_raw(other_socket)
        self.assertGreater(timings[precursor].completion, timings[first].completion)

    def test_first_attempt_follows_previous_send_on_same_connection(self):
        precursor = next(i for i, row in enumerate(self.raw) if row[2:4] == ["C", -1])
        first = precursor + 1
        self.assertEqual(self.raw[precursor][4], self.raw[first][4])
        first_release = self.raw[first][8]

        for precursor_release in (first_release + 10, self.raw[precursor][8]):
            changed = copy.deepcopy(self.raw)
            changed[precursor][8:11] = [precursor_release, first_release + 20, changed[first][9] + 1]
            self.assertLess(changed[precursor][9], changed[first][9])
            self.assertLess(changed[precursor][10], changed[first][10])
            with self.subTest(precursor_release=precursor_release), self.assertRaisesRegex(
                ValueError, "same-connection first-attempt order",
            ):
                self.read_raw(reversed(changed))

        failed = copy.deepcopy(self.raw)
        failed[precursor][8:] = [first_release + 10, 0, 0, "timeout"]
        self.record["exit"] = 1
        with self.assertRaisesRegex(ValueError, "same-connection first-attempt order"):
            self.read_raw(failed)

    def test_renamed_timed_raw_copy_is_rejected(self):
        linux, junction = self.manifest["records"][0], self.manifest["records"][20]
        source = write_fixture_runs(self.directory, self.manifest)
        linux_path, junction_path = (self.directory / run["raw"] for run in (linux, junction))
        self.assertNotEqual(linux["raw_sha256"], junction["raw_sha256"])
        junction_path.write_bytes(linux_path.read_bytes())
        junction["raw_sha256"] = sha256(junction_path).upper()
        source.write_text(json.dumps(self.manifest), encoding="ascii")
        output = self.directory / "output"
        with self.assertRaisesRegex(ValueError, "timed raw SHA-256 already used"):
            analyze.analyze(source, output)
        self.assertFalse(output.exists())

    def test_reordered_timed_raw_copy_is_rejected(self):
        linux, junction = self.manifest["records"][0], self.manifest["records"][20]
        source = write_fixture_runs(self.directory, self.manifest)
        write_raw(self.directory, junction, reversed(self.raw))
        self.assertNotEqual(linux["raw_sha256"], junction["raw_sha256"])
        source.write_text(json.dumps(self.manifest), encoding="ascii")
        output = self.directory / "output"
        with self.assertRaisesRegex(ValueError, "validated raw rows SHA-256 already used"):
            analyze.analyze(source, output)
        self.assertFalse(output.exists())

    def test_identical_setup_failures_are_retained(self):
        paired = [self.manifest["records"][i] for i in (0, 20)]
        for record in paired:
            record["exit"] = 1
        source = write_fixture_runs(self.directory, self.manifest, setup_failures=paired)
        self.assertEqual(paired[0]["raw_sha256"], paired[1]["raw_sha256"])
        output = self.directory / "output"
        with patch.object(analyze, "BOOTSTRAP_DRAWS", 320):
            analyze.analyze(source, output)
        metadata = json.loads((output / "metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(metadata["records"][0]["raw_rows_sha256"], metadata["records"][20]["raw_rows_sha256"])
        for i in (0, 20):
            run = metadata["records"][i]
            self.assertTrue(run["setup_unresolved"])
            self.assertTrue(run["run_failed"])
            self.assertIsNone(run["intended_origin_ns"])
        first = [row for row in read_report(output, "arm_metrics.csv")
                 if (row["gap_us"], row["block"], row["endpoint"]) == ("250", "1", "first")]
        self.assertEqual(len(first), 6)
        for row in first:
            self.assertEqual(row["unresolved"], row["scheduled"])
            self.assertEqual(row["intended_p99_us"], "unresolved")

    def test_failed_rows_and_setup_failure_stay_in_denominators(self):
        failed = copy.deepcopy(self.raw)
        failed[1][9:] = [0, 0, "timeout"]
        with self.assertRaisesRegex(ValueError, "statuses disagree"):
            self.read_raw(failed)
        self.record["exit"] = 1
        timings, statuses, origin, _ = self.read_raw(failed)
        self.assertEqual(origin, ORIGIN)
        self.assertEqual(statuses["timeout"], 1)
        self.assertFalse(timings[1].ok)
        self.assertEqual(timings[1].release, failed[1][8])

        block, pooled = analyze.probe_groups(2), analyze.probe_groups(2)
        analyze.add_cell(self.schedule, timings, block, pooled)
        first = block[self.rows[1][2], 1].report()
        self.assertEqual((first["scheduled"], first["unresolved"], first["slo_misses"]), (2, 1, 1))
        self.assertEqual(first["intended_p99_us"], "unresolved")
        self.assertEqual(first["release_p99_us"], "unresolved")
        self.assertEqual(first["first_attempts"], 2)

        setup = [row[:7] + [0, 0, 0, 0, "setup_failed"] for row in self.raw]
        with self.assertRaisesRegex(ValueError, "inconsistent intended clock origin"):
            self.read_raw([setup[0], *failed[1:]])
        timings, statuses, origin, _ = self.read_raw(setup)
        self.assertEqual(origin, 0)
        self.assertEqual(statuses, {"setup_failed": len(self.rows)})
        block, pooled = analyze.probe_groups(2), analyze.probe_groups(2)
        analyze.add_cell(self.schedule, timings, block, pooled)
        first = block["A", 1].report()
        self.assertEqual(first["precursor_unresolved"], 2)
        self.assertEqual(first["first_attempt_lag_p99_us"], "unresolved")
        self.assertEqual(first["fraction_first_attempt_lag_le_10us"], 0)


class EstimationTests(unittest.TestCase):
    def test_nearest_rank_includes_missing_observations(self):
        for missing, expected in ((10, 989), (11, math.inf)):
            rank = analyze.P99(1000)
            for item in range(1000 - missing):
                rank.add(item)
            for _ in range(missing):
                rank.add(math.inf)
            self.assertEqual(rank.value(), expected)
            self.assertEqual(len(rank.tail), 11)
        with self.assertRaisesRegex(ValueError, "expected 1000"):
            analyze.P99(1000).value()

    def test_overlap_uses_intended_first_even_if_first_is_late_or_missing(self):
        first = analyze.Timing(100, 120, 130, 140, True)
        skipped = analyze.Timing(100, 0, 0, 0, False)
        for probe in (first, skipped):
            self.assertEqual(analyze.precursor_relation(analyze.Timing(50, 50, 50, 100, True), probe), "by_first")
            self.assertEqual(analyze.precursor_relation(analyze.Timing(50, 50, 50, 101, True), probe), "after_first")
            self.assertEqual(analyze.precursor_relation(analyze.Timing(50, 50, 50, 90, False), probe), "unresolved")

    def test_same_whole_block_draws_are_reused(self):
        # Force 2 samples of block 1, 317 of block 2, and one of block 10.
        # This separates the upper and lower simultaneous ranks from both
        # ordinary ranks, without relying on a randomly chosen fixture.
        drawn_blocks = [0, 0, *([1] * 317), 9]
        draws = (block for block in drawn_blocks for _ in range(10))

        class FixedRng:
            def __init__(self, seed):
                if seed != 4126999:
                    raise AssertionError(f"wrong seed: {seed}")

            def randrange(self, size):
                if size != 10:
                    raise AssertionError(f"must draw from ten blocks, got {size}")
                return next(draws)

        values = list(range(10))
        reversed_sign = [-value for value in values]
        with patch.object(analyze, "BOOTSTRAP_DRAWS", 320), patch.object(analyze.random, "Random", FixedRng):
            intervals = analyze.bootstrap((values, reversed_sign))
        self.assertEqual(intervals, [(1, 1, 0, 1, 0), (-1, -1, -9, 0, 0)])
        self.assertIsNone(next(draws, None))

    def test_indeterminate_and_thresholds(self):
        self.assertIsNone(analyze.difference(math.inf, math.inf))
        self.assertEqual(analyze.difference(10, math.inf), -math.inf)
        self.assertIsNone(analyze.mean((math.inf, -math.inf)))
        self.assertIsNone(analyze.mean((None, 0)))
        self.assertEqual(analyze.mean((math.inf, 0)), math.inf)
        with patch.object(analyze, "BOOTSTRAP_DRAWS", 320):
            indeterminate, positive_infinity = analyze.bootstrap(([None] * 10, [math.inf] * 10))
        self.assertEqual(indeterminate, (None, None, None, None, 320))
        self.assertEqual(positive_infinity, (math.inf,) * 4 + (0,))
        for estimate, bounds, directional, equivalent in (
            (-10_000, (-13_000, -5_000), True, False),
            (10_000, (5_000, 13_000), True, False),
            (-20_000, (-30_000, 0), False, False),
            (0, (-9_999, 9_999), False, True),
            (0, (-10_000, 9_999), False, False),
            (-math.inf, (-math.inf, -math.inf), False, False),
            (None, (None, None), False, False),
        ):
            flags = analyze.threshold_flags(estimate, bounds)
            self.assertEqual(flags["practically_important_directional_effect"], directional)
            self.assertEqual(flags["equivalent_within_10us"], equivalent)

    def test_full_report_shape_sign_and_clock_sensitivity(self):
        self.assertEqual(analyze.CYCLES_PER_ARM, 1000)
        self.assertEqual(analyze.BOOTSTRAP_DRAWS, 50_000)
        with tempfile.TemporaryDirectory() as tmp, patch.object(analyze, "CYCLES_PER_ARM", 2):
            directory = Path(tmp)
            manifest = manifest_template(2)
            setup_failure = manifest["records"][-1]
            setup_failure["exit"] = 1
            # The recorder can encounter extra bytes after validating all responses.
            manifest["records"][0]["exit"] = 2
            source = write_fixture_runs(directory, manifest, setup_failures=(setup_failure,))
            output = directory / "output"
            analyze.analyze(source, output)

            arms = read_report(output, "arm_metrics.csv")
            self.assertEqual(len(arms), (40 + 4) * 3 * 9)
            completed_run = [row for row in arms if (row["stack"], row["gap_us"], row["block"])
                             == ("linux", "250", "1")]
            self.assertEqual(len(completed_run), 27)
            for row in completed_run:
                self.assertEqual(row["completed"], row["scheduled"])
            pooled_c = next(
                row for row in arms
                if (row["block"], row["arm"], row["endpoint"]) == ("pooled", "C", "first")
            )
            self.assertEqual(pooled_c["scheduled"], "20")
            self.assertEqual(pooled_c["precursor_completed_after_intended_first"], "20")
            self.assertEqual(pooled_c["fraction_first_attempt_lag_le_10us"], "1.0")
            self.assertEqual(pooled_c["release_p99_us"], "85.001")
            self.assertEqual(pooled_c["intended_p99_us"], "95.001")
            pooled_b = next(
                row for row in arms
                if (row["block"], row["arm"], row["endpoint"]) == ("pooled", "B", "first")
            )
            self.assertEqual(pooled_b["precursor_completed_by_intended_first_fraction"], "1.0")

            blocks = read_report(output, "block_effects.csv")
            effects = read_report(output, "effects.csv")
            self.assertEqual(len(blocks), 80)
            self.assertEqual(len(effects), 8)
            for row in blocks:
                if (row["stack"], row["gap_us"], row["block"]) == ("junction", "1000", "10"):
                    self.assertEqual(row["intended_difference_us"], "indeterminate")
                    self.assertEqual(row["release_difference_us"], "indeterminate")
                    continue
                self.assertEqual(float(row["intended_difference_us"]), {"B-A": -20, "C-B": 15}[row["contrast"]])
            for row in effects:
                self.assertEqual(row["service_localization_established"], "False")
                if (row["stack"], row["gap_us"]) == ("junction", "1000"):
                    self.assertEqual(row["intended_estimate_us"], "indeterminate")
                    self.assertEqual(row["intended_simultaneous_low_us"], "indeterminate")
                    self.assertEqual(row["practically_important_directional_effect"], "False")
                    self.assertEqual(row["measured_arms_pacing_pass"], "False")
                    continue
                contrast = row["contrast"]
                intended = {"B-A": -20, "C-B": 15}[contrast]
                release = {"B-A": -15, "C-B": 9}[contrast]
                self.assertEqual(float(row["intended_estimate_us"]), intended)
                self.assertEqual(float(row["release_estimate_us"]), release)
                self.assertEqual(float(row["intended_simultaneous_low_us"]), intended)
                self.assertEqual(float(row["release_ordinary_high_us"]), release)
                self.assertEqual(row["practically_important_directional_effect"], "True")
                self.assertEqual(row["measured_arms_pacing_pass"], "True")
                self.assertEqual(row["intended_and_release_same_direction"], "True")

            metadata = json.loads((output / "metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["manifest_sha256"], sha256(source))
            self.assertEqual(metadata["bootstrap"]["draws"], 50_000)
            self.assertEqual(metadata["records"][0]["exit"], 2)
            self.assertTrue(metadata["records"][0]["run_failed"])
            self.assertFalse(metadata["records"][0]["setup_unresolved"])
            self.assertEqual(metadata["records"][0]["status_counts"], {"ok": 54})
            self.assertFalse(metadata["records"][1]["run_failed"])
            self.assertTrue(metadata["records"][-1]["run_failed"])
            self.assertTrue(metadata["records"][-1]["setup_unresolved"])
            self.assertIsNone(metadata["records"][-1]["intended_origin_ns"])
            self.assertEqual(
                [record["raw_sha256"] for record in metadata["records"]],
                [record["raw_sha256"] for record in manifest["records"]],
            )


if __name__ == "__main__":
    unittest.main()
