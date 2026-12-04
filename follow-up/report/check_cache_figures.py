"""Offline checks for the high-rate Memcached figure inputs and outputs."""

import csv
import hashlib
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import cache_figures as cache
from matplotlib.colors import to_rgba


LOADS = (10_000, 25_000, 50_000)
SEEDS = tuple(range(92051, 92056))
TRACE_PATH = "runs/usr-diagnostic-r25000-s93001/diagnostic.json"


def row(phase, rate, mode, *, seed=89401, shards=8, **updates):
    return {
        "tag": f"usr-{phase}-r{rate}-s{seed}-n{shards}-{mode}",
        "mode": mode,
        "rate": rate,
        "seed": seed,
        "shards": shards,
        "scheduled_ops": rate * 8 + seed % 100,
        "achieved": rate * 0.999,
        "offered": rate,
        "p99_us": 180,
        "pacing": 0.99,
        "errors": 0,
        "timeouts": 0,
        "external_ok": "True",
        "qualifies": "1",
        "clean": "true",
        "service_cores": 0.5,
        "poll_cores": 1.0,
        "control_cores": 0.0,
        "cpu_error": "",
        "cpu_covered_seconds": 7.25,
        **updates,
    }


def curve_rows():
    rows = [
        row("cal", 10_000, "stock", offered=9_500, achieved=8_250, p99_us=205, qualifies="False"),
        row("cal", 10_000, "native", offered=9_500, achieved=8_250,
            pacing=0.98, qualifies="0", clean="false"),
        row("cal", 25_000, "stock", offered=24_000, achieved=20_500, service_cores=None),
        row("cal", 25_000, "native", offered=24_000, achieved=21_750, poll_cores=None),
        row("cal", 50_000, "stock"),
        row("cal", 50_000, "native", pacing=0.98, external_ok="false", qualifies="false", clean="false"),
        row("cal", 100_000, "stock", offered=95_000, achieved=83_500,
            pacing=0.96, qualifies="false", clean="false"),
        row("cal", 100_000, "native", offered=95_000, achieved=83_500,
            pacing=0.97, qualifies="false", clean="false"),
        row("cal", 120_000, "native"),
        row("cal", 150_000, "stock"),
        row("cal", 150_000, "native", pacing=0.95, qualifies="false", clean="false"),
        row("cal", 200_000, "stock"),
        row("cal", 200_000, "native", pacing=0.94, qualifies="false", clean="false"),
    ]
    for mode in ("stock", "native"):
        rows.extend([
            row("cal", 60_000, mode, shards=16),
            row("cal", 90_000, mode, seed=101),
            row("head", 70_000, mode),
        ])
    for rate in LOADS:
        for i, seed in enumerate(SEEDS):
            stock_cpu = 0.5 + i * 0.125
            native_cpu = stock_cpu + (i + 1) * 0.125
            stock_p99 = 150 + i * 2
            stock = row("held", rate, "stock", seed=seed, p99_us=stock_p99,
                        service_cores=None if rate == LOADS[0] and i == 1 else stock_cpu)
            native = row("held", rate, "native", seed=seed, p99_us=stock_p99 + i + 1,
                         achieved=rate * 0.999 + i + 2, poll_cores=1.0 + i * 0.03125,
                         service_cores=None if rate == LOADS[0] and i == 0 else native_cpu)
            if (rate, seed) == (25_000, 92051):
                native.update(pacing=0.98, qualifies="false", clean="false")
            if (rate, seed) == (25_000, 92052):
                stock.update(errors=1, qualifies="false", clean="false")
            if (rate, seed) == (25_000, 92053):
                native.update(pacing=0.98, qualifies="false", clean="false")
            rows.extend((stock, native))
    return rows


def evidence_path(row, filename):
    return f"runs/{row['tag']}/{filename}"


def group_evidence(row, *, shard_failed=False):
    return {
        "complete": not shard_failed,
        "command": ["group.py", row["tag"]],
        "shards": [{"shard": i, "exit": int(shard_failed and i == 0)} for i in range(row["shards"])],
    }


