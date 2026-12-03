#!/usr/bin/env python3
"""Check the offline precision comparison using the original CSV and D36 fixtures."""

import csv
import json
from pathlib import Path
import re
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from check_precision_replication import ABSENT, EXPECTED, METRICS, emit, fixture
from plot_precision_periods import make_figure
from plot_physical_precision import read_pairs
from precision_replication import summarize


PROGRAM = Path(__file__).with_name("plot_precision_periods.py")
ORIGINAL = Path(__file__).resolve().parents[1] / (
    "artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-precision/analysis/paired.csv"
)
COLUMNS = (
    ("guest_cpu_us_per_request", "Guest CPU\n(µs/echo)"),
    ("runtime_cpu_us_per_request", "Whole-runtime CPU\n(µs/echo)"),
    ("p99_us", "Intended-arrival p99\n(µs)"),
)


class PrecisionPeriodChecks(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.original = root / "original.csv"
        self.original.write_bytes(ORIGINAL.read_bytes())
        self.study = root / "repeat"
        self.schedule = self.study / "study.json"
        self.library = self.study / "client-library.json"
        self.runs = self.study / "analysis/runs.csv"
        self.pairs = self.study / "analysis/paired.csv"
        self.runs.parent.mkdir(parents=True)
        self.output = root / "periods.pdf"

    def write_fixture(self, *, only_large=False, failed_blocks=()):
        schedule, runs, pairs, library = fixture(only_large=only_large)
        pair_fields = list(pairs[0])
        for run in runs:
            if run["block"] in failed_blocks:
                run["pairing_reason"] = "block contains an invalid trial"
                if run["variant"] == "native":
                    run.update(valid="False", reason=ABSENT)
                    run.update(dict.fromkeys(METRICS, ""))
        self.schedule.write_text(json.dumps(schedule), encoding="utf-8")
        self.library.write_text(json.dumps(library), encoding="utf-8")
        emit(self.runs, runs, list(runs[0]))
        emit(self.pairs, [row for row in pairs if row["block"] not in failed_blocks], pair_fields)

    def call(self, output=None):
        return subprocess.run(
            [sys.executable, "-B", PROGRAM, self.original, self.study, output or self.output],
            capture_output=True, text=True, timeout=20,
        )

    def assert_period(self, points, bar, center, offsets, expected, marker):
        self.assertEqual(points.get_marker(), marker)
        self.assertEqual(points.get_linestyle(), "None")
        self.assertEqual(list(points.get_ydata()), expected)
        self.assertEqual(len(points.get_xdata()), len(offsets))
        for x, offset in zip(points.get_xdata(), offsets):
            self.assertAlmostEqual(x, center + offset)
        y = median(expected)
        self.assertEqual([segment.tolist() for segment in bar.get_segments()],
                         [[[center - 0.32, y], [center + 0.32, y]]])

    def assert_panels(self, later_blocks):
        with self.original.open(newline="", encoding="utf-8") as stream:
            original = {
                (int(row["size"]), int(row["block"])): row
                for row in csv.DictReader(stream) if row["variant"] == "native"
            }
        figure = make_figure(read_pairs(self.original), summarize(self.study))
        self.assertEqual(len(figure.axes), 6)
        self.assertEqual(list(figure.get_size_inches()), [11, 8.5])
        self.assertTrue({"64 B\n1,750 requests/s", "4 KiB\n6,000 requests/s"}
                        .issubset(text.get_text() for text in figure.texts))
        for row, size in enumerate((64, 4096)):
            blocks = later_blocks.get(size, ())
            later_label = (f"Later\n{len(blocks)}/6 blocks" if size in later_blocks
                           else "Later\nPayload omitted")
            for col, (metric, title) in enumerate(COLUMNS):
                with self.subTest(size=size, metric=metric):
                    axis = figure.axes[row * 3 + col]
                    self.assertEqual(axis.get_title(), title if row == 0 else "")
                    self.assertEqual([label.get_text() for label in axis.get_xticklabels()],
                                     ["Original\n5/5 blocks", later_label])
                    self.assertEqual(len(axis.lines), 3 if blocks else 2)
                    self.assertEqual(len(axis.collections), 2 if blocks else 1)
                    zero = axis.lines[0]
                    self.assertEqual(list(zero.get_ydata()), [0, 0])
                    self.assertEqual(list(zero.get_xdata()), [0, 1])
                    self.assertLess(axis.get_ylim()[0], 0)
                    self.assertGreater(axis.get_ylim()[1], 0)
                    first = [float(original[size, block][f"{metric}_delta_vs_direct"])
                             for block in range(1, 6)]
                    self.assert_period(axis.lines[1], axis.collections[0], 0,
                                       (-0.18, -0.09, 0, 0.09, 0.18), first, "o")
                    if blocks:
                        later_offsets = (-0.225, -0.135, -0.045, 0.045, 0.135, 0.225)
                        native_deltas = EXPECTED[metric][1]
                        self.assert_period(
                            axis.lines[2], axis.collections[1], 1,
                            [later_offsets[block - 1] for block in blocks],
                            [native_deltas[block - 1] for block in blocks], "^",
                        )

    def test_complete_and_partial_panel_coordinates(self):
        self.write_fixture()
        self.assert_panels({64: (1, 2, 3, 4, 5, 6), 4096: (1, 2, 3, 4, 5)})

    def test_large_only_cli_and_no_overwrite(self):
        self.write_fixture(only_large=True, failed_blocks=(2,))
        self.assert_panels({4096: (1, 3, 4, 5)})
        inputs = (self.original, self.schedule, self.library, self.runs, self.pairs)
        before = [path.read_bytes() for path in inputs]
        result = self.call()
        self.assertEqual(result.returncode, 0, result.stderr)
        pdf = self.output.read_bytes()
        self.assertTrue(pdf.startswith(b"%PDF-"))
        self.assertTrue(pdf.rstrip().endswith(b"%%EOF"))
        self.assertEqual(len(re.findall(rb"/Type\s*/Page\b", pdf)), 1)
        self.assertRegex(pdf, rb"/MediaBox\s*\[\s*0\s+0\s+792\s+612\s*\]")
        for existing in (self.output, self.original, self.pairs):
            result = self.call(existing)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("output path already exists", result.stderr)
        self.assertEqual(self.output.read_bytes(), pdf)
        self.assertEqual([path.read_bytes() for path in inputs], before)

    def test_scheduled_but_no_complete_blocks(self):
        self.write_fixture(only_large=True, failed_blocks=range(1, 7))
        self.assert_panels({4096: ()})
        result = self.call()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejects_incomplete_original(self):
        self.write_fixture()
        self.original.write_bytes(self.original.read_bytes().splitlines(keepends=True)[0])
        result = self.call()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing (size, variant, block) rows", result.stderr)
        self.assertFalse(self.output.exists())

    def test_rejects_missing_repeat_pair(self):
        self.write_fixture()
        with self.pairs.open(newline="", encoding="utf-8") as stream:
            reader = csv.DictReader(stream)
            rows = list(reader)
        emit(self.pairs, rows[1:], reader.fieldnames)
        result = self.call()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing links", result.stderr)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
