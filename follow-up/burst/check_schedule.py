#!/usr/bin/env python3
"""Check the burst schedule CLI against the protocol using its TSV output."""

from collections import Counter
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import NamedTuple
import unittest


GENERATOR = Path(__file__).resolve().with_name("make_schedule.py")


class Row(NamedTuple):
    ordinal: int
    cycle: int
    arm: str
    position: int
    conn: int
    offset_ns: int
    key: int


def run_generator(path, *, seed=0, cycles_per_arm=12, gap_us=250, near_us=25, spacing_us=50):
    return subprocess.run(
        [
            sys.executable, "-B", str(GENERATOR), str(path),
            "--seed", str(seed), "--cycles-per-arm", str(cycles_per_arm),
            "--gap-us", str(gap_us), "--near-us", str(near_us),
            "--spacing-us", str(spacing_us),
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def generate(self, path, **settings):
        result = run_generator(path, **settings)
        self.assertEqual(result.returncode, 0, result.stderr)
        return path.read_bytes()

    def assert_rejected(self, result):
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(result.stderr.strip())
        self.assertNotIn("Traceback", result.stderr)

    def check_schedule(self, data, *, seed, cycles_per_arm, gap_us, near_us, spacing_us):
        header, *records = data.decode("ascii").splitlines()
        self.assertEqual(header, "ordinal\tcycle\tarm\tposition\tconn\toffset_ns\tkey")
        self.assertEqual(len(records), 27 * cycles_per_arm)
        rows = []
        for record in records:
            ordinal, cycle, arm, position, conn, offset, key = record.split("\t")
            rows.append(
                Row(int(ordinal), int(cycle), arm, int(position), int(conn), int(offset), int(key))
            )

        self.assertEqual([row.ordinal for row in rows], list(range(len(rows))))
        offsets = [row.offset_ns for row in rows]
        self.assertGreaterEqual(offsets[0], 0)
        self.assertTrue(all(a < b for a, b in zip(offsets, offsets[1:])))

        gap_ns, near_ns, spacing_ns = (value * 1000 for value in (gap_us, near_us, spacing_us))
        expected_probe = gap_ns
        previous_end = -1
        roles = Counter()
        arm_orders = []
        key_trains = []
        for block_start in range(0, len(rows), 27):
            triplet = {}
            triplet_probe_conn = (seed + block_start // 27) % 2
            for start in range(block_start, block_start + 27, 9):
                cycle_rows = rows[start:start + 9]
                primer, probe = cycle_rows[:2]
                arm = probe.arm
                self.assertIn(arm, ("A", "B", "C"))
                self.assertNotIn(arm, triplet)
                self.assertEqual({(row.cycle, row.arm) for row in cycle_rows}, {(start // 9, arm)})
                self.assertEqual([row.position for row in cycle_rows], [-1, *range(1, 9)])

                self.assertEqual(probe.offset_ns, expected_probe)
                self.assertGreater(probe.offset_ns - gap_ns, previous_end)
                self.assertEqual(
                    [row.offset_ns - probe.offset_ns for row in cycle_rows[1:]],
                    [i * spacing_ns for i in range(8)],
                )
                self.assertEqual([row.conn for row in cycle_rows[1:]], [triplet_probe_conn] * 8)
                if arm == "A":
                    self.assertEqual(probe.offset_ns - primer.offset_ns, gap_ns)
                    self.assertEqual(primer.conn, 1 - probe.conn)

                keys = [row.key for row in cycle_rows]
                self.assertTrue(all(0 <= key < 64 for key in keys))
                self.assertTrue(all(a != b for a, b in zip(keys, keys[1:])))
                triplet[arm] = tuple(
                    (row.position, row.conn, row.offset_ns - probe.offset_ns, row.key)
                    for row in cycle_rows
                )

                roles[arm, "primer", primer.conn] += 1
                roles[arm, "probe", probe.conn] += 1
                previous_end = cycle_rows[-1].offset_ns
                expected_probe += gap_ns + 750_000

            self.assertCountEqual(triplet.keys(), "ABC")
            a, b, c = (triplet[arm] for arm in "ABC")
            self.assertEqual(a[1:], b[1:])
            self.assertEqual(b[1:], c[1:])
            position, conn, offset, key = a[0]
            self.assertEqual(b[0], (position, conn, offset + gap_ns - near_ns, key))
            position, conn, offset, key = b[0]
            self.assertEqual(c[0], (position, 1 - conn, offset, key))
            arm_orders.append(tuple(triplet))
            key_trains.append(tuple(row[3] for row in a))

        self.assertEqual(roles, {
            (arm, role, conn): cycles_per_arm // 2
            for arm in "ABC" for role in ("primer", "probe") for conn in (0, 1)
        })
        return tuple(arm_orders), tuple(key_trains)

    def test_seeded_blocks_and_reproducibility(self):
        settings = dict(cycles_per_arm=12, gap_us=250, near_us=25, spacing_us=50)
        arm_orders = set()
        key_trains = set()
        for seed in (0, 1, 42):
            with self.subTest(seed=seed):
                data = self.generate(self.directory / f"{seed}.tsv", seed=seed, **settings)
                arms, keys = self.check_schedule(data, seed=seed, **settings)
                self.assertGreater(len(set(arms)), 1)
                self.assertGreater(len(set(keys)), 1)
                arm_orders.add(arms)
                key_trains.add(keys)
                replay = self.generate(self.directory / f"{seed}-replay.tsv", seed=seed, **settings)
                self.assertEqual(data, replay)
        self.assertEqual(len(arm_orders), 3)
        self.assertEqual(len(key_trains), 3)

    def test_valid_boundaries(self):
        settings = (
            dict(seed=-3, cycles_per_arm=2, gap_us=2, near_us=1, spacing_us=107),
            dict(seed=-4, cycles_per_arm=4, gap_us=10_000, near_us=100, spacing_us=1),
        )
        for case in settings:
            with self.subTest(**case):
                data = self.generate(self.directory / f"{case['seed']}.tsv", **case)
                self.check_schedule(data, **case)

    def test_exclusive_output(self):
        output = self.directory / "schedule.tsv"
        original = self.generate(output)
        for seed in (0, 1):
            with self.subTest(seed=seed):
                self.assert_rejected(run_generator(output, seed=seed))
                self.assertEqual(output.read_bytes(), original)

    def test_invalid_settings(self):
        output = self.directory / "invalid.tsv"
        invalid = {
            "seed": ("invalid",),
            "cycles_per_arm": (-2, 0, 3, "2.5"),
            "gap_us": (-1, 0, 24, "250.5"),
            "near_us": (-1, 0, 250, 251, "25.5"),
            "spacing_us": (-1, 0, 108, "50.5"),
        }
        for setting, values in invalid.items():
            for value in values:
                with self.subTest(setting=setting, value=value):
                    self.assert_rejected(run_generator(output, **{setting: value}))
                    self.assertFalse(output.exists())

    def test_missing_parent(self):
        output = self.directory / "missing" / "schedule.tsv"
        self.assert_rejected(run_generator(output))
        self.assertFalse(output.parent.exists())


if __name__ == "__main__":
    unittest.main()