def score_evidence(row):
    scheduled = row["scheduled_ops"] * 3 // 2
    return {
        "group_sha256": row["evidence"],
        "ordinary_physical": True,
        "fixed_shape": True,
        "measured_scheduled": row["scheduled_ops"],
        "total_scheduled": scheduled,
        "total_validated": scheduled,
        "failure_count": row["errors"] + row["timeouts"],
        "errors": row["errors"],
        "timeouts": row["timeouts"],
        "external_ok": True,
        "achieved_ops_s": row["achieved"],
        "realized_offered_ops_s": row["offered"],
        "write_within_20us": row["pacing"],
        "latency_us": {"0.99": row["p99_us"]},
    }


def trace():
    # One wait has a positive receive that reaches no command end.
    # Another wait contains unrelated or terminal slots, reaching the cap
    # with fewer than eight positive sockets. A third cap wait is terminal only.
    return {
        "waits": 4,
        "waits_at_cap": 3,
        "positive_waits_at_cap": 2,
        "positive_socket_hist": {"1": 2, "2": 1, "8": 1},
        "complete_command_hist": {"0": 1, "1": 1, "2": 1, "7": 1},
        "complete_command_peer_hist": {"0": 1, "1": 2, "2": 1},
        "commands": 10,
        "measured_commands": 6,
        "scheduled_measured_commands": 80,
        "measured_coverage": 0.075,
        "captured_command_intended_ns": [3_900_000_000, 11_900_000_000],
    }


class CacheFiguresTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="cache-figures-")
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.root = self.work / "cache"
        self.out = self.work / "figures"
        self.curves = self.root / "analysis/curves.csv"
        self.curves.parent.mkdir(parents=True)
        self.plan = "held-plan.json"
        self.rows = curve_rows()
        self.evidence_sources = []
        for arm in self.rows:
            if arm["tag"] in (
                "usr-cal-r10000-s89401-n8-native",
                "usr-cal-r100000-s89401-n8-stock",
                "usr-cal-r100000-s89401-n8-native",
                "usr-held-r25000-s92051-n8-native",
            ):
                self.add_evidence(arm)
            if arm["tag"] == "usr-cal-r150000-s89401-n8-native":
                self.add_evidence(arm, shard_failed=True)
            if arm["tag"] == "usr-cal-r200000-s89401-n8-native":
                self.add_evidence(arm, missing_score=True)
        self.write_plan()
        self.write_curves()
        self.write_json(TRACE_PATH, trace())

    def write_curves(self, *, include_evidence=True, include_duration=True):
        fields = list(cache.FIELDS)
        if include_evidence:
            fields.append("evidence")
        if include_duration:
            fields.append("cpu_covered_seconds")
        with self.curves.open("w", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(
                file, fields, extrasaction="raise" if include_evidence and include_duration else "ignore"
            )
            writer.writeheader()
            writer.writerows(self.rows)

    def write_json(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def add_evidence(self, arm, *, shard_failed=False, missing_score=False):
        group = evidence_path(arm, "client/group.json")
        self.write_json(group, group_evidence(arm, shard_failed=shard_failed))
        arm["evidence"] = hashlib.sha256((self.root / group).read_bytes()).hexdigest()
        self.evidence_sources.append(group)
        if not shard_failed and not missing_score:
            score = evidence_path(arm, "score.json")
            self.write_json(score, score_evidence(arm))
            self.evidence_sources.append(score)

    def write_plan(self, loads=LOADS, seeds=SEEDS):
        self.write_json(self.plan, {"loads": list(reversed(loads)), "seeds": list(reversed(seeds))})

    def run_display(self, out=None):
        return cache.generate(self.root, self.out if out is None else out)

    def test_outputs_and_statistics(self):
        no_cpu = next(row for row in self.rows if row["tag"] == "usr-held-r50000-s92051-n8-stock")
        no_cpu.update(cpu_error="clock bounds unavailable")
        self.write_curves()

        display = self.run_display()
        calibration = display["calibration"]
        self.assertEqual([pair["rate"] for pair in calibration["pairs"]], [10_000, 25_000, 100_000])
        self.assertEqual([(item["rate"], item["reason"]) for item in calibration["excluded"]], [
            (50_000, "integrity_failed"), (120_000, "unmatched"),
            (150_000, "integrity_failed"), (200_000, "integrity_unknown"),
        ])
        for index, status, reason in (
            (0, "failed", "protocol checks failed"),
            (2, "failed", "client shard exit failed"),
            (3, "unknown", "missing score.json"),
        ):
            arm = calibration["excluded"][index]["arms"]["native"]
            self.assertFalse(arm["pacing_ok"])
            self.assertFalse(arm["clean"])
            self.assertEqual(arm["integrity_status"], status)
            self.assertEqual(arm["integrity_reason"], reason)
        for mode in ("stock", "native"):
            slow = calibration["pairs"][2][mode]
            self.assertFalse(slow["clean"])
            self.assertFalse(slow["pacing_ok"])
            self.assertEqual(slow["integrity_status"], "verified")
            self.assertEqual(slow["integrity_sources"], [
                evidence_path(slow, "client/group.json"), evidence_path(slow, "score.json"),
            ])
        stock = calibration["arms"]["stock"]
        self.assertEqual((stock["qualified"], stock["pacing_ok"]), (1, 2))
        self.assertEqual(stock["integrity_counts"], {"failed": 0, "unknown": 0, "verified": 3})
        self.assertEqual(stock["metrics"]["service_cores"], {"n": 2, "total": 3, "mean": 0.5, "sd": 0})
        self.assertIsNone(calibration["pairs"][1]["native"]["poll_cores"])
        self.assertEqual(calibration["pairs"][1]["native"]["control_cores"], 0)

        held = display["held"]
        self.assertEqual(held["loads"], list(LOADS))
        self.assertEqual(held["seeds"], list(SEEDS))
        self.assertEqual(held["shards"], 8)
        first, second, third = held["results"]
        self.assertEqual([pair["seed"] for pair in first["pairs"]], list(SEEDS))
        self.assertEqual([p["difference"]["p99_us"] for p in first["pairs"]], [1, 2, 3, 4, 5])
        self.assertEqual(first["paired"]["p99_us"], {"n": 5, "total": 5, "mean": 3, "sd": math.sqrt(2.5)})
        self.assertAlmostEqual(first["paired"]["achieved"]["mean"], 4)
        self.assertEqual(first["arms"]["stock"]["metrics"]["service_cores"]["n"], 4)
        self.assertEqual(first["arms"]["native"]["metrics"]["service_cores"]["n"], 4)
        self.assertEqual(first["paired"]["service_cores"], {"n": 3, "total": 5, "mean": 0.5, "sd": 0.125})
        self.assertIsNone(first["pairs"][0]["difference"]["service_cores"])
        self.assertEqual(first["paired"]["poll_cores"]["n"], 5)
        self.assertEqual(first["paired"]["control_cores"]["mean"], 0)
        self.assertEqual(second["arms"]["native"]["qualified"], 3)
        self.assertEqual(second["arms"]["native"]["integrity_counts"], {"failed": 0, "unknown": 1, "verified": 4})
        self.assertEqual([pair["seed"] for pair in second["pairs"]], list(SEEDS))
        self.assertFalse(second["pairs"][0]["pacing_ok"])
        self.assertEqual(second["pairs"][0]["integrity_status"], "verified")
        self.assertFalse(second["pairs"][0]["native"]["clean"])
        self.assertTrue(second["pairs"][1]["pacing_ok"])
        self.assertEqual(second["pairs"][1]["integrity_status"], "failed")
        self.assertEqual(second["pairs"][1]["stock"]["integrity_reason"], "protocol checks failed")
        self.assertFalse(second["pairs"][2]["pacing_ok"])
        self.assertEqual(second["pairs"][2]["integrity_status"], "unknown")
        self.assertEqual(second["pairs"][2]["native"]["integrity_status"], "unknown")
        self.assertEqual(second["paired"]["p99_us"]["n"], 5)
        self.assertIsNone(third["pairs"][0]["stock"]["service_cores"])
        self.assertIsNone(third["pairs"][0]["difference"]["poll_cores"])

        captured, = display["diagnostics"]
        self.assertEqual(captured["waits"], 4)
        self.assertEqual(captured["positive_waits_at_cap"], 2)
        self.assertEqual(captured["waits_at_cap"], 3)
        self.assertEqual(captured["fraction_at_cap"], 0.5)
        self.assertEqual(captured["commands_per_wait"], 2.5)
        self.assertEqual(captured["measured_coverage"], 6 / 80)
        self.assertEqual(captured["complete_command_peer_hist"]["0"], 1)
        self.assertNotIn("0", captured["positive_socket_hist"])
        self.assertEqual(captured["complete_command_peer_hist"]["1"], 2)
        self.assertEqual(captured["captured_command_intended_ns"], [3_900_000_000, 11_900_000_000])

        inputs = ("analysis/curves.csv", self.plan, TRACE_PATH, *self.evidence_sources)
        self.assertEqual(display["source_sha256"], {
            name: hashlib.sha256((self.root / name).read_bytes()).hexdigest() for name in inputs
        })
        again = self.work / "again"
        self.run_display(again)
        for name in ("cache-curves.pdf", "cache-held.pdf", "cache-batches.pdf", "cache-display.json"):
            output = (self.out / name).read_bytes()
            self.assertEqual(output, (again / name).read_bytes())
            if name.endswith(".pdf"):
                self.assertTrue(output.startswith(b"%PDF-"))
        self.assertEqual(json.loads((self.out / "cache-display.json").read_text()), display)

    def test_cpu_sampling_durations(self):
        durations = {
            "usr-cal-r10000-s89401-n8-stock": 7.507,
            "usr-cal-r10000-s89401-n8-native": 7.007,
            "usr-cal-r25000-s89401-n8-stock": None,
            "usr-cal-r50000-s89401-n8-stock": 6.0,  # Excluded by integrity.
            "usr-cal-r100000-s89401-n8-stock": 8.0,  # CPU unavailable.
            "usr-held-r10000-s92051-n8-stock": 7.625,
            "usr-held-r10000-s92051-n8-native": 6.875,  # Contributes only poller CPU.
            "usr-held-r10000-s92052-n8-stock": None,
            "usr-held-r50000-s92051-n8-native": 8.0,  # No paired CPU difference.
        }
        for arm in self.rows:
            arm["cpu_covered_seconds"] = durations.get(arm["tag"], 7.25)
            if arm["tag"] in ("usr-cal-r100000-s89401-n8-stock", "usr-held-r50000-s92051-n8-stock"):
                arm["cpu_error"] = "CPU rates unavailable"
        self.write_curves()

        captions = {}

        def inspect(fig, out, name):
            captions[name] = [text.get_text().splitlines()[0] for text in fig.texts]
            cache.plt.close(fig)

        with patch.object(cache, "publish", side_effect=inspect):
            self.run_display()
            self.assertIn("Foreground and poller CPU sampled for 7.007–7.507 s per run within the 8 s window. "
                          "Duration unavailable for 1/5 runs.", captions["cache-curves"])
            self.assertIn("Foreground and poller CPU sampled for 6.875–7.625 s per run within the 8 s window. "
                          "Duration unavailable for 1/28 runs.", captions["cache-held"])

            display = json.loads((self.out / "cache-display.json").read_text())
            low, middle, high = display["calibration"]["pairs"]
            self.assertEqual(low["stock"]["cpu_covered_seconds"], 7.507)
            self.assertEqual(low["native"]["cpu_covered_seconds"], 7.007)
            self.assertIsNone(middle["stock"]["cpu_covered_seconds"])
            self.assertEqual(high["stock"]["cpu_covered_seconds"], 8.0)
            held = display["held"]["results"][0]["pairs"]
            self.assertEqual(held[0]["stock"]["cpu_covered_seconds"], 7.625)
            self.assertEqual(held[0]["native"]["cpu_covered_seconds"], 6.875)
            self.assertIsNone(held[1]["stock"]["cpu_covered_seconds"])

            self.write_curves(include_duration=False)
            display = self.run_display()
            self.assertIsNone(display["calibration"]["pairs"][0]["stock"]["cpu_covered_seconds"])
            self.assertIn("CPU sampling duration unavailable for all 5 contributing runs.", captions["cache-curves"])
            self.assertIn("CPU sampling duration unavailable for all 28 contributing runs.", captions["cache-held"])

    def test_marker_and_histogram_geometry(self):
        def inspect(fig, out, name):
            if name == "cache-curves":
                captions = "\n".join(text.get_text() for text in fig.texts)
                self.assertIn("Scheduled offered rate (kops/s)", captions)
                self.assertIn("10 kops/s (libevent only)", captions)
                self.assertIn("Missing samples (libevent/native)   p99 0/0   foreground 1/0   poller 0/1", captions)
                self.assertIn("full writes within 20 µs of intended arrival", captions)
                panels = (
                    ("Achieved validated\nthroughput (kops/s)", (8.25, 20.5, 83.5), (8.25, 21.75, 83.5)),
                    ("Intended-arrival p99 (µs)", (205, 180, 180), (180, 180, 180)),
                    ("Foreground CPU (cores)", (0.5, None, 0.5), (0.5, 0.5, 0.5)),
                    ("Poller CPU (cores)", (1.0, 1.0, 1.0), (1.0, None, 1.0)),
                )
                for ax, (label, stock_y, native_y) in zip(fig.axes, panels, strict=True):
                    self.assertEqual(ax.get_subplotspec().get_gridspec().get_geometry(), (2, 2))
                    self.assertEqual(ax.get_ylabel(), label)
                    # Stock at 10k misses the latency target but meets the pacing gate.
                    arms = ((stock_y, cache.BLUE, (True, True, False)),
                            (native_y, cache.GREEN, (False, True, False)))
                    expected = [(rate, value, to_rgba(color), paced) for values, color, flags in arms
                                for rate, value, paced in zip((10, 25, 100), values, flags)
                                if value is not None]
                    self.assertEqual(len(ax.collections), len(expected))
                    for mark, (rate, value, color, paced) in zip(ax.collections, expected):
                        self.assertEqual(tuple(mark.get_offsets()[0]), (rate, value))
                        self.assertEqual(tuple(mark.get_edgecolors()[0]), color)
                        self.assertEqual(tuple(mark.get_facecolors()[0]), color if paced else ax.get_facecolor())
                stock, native = (fig.axes[0].collections[index] for index in (0, 3))
                self.assertNotEqual(len(stock.get_paths()[0].vertices), len(native.get_paths()[0].vertices))
                self.assertGreater(native.get_sizes()[0], stock.get_sizes()[0])
                self.assertGreater(stock.get_zorder(), native.get_zorder())
                target, = fig.axes[1].lines
                self.assertEqual(list(target.get_ydata()), [200, 200])
                self.assertEqual(target.get_linestyle(), "--")
                self.assertEqual([text.get_text() for text in fig.legends[0].get_texts()],
                                 ["Ordinary libevent", "Native", "Pacing ≥99%", "Pacing <99%", "200 µs service target"])
            if name == "cache-held":
                # The first three seeds at the second load show each integrity state.
                points = [line for line in fig.axes[0].lines if line.get_zorder() == 3]
                self.assertEqual(len(points), 15)
                self.assertEqual(points[5].get_marker(), "o")
                self.assertEqual(points[5].get_markerfacecolor(), "none")
                self.assertEqual(points[6].get_marker(), "X")
                self.assertEqual(points[6].get_markerfacecolor(), cache.GREY)
                self.assertEqual(points[7].get_marker(), "^")
                self.assertEqual(points[7].get_markerfacecolor(), "none")
            if name == "cache-batches":
                receives, completing = fig.axes[0].containers
                self.assertEqual(len(receives), 8)
                self.assertEqual(len(completing), 9)
                self.assertEqual(receives[0].get_height(), 0.5)
                self.assertEqual(completing[0].get_height(), 0.25)
                self.assertEqual(completing[1].get_height(), 0.5)
                self.assertEqual(completing[7].get_height(), 0)
            cache.plt.close(fig)

        with patch.object(cache, "publish", side_effect=inspect) as publish:
            self.run_display()
            self.assertEqual([call.args[2] for call in publish.call_args_list],
                             ["cache-curves", "cache-calibration-talk", "cache-held", "cache-batches"])

    def test_unclean_run_with_passing_pacing_and_protocol_checks(self):
        self.rows[0].update(clean="false")
        self.write_curves()
        calibration, excluded = cache.calibration_pairs(cache.read_curves(self.root, {}))
        self.assertNotIn(10_000, [pair["rate"] for pair in calibration])
        stock = excluded[0]["arms"]["stock"]
        self.assertTrue(stock["pacing_ok"])
        self.assertEqual(stock["integrity_status"], "failed")
        self.assertEqual(stock["integrity_reason"], "unspecified producer check failed")

    def test_slow_integrity_checks_score_provenance_and_non_pacing_gates(self):
        slow = self.rows[1]
        group_path = evidence_path(slow, "client/group.json")
        score_path = evidence_path(slow, "score.json")
        original_score = score_evidence(slow)
        for changes, status, reason in (
            ({"group_sha256": "0" * 64}, "unknown", "score.json group SHA-256"),
            ({"write_within_20us": 0.97}, "unknown", "write_within_20us disagrees"),
            ({"fixed_shape": "true"}, "unknown", "invalid fixed_shape"),
            ({"ordinary_physical": False}, "failed", "ordinary physical profile failed"),
            ({"fixed_shape": False}, "failed", "fixed workload shape failed"),
            ({"total_validated": original_score["total_scheduled"] - 1},
             "failed", "whole-epoch validation failed"),
        ):
            with self.subTest(changes=changes):
                self.write_json(score_path, {**original_score, **changes})
                hashes = {}
                _, excluded = cache.calibration_pairs(cache.read_curves(self.root, hashes))
                self.assertEqual(excluded[0]["rate"], 10_000)
                arm = excluded[0]["arms"]["native"]
                self.assertEqual(arm["integrity_status"], status)
                self.assertIn(reason, arm["integrity_reason"])
                self.assertEqual(arm["integrity_sources"], [group_path, score_path])
                self.assertEqual(hashes[score_path], hashlib.sha256((self.root / score_path).read_bytes()).hexdigest())

        self.write_json(group_path, group_evidence(slow, shard_failed=True))
        _, excluded = cache.calibration_pairs(cache.read_curves(self.root, {}))
        arm = excluded[0]["arms"]["native"]
        self.assertEqual(arm["integrity_status"], "unknown")
        self.assertIn("group.json SHA-256 disagrees", arm["integrity_reason"])
        self.assertEqual(arm["integrity_sources"], [group_path])

    def test_curves_without_optional_evidence_column(self):
        self.write_curves(include_evidence=False)
        pairs, excluded = cache.calibration_pairs(cache.read_curves(self.root, {}))
        self.assertEqual([pair["rate"] for pair in pairs], [25_000])
        arm = excluded[0]["arms"]["native"]
        self.assertEqual(arm["integrity_status"], "unknown")
        self.assertEqual(arm["integrity_reason"], "missing or invalid CSV group SHA-256")
        self.assertEqual(arm["integrity_sources"], [])

    def test_rejects_invalid_csv(self):
        invalid = (
            ({"mode": "native"}, "disagrees"),
            ({"seed": 92051}, "disagrees"),
            ({"external_ok": "nope"}, "expected true, false"),
            ({"clean": ""}, "expected true, false"),
            ({"qualifies": "not false"}, "expected true, false"),
            ({"pacing": 1.1}, "between 0 and 1"),
            ({"pacing": 0.98}, "clean conflicts with pacing"),
            ({"poll_cores": "NaN"}, "finite nonnegative"),
            ({"cpu_covered_seconds": -1}, "cpu_covered_seconds: expected a finite nonnegative number"),
        )
        original = self.rows[0]
        for changes, message in invalid:
            with self.subTest(changes=changes):
                self.rows[0] = {**original, **changes}
                self.write_curves()
                with self.assertRaisesRegex(ValueError, message):
                    self.run_display()
                self.assertFalse(self.out.exists())

    def test_rejects_missing_unexpected_and_mismatched_held_rows(self):
        original = self.rows[:]
        stock = row("held", 50_000, "stock", seed=92055)
        stock_tag = stock["tag"]
        native_tag = row("held", 50_000, "native", seed=92055)["tag"]
        two_arm_replacement = [
            row("held", 50_000, r["mode"], seed=92055, shards=12)
            if r["tag"] in (stock_tag, native_tag) else r
            for r in original
        ]
        variants = [
            ([r for r in original if r["tag"] != stock["tag"]], "incomplete held cells"),
            (original + [row("held", 100_000, "stock", seed=92055)], "unexpected or duplicate held cell"),
            (original + [row("held", 50_000, "stock", seed=89401)], "unexpected or duplicate held cell"),
            (original + [row("held", 50_000, "stock", seed=92055, shards=16)], "expected 8 ordinary shards"),
            (original + [stock], "duplicate run tag"),
            (two_arm_replacement, "expected 8 ordinary shards"),
        ]
        for row_with_mismatch, message in (
            (row("held", 50_000, "stock", seed=92055, shards=16), "expected 8 ordinary shards"),
            ({**stock, "scheduled_ops": stock["scheduled_ops"] - 1}, "mismatched scheduled_ops"),
            ({**stock, "offered": stock["offered"] - 1}, "mismatched offered"),
        ):
            variants.append(([row_with_mismatch if r["tag"] == stock["tag"] else r for r in original], message))
        for rows, message in variants:
            with self.subTest(message=message):
                self.rows = rows
                self.write_curves()
                with self.assertRaisesRegex(ValueError, message):
                    self.run_display()

    def test_rejects_invalid_plans_and_traces(self):
        self.write_plan(seeds=[89401, *SEEDS[1:]])
        with self.assertRaisesRegex(ValueError, "fresh held seeds"):
            self.run_display()
        self.write_plan(loads=[10_000, 10_000, 25_000])
        with self.assertRaisesRegex(ValueError, "three distinct"):
            self.run_display()
        self.write_plan()
        for changes, message in (
            ({"waits": 5}, "positive wait count"),
            ({"positive_waits_at_cap": 4}, "inconsistent positive waits"),
            ({"measured_coverage": 0.75}, "disagrees with measured/scheduled"),
            ({"complete_command_peer_hist": {"4": 2, "0": 2}}, "peers exceed positive sockets"),
            ({"positive_socket_hist": {"0": 1}}, "unexpected bucket"),
        ):
            with self.subTest(changes=changes):
                self.write_json(TRACE_PATH, {**trace(), **changes})
                with self.assertRaisesRegex(ValueError, message):
                    self.run_display()

    def test_no_selected_held_loads_and_zero_positive_waits(self):
        (self.root / self.plan).unlink()
        with self.assertRaisesRegex(ValueError, "held rows require"):
            self.run_display()
        self.rows = [r for r in self.rows if not r["tag"].startswith("usr-held-")]
        self.write_curves()
        self.write_json(TRACE_PATH, {
            "waits": 0,
            "waits_at_cap": 2,
            "positive_waits_at_cap": 0,
            "positive_socket_hist": {},
            "complete_command_peer_hist": {},
            "commands": 0,
            "measured_commands": 0,
            "scheduled_measured_commands": 80,
            "measured_coverage": 0,
            "captured_command_intended_ns": [None, None],
        })
        display = self.run_display()
        self.assertEqual(display["held"]["results"], [])
        captured, = display["diagnostics"]
        self.assertIsNone(captured["fraction_at_cap"])
        self.assertIsNone(captured["commands_per_wait"])
        self.assertEqual(captured["measured_coverage"], 0)


if __name__ == "__main__":
    unittest.main()
