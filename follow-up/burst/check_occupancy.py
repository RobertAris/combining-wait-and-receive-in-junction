"""Offline occupancy fixtures. No live proc reads, affinity changes or sleeps."""

import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.dont_write_bytecode = True
import occupancy as occ


def reading(before, after, value):
    return {"before_ns": before, "after_ns": after, "status": "ok", "value": value}


class OccupancyChecks(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.raw = self.root / "sample.jsonl"
        self.meta = {"kind": "metadata", "role": "server", "boot_id": occ.BOOT_ID, "hz": 100,
                     "application_cpu": 4, "observer_cpu": 0, "siblings": [20, 36, 37], "pids": [71]}
        self.meta["boot_read"] = reading(1, 2, occ.BOOT_ID)
        self.meta["topology_read"] = reading(3, 4, list(self.meta["siblings"]))
        self.start, self.end = 10 * occ.NS, 14 * occ.NS
        self.rows = [self.snapshot(i) for i in range(5)]

    def snapshot(self, i):
        t = self.start + i * occ.NS
        counters = [a + i * d for a, d in zip(
            (200, 50, 80, 500, 10, 20, 40, 15, 25, 5), (30, 7, 15, 20, 4, 3, 3, 2, 5, 2))]
        cpu = reading(t, t + 20, {str(n): counters[:] for n in (0, 4, 20, 36, 37)})
        pid_t = t + 40 + i * 5_000_000
        return {"kind": "snapshot", "before_ns": t, "after_ns": pid_t + 20, "cpu": cpu,
                "pids": {"71": reading(pid_t, pid_t + 20, [123, 23 + 20 * i, 7 + 5 * i])}}

    def write_raw(self):
        self.raw.write_text("".join(json.dumps(row) + "\n" for row in [self.meta, *self.rows]))

    def report(self):
        self.write_raw()
        return occ.reduce(self.raw, self.start, self.end)

    def test_native_format_and_explicit_read_failures(self):
        proc = self.root / "stat"
        stat = (b"71 (weird(\xff)\n) process ) S 1 2 3 0 -1 9 10 11 12 13 "
                b"23 7 14 15 16 17 1 0 123 0\n")
        proc.write_bytes(stat)
        parsed = occ.read_record(proc, lambda raw: occ.parse_pid_stat(raw, 71))
        self.assertEqual(parsed["value"], [123, 23, 7])
        self.assertLessEqual(parsed["before_ns"], parsed["after_ns"])
        self.assertEqual(occ.read_record(proc, lambda raw: occ.parse_pid_stat(raw, 72))["status"],
                         "malformed")
        self.assertEqual(occ.read_record(self.root / "missing", occ.parse_cpu_stat)["status"],
                         "missing")
        self.assertEqual(occ.read_record(self.root, occ.parse_cpu_stat)["status"], "read_error")
        self.assertEqual(occ.parse_siblings(b"4,20,36-37\n"), [20, 36, 37])
        for invalid in (b"3,20", b"4,6-5", b"4,"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                occ.parse_siblings(invalid)
        proc.write_bytes(b"cpu  9 9 9 9 9 9 9 9 9 9\ncpu4 1 2 3 4 5 6 7 8 9 10\n"
                         b"cpu20 2 1 3\ncpu36 2 1 3 -4 5 6 7 8 9 10\nintr 200\n")
        self.assertEqual(occ.read_record(proc, occ.parse_cpu_stat)["value"],
                         {"4": list(range(1, 11)), "20": None, "36": None})

    def test_common_window_and_units_through_cli(self):
        # The last row starts inside the window and ends exactly on its edge.
        self.rows[-1] = self.snapshot(3)
        self.rows[-1]["before_ns"] = self.end - 2
        self.rows[-1]["after_ns"] = self.end
        self.rows[-1]["cpu"].update(before_ns=self.end - 2, after_ns=self.end - 1)
        self.rows[-1]["pids"]["71"].update(before_ns=self.end - 1, after_ns=self.end)
        # Impossible edge deltas would invalidate the result if either edge were included.
        self.rows[0]["cpu"]["value"]["4"][0] = 1_000_000
        self.rows[-1]["cpu"]["value"]["4"][0] = 0
        self.write_raw()
        output = self.root / "report.json"
        args = ["occupancy.py", "reduce", str(self.raw), str(self.start), str(self.end), str(output)]
        with patch.object(sys, "argv", args):
            occ.main()
        report = json.loads(output.read_text())
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["snapshots_in_window"], 3)
        self.assertEqual(report["observed_span_ns"], 2_000_000_000)
        self.assertEqual(report["window_coverage"], 0.5)
        self.assertEqual(report["sibling_cpus"], [20, 36, 37])
        self.assertEqual({key: cpu["role"] for key, cpu in report["cpus"].items()},
                         {"0": "other", "4": "application", "20": "sibling",
                          "36": "sibling", "37": "sibling"})
        expected = {"user": .5, "nice": .1, "system": .3, "idle": .4, "iowait": .08,
                    "irq": .06, "softirq": .06, "steal": .04}
        for cpu in report["cpus"].values():
            self.assertEqual(cpu["cpu_seconds"], expected)
            self.assertEqual(cpu["fraction"], {field: value / 2 for field, value in expected.items()})
        pid = report["pids"]["71"]
        self.assertEqual(pid["cpu_seconds"], {"user": .4, "system": .1, "total": .5})
        self.assertEqual(pid["observed"]["span_ns"], 2_010_000_000)
        self.assertAlmostEqual(pid["fraction"]["total"], .5 / 2.01)

    def test_interior_resets_reuse_and_missing(self):
        middle = self.rows[2]
        # Raw iowait drops for CPU4, while only the guest-exclusive user drops on CPU20.
        middle["cpu"]["value"]["4"][4] = 0
        middle["cpu"]["value"]["20"][8] = 65
        self.rows[3]["cpu"]["value"]["20"][8] = 70
        middle["cpu"]["value"].pop("36")
        middle["pids"]["71"]["value"][0] = 444
        self.meta["pids"] += [72, 73]
        middle["pids"]["72"] = {"before_ns": middle["after_ns"], "after_ns": middle["after_ns"],
                                "status": "read_error"}
        report = self.report()
        self.assertEqual(report["status"], "degraded")
        for cpu in ("4", "20"):
            self.assertEqual(report["cpus"][cpu]["issues"], ["counter_reset_or_wrap"])
            self.assertIsNone(report["cpus"][cpu]["fraction"])
        self.assertEqual(report["cpus"]["36"]["read_status_counts"], {"ok": 2, "missing": 1})
        self.assertEqual(report["cpus"]["37"]["status"], "ok")
        self.assertIn("pid_reused", report["pids"]["71"]["issues"])
        self.assertIsNone(report["pids"]["71"]["cpu_seconds"])
        self.assertEqual(report["pids"]["72"]["read_status_counts"], {"missing": 2, "read_error": 1})
        self.assertEqual(report["pids"]["73"]["read_status_counts"], {"missing": 3})

    def test_identity_at_outer_boundary_and_metadata(self):
        self.rows[0]["pids"]["71"]["value"][0] = 10
        report = self.report()
        self.assertIn("pid_reused", report["pids"]["71"]["issues"])
        self.assertEqual(report["cpus"]["4"]["status"], "ok")
        self.meta["topology_read"]["after_ns"] = 1
        self.assertIn("invalid_metadata", self.report()["issues"])
        self.meta["topology_read"] = reading(3, 4, [20])
        self.assertIn("invalid_metadata", self.report()["issues"])

    def test_topology_after_observation(self):
        self.meta["boot_read"]=reading(self.end+1,self.end+2,occ.BOOT_ID)
        self.meta["topology_read"]=reading(self.end+3,self.end+4,list(self.meta["siblings"]))
        rep=self.report()
        self.assertIn("invalid_timestamps",rep["issues"])
        self.assertIsNone(rep["cpus"]["4"]["cpu_seconds"])

    def test_invalid_intervals(self):
        self.write_raw()
        self.assertEqual(occ.reduce(self.raw, self.end, self.start)["issues"], ["invalid_window"])
        short = occ.reduce(self.raw, self.start, self.start + occ.NS + 100_000_000)
        self.assertEqual(short["status"], "undefined")
        self.assertEqual(short["snapshots_in_window"], 1)
        self.assertIn("insufficient_snapshots", short["issues"])
        self.assertIsNone(short["observed_span_ns"])
        for corrupt in (True, self.end + 1):
            with self.subTest(corrupt=corrupt):
                self.rows[2]["pids"]["71"]["after_ns"] = corrupt
                report = self.report()
                self.assertIn("invalid_timestamps", report["issues"])
                self.assertIsNone(report["cpus"]["4"]["cpu_seconds"])
        with self.raw.open("a") as out:
            out.write('{"kind":"snapshot",')
        self.assertIn("malformed_raw", occ.reduce(self.raw, self.start, self.end)["issues"])

    def test_output_path_is_exclusive_and_rejects_symlinks(self):
        server = self.root / "server"
        server.mkdir()
        output_dir = server / "followup/occupancy"
        output = output_dir / "nested/run.jsonl"
        with patch.multiple(occ, SERVER_DIR=server, OUTPUT_DIR=output_dir):
            with occ.new_sample_file(output) as stream:
                stream.write(b"original")
            with self.assertRaises(FileExistsError):
                occ.new_sample_file(output)
            self.assertEqual(output.read_bytes(), b"original")
            for path in (output_dir, output_dir / "../escaped.jsonl", self.root / "elsewhere.jsonl"):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    occ.new_sample_file(path)
            (output_dir / "link").symlink_to(self.root, target_is_directory=True)
            (output_dir / "leaf").symlink_to(self.root / "escaped.jsonl")
            for path in (output_dir / "link/escaped.jsonl", output_dir / "leaf"):
                with self.subTest(path=path), self.assertRaises(OSError):
                    occ.new_sample_file(path)
            self.assertFalse((self.root / "escaped.jsonl").exists())

    def test_sample_safety_and_cadence_with_fake_host(self):
        now = occ.NS
        wall = occ.CUTOFF_NS - 3 * occ.NS
        started = now
        wall_jump_at = None

        def sleep(seconds):
            nonlocal now
            now += round(seconds * occ.NS)

        def wall_time():
            if wall_jump_at is not None and now >= wall_jump_at:
                return occ.CUTOFF_NS
            return wall + now - started

        clock = SimpleNamespace(monotonic_ns=lambda: now, sleep=sleep, time_ns=wall_time)
        alarm = SimpleNamespace(signal=Mock(), setitimer=Mock(), SIGALRM=1, ITIMER_REAL=2)
        input_by_name = {"boot_id": b"another boot\n", "thread_siblings_list": b"4,20\n",
                         "stat": b"cpu4 1 2 3 4 5 6 7 8 0 0\n"}

        def read(path, parser):
            if path.parent.name == "71":
                return {"before_ns": now, "after_ns": now, "status": "missing"}
            return reading(now, now, parser(input_by_name[path.name]))

        with (patch.multiple(occ, time=clock, signal=alarm, read_record=Mock(side_effect=read),
                             new_sample_file=Mock(side_effect=lambda path: path.open("xb"))),
              patch.object(sys, "platform", "linux"),
              patch.object(occ.os, "sched_setaffinity", create=True) as pin,
              patch.object(occ.os, "sysconf", return_value=100)):
            for seconds in (float("nan"), float("inf"), .99, 220.01, 3.01):
                with self.subTest(seconds=seconds), self.assertRaises(ValueError):
                    occ.sample(self.raw, seconds, [71])
            occ.read_record.assert_not_called()
            with self.assertRaisesRegex(ValueError, "approved server boot"):
                occ.sample(self.raw, 1, [71])
            pin.assert_not_called()
            self.assertFalse(self.raw.exists())
            input_by_name["boot_id"] = occ.BOOT_ID.encode()
            occ.sample(self.raw, 1, [71, 71])
            pin.assert_called_once_with(0, {0})
            self.assertEqual(now, started + occ.NS)
            alarm.setitimer.assert_any_call(alarm.ITIMER_REAL, 1)
            wall_jump_at = now + occ.PERIOD_NS
            cut_short = self.root / "cut_short.jsonl"
            occ.sample(cut_short, 1, [])
            self.assertEqual(now, wall_jump_at)
            self.assertEqual(len(cut_short.read_text().splitlines()), 2)  # metadata plus one sample
        meta, *rows = map(json.loads, self.raw.read_text().splitlines())
        self.assertEqual((meta["hz"], meta["role"], meta["observer_cpu"], meta["pids"]),
                         (100, "server", 0, [71]))
        self.assertEqual([row["before_ns"] for row in rows], [started + i * occ.PERIOD_NS
                                                               for i in range(10)])
        self.assertTrue(all(row["pids"]["71"]["status"] == "missing" for row in rows))


if __name__ == "__main__":
    unittest.main()
