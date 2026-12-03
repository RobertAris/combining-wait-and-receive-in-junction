"""Independent synthetic fixtures for the held custody checker."""

from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.dont_write_bytecode = True
from held_custody import check


STOCK, CANDIDATE = "slow50", "slow50be1"
FIRST = "jf-fixture-b1-slow50-alone"
SECOND = "jf-fixture-b1-slow50-co"
SCHEDULE_HEADER = "ordinal\tcycle\tarm\tposition\tconn\toffset_ns\tkey\n"
RAW_HEADER = "ordinal,cycle,arm,position,conn,offset_ns,key,intended_ns,release_ns,write_ns,completion_ns,status\n"


def save(path, record):
    path.write_text(json.dumps(record), encoding="utf-8")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def fixture(root):
    cells, case_ids = [], []
    trials = {
        1: ((STOCK, "alone", "co"), (CANDIDATE, "alone", "co")),
        0: ((CANDIDATE, "co", "alone"), (STOCK, "co", "alone")),
    }
    for block in range(1, 11):
        seed = 78100 + block
        for label, *roles in trials[block % 2]:
            cells.append(dict(block=block, label=label, mode="slow50", rate=4000,
                              seed=seed, be_delay=10 if label == STOCK else 1))
            for role in roles:
                case_id = f"jf-fixture-b{block}-{label}-{role}"
                case_ids.append(case_id)
                origin = len(case_ids) * 10_000_000
                case = root / case_id
                case.mkdir()
                scheduled, observed = [SCHEDULE_HEADER], [RAW_HEADER]
                for cycle in range(4):
                    for slot in range(8):
                        offset = cycle * 2_000_000 + slot * 100_000
                        fields = [cycle * 8 + slot, cycle, "A", slot + 1, cycle % 2, offset, slot]
                        intended = origin + offset
                        release_lag, write_lag = [(0, 0), (10_000, 10_000),
                                                  (-1, 10_001), (0, 10_001)][cycle]
                        if slot:
                            release_lag, write_lag = 20_000, 20_000
                        times = [intended, intended + release_lag, intended + write_lag,
                                 intended + write_lag + 50_000]
                        scheduled.append("\t".join(map(str, fields)) + "\n")
                        observed.append(",".join(map(str, fields + times + ["ok"])) + "\n")
                (case / "0.tsv").write_bytes("".join(scheduled).encode("ascii"))
                (case / "0.csv").write_bytes("".join(observed).encode("ascii"))
                hashes = {name: digest(case / name) for name in ("0.tsv", "0.csv")}
                save(case / "digests.json", hashes)
                save(case / "group-result.json", {
                    "boot": "02ba7db3-2e78-4005-91de-e9711f73217c", "origin_ns": origin,
                    "start_wall_ns": 1_796_000_000_000_000_000 + origin,
                    "end_wall_ns": 1_796_000_000_009_000_000 + origin,
                    "reason": "completed", "signal": None, "error": None,
                    "exits": [0], "started_children": 1, "sha256": "a" * 64,
                    "items": [{"cpu": 8, "port": 44141, "schedule_sha256": hashes["0.tsv"],
                               "schedule": "/schedules/" + hashes["0.tsv"] + ".tsv"}],
                })
                save(case / "trial.json", {
                    "role": "isolated", "compressor": None, "phase": "sync",
                    "client_exit": 0, "seed": seed, "rate": 4000,
                    "services": [{"port": 44141, "schedule": "0.tsv", "raw": "0.csv"}],
                })
    return dict(name="fixture", stage="held", output="file", reference=STOCK, cells=cells), case_ids


def rehash(case):
    hashes = {name: digest(case / name) for name in ("0.tsv", "0.csv")}
    save(case / "digests.json", hashes)
    path = case / "group-result.json"
    group = load(path)
    group["items"][0].update(schedule_sha256=hashes["0.tsv"],
                             schedule="/schedules/" + hashes["0.tsv"] + ".tsv")
    save(path, group)


def edit_field(path, index, column, value):
    delimiter = "," if path.suffix == ".csv" else "\t"
    lines = path.read_text(encoding="ascii").splitlines()
    fields = lines[1 + index].split(delimiter)
    fields[column] = value
    lines[1 + index] = delimiter.join(fields)
    path.write_bytes(("\n".join(lines) + "\n").encode("ascii"))


class CustodyTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.plan, self.ids = fixture(self.root)
        self.first = self.root / FIRST

    def check(self):
        return check(self.plan, STOCK, CANDIDATE, self.root)

    def test_order_and_pacing(self):
        results = self.check()
        self.assertEqual(list(results), self.ids)
        self.assertEqual(len(results), 40)
        self.assertEqual(len({row["schedule_sha256"] for row in results.values()}), 1)
        self.assertEqual(results[FIRST]["raw_sha256"], digest(self.first / "0.csv"))
        self.assertEqual(results[FIRST]["role"], "baseline")
        even = results["jf-fixture-b2-slow50be1-co"]
        self.assertEqual((even["order"], even["role"], even["trial_role"]), ("BA", "candidate", "co"))
        for sequence, row in enumerate(results.values(), 1):
            self.assertEqual(row["origin_ns"], sequence * 10_000_000)
            self.assertEqual((row["rows"], row["first_rows"], row["failed"]), (32, 4, 0))
            self.assertEqual((row["first_write_within_10us"], row["first_write_pacing"]), (2, 0.5))
            self.assertEqual((row["first_release_within_10us"], row["first_release_pacing"]), (3, 0.75))

    def test_rehashed_collapsed_gets_in_all_four_cells(self):
        for case_id in self.ids[:4]:
            case = self.root / case_id
            for filename, separator in (("0.tsv", "\t"), ("0.csv", ",")):
                path = case / filename
                lines = path.read_text().splitlines()
                for i in range(1, len(lines)):
                    parts = lines[i].split(separator)
                    shift = (int(parts[3]) - 1) * 100_000
                    parts[5] = str(int(parts[5]) - shift)
                    if filename == "0.csv":
                        for col in range(7, 11):
                            parts[col] = str(int(parts[col]) - shift)
                    lines[i] = separator.join(parts)
                path.write_text("\n".join(lines) + "\n")
            rehash(case)
        with self.assertRaisesRegex(ValueError, "burst spacing"):
            self.check()

    def test_rehashed_cycle_key_connection(self):
        for col,value in ((1,"2"),(6,"64")):
            for case_id in self.ids[:4]:
                case = self.root / case_id
                for filename in ("0.csv","0.tsv"):
                    edit_field(case / filename, 3, col, value)
                rehash(case)
            with self.assertRaisesRegex(ValueError, "frozen workload"):
                self.check()
            for case_id in self.ids[:4]:
                case = self.root / case_id
                for filename in ("0.csv","0.tsv"):
                    edit_field(case / filename, 3, col, "0" if col == 1 else "3")
                rehash(case)

    def test_fifo_within_connection(self):
        edit_field(self.first / "0.csv", 1, 10, "10300000")
        rehash(self.first)
        with self.assertRaisesRegex(ValueError, "per-connection FIFO"):
            self.check()

    def test_cross_connection_reordering_is_valid(self):
        edit_field(self.first / "0.csv", 7, 10, "12500000")
        rehash(self.first)
        self.assertEqual(len(self.check()), 40)

    def test_nonexistent_treatment_difference(self):
        for cell in self.plan["cells"]:
            if cell["label"] == CANDIDATE:
                cell["be_delay"] = 10
        with self.assertRaisesRegex(ValueError, "label differs"):
            self.check()

    def test_suffix_is_not_a_foreground_configuration(self):
        for cell in self.plan["cells"]:
            if cell["label"] == CANDIDATE:
                cell.update(mode=CANDIDATE, be_delay=10)
        with self.assertRaisesRegex(ValueError, "invalid mode"):
            self.check()

    def test_swapped_actual_chronology(self):
        swap = self.root / "swap"
        self.first.rename(swap)
        (self.root / SECOND).rename(self.first)
        swap.rename(self.root / SECOND)
        with self.assertRaisesRegex(ValueError, SECOND + ".*chronology"):
            self.check()

    def test_overlap_uses_maximum_completion(self):
        edit_field(self.first / "0.csv", 23, 10, "20000000")
        rehash(self.first)
        with self.assertRaisesRegex(ValueError, SECOND + ".*chronology"):
            self.check()

    def test_plan_mutations(self):
        for record, field, bad in (
            (self.plan, "reference", CANDIDATE), (self.plan, "output", "pipe"),
            (self.plan["cells"][0], "rate", 5968), (self.plan["cells"][0], "seed", 77701),
            (self.plan["cells"][0], "label", CANDIDATE),
        ):
            with self.subTest(field=field):
                original = record[field]
                record[field] = bad
                with self.assertRaisesRegex(ValueError, field):
                    self.check()
                record[field] = original

    def test_trial_rate_seed_and_group_boot(self):
        for filename, field, bad in (
            ("trial.json", "rate", 5968), ("trial.json", "seed", 77701),
            ("group-result.json", "boot", "other-boot"),
        ):
            with self.subTest(field=field):
                path = self.first / filename
                original = load(path)
                save(path, {**original, field: bad})
                with self.assertRaisesRegex(ValueError, FIRST + ".*" + field):
                    self.check()
                save(path, original)

    def test_wrong_raw_csv_hash(self):
        edit_field(self.first / "0.csv", 0, 10, "10050001")
        with self.assertRaisesRegex(ValueError, "0.csv SHA-256"):
            self.check()

    def test_wrong_schedule_bytes(self):
        path = self.first / "0.tsv"
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
        with self.assertRaisesRegex(ValueError, "0.tsv SHA-256"):
            self.check()

    def test_wrong_group_schedule_hash(self):
        path = self.first / "group-result.json"
        group = load(path)
        wrong_digest = "b" * 64
        group["items"][0].update(schedule_sha256=wrong_digest,
                                 schedule="/schedules/" + wrong_digest + ".tsv")
        save(path, group)
        with self.assertRaisesRegex(ValueError, "schedule hash disagrees"):
            self.check()

    def test_mismatched_schedule_within_block(self):
        for filename in ("0.tsv", "0.csv"):
            edit_field(self.first / filename, 5, 6, "63")
        rehash(self.first)
        with self.assertRaisesRegex(ValueError, SECOND + ".*schedule bytes differ"):
            self.check()

    def test_row_mismatch_even_with_matching_hash(self):
        edit_field(self.first / "0.csv", 5, 6, "63")
        rehash(self.first)
        with self.assertRaisesRegex(ValueError, "raw row differs.*ordinal 5"):
            self.check()

    def test_rehashed_block_cannot_hide_late_first_writes(self):
        for case_id in self.ids[:4]:
            case = self.root / case_id
            for filename in ("0.tsv", "0.csv"):
                for ordinal in (16, 24):
                    edit_field(case / filename, ordinal, 3, "2")
            rehash(case)
        with self.assertRaisesRegex(ValueError, FIRST + ".*burst position.*ordinal 16"):
            self.check()

    def test_connection_changes_inside_burst(self):
        for filename in ("0.tsv", "0.csv"):
            edit_field(self.first / filename, 1, 4, "1")
        rehash(self.first)
        with self.assertRaisesRegex(ValueError, FIRST + ".*connection changes within burst"):
            self.check()

    def test_connection_repeats_across_bursts(self):
        for filename in ("0.tsv", "0.csv"):
            for ordinal in range(8, 16):
                edit_field(self.first / filename, ordinal, 4, "0")
        rehash(self.first)
        with self.assertRaisesRegex(ValueError, FIRST + ".*connection does not alternate"):
            self.check()

    def test_incomplete_final_burst(self):
        for filename in ("0.tsv", "0.csv"):
            path = self.first / filename
            path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:-1]))
        rehash(self.first)
        with self.assertRaisesRegex(ValueError, FIRST + ".*incomplete final burst"):
            self.check()

    def test_variable_complete_bursts(self):
        for case_id in self.ids[:4]:
            case = self.root / case_id
            for filename in ("0.tsv", "0.csv"):
                path = case / filename
                path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:-8]))
            rehash(case)
        results = self.check()
        self.assertEqual((results[FIRST]["rows"], results[FIRST]["first_rows"]), (24, 3))
        self.assertEqual(results[self.ids[4]]["first_rows"], 4)

    def test_incorrect_origin_in_raw(self):
        edit_field(self.first / "0.csv", 0, 7, "9999999")
        rehash(self.first)
        with self.assertRaisesRegex(ValueError, "intended timestamp disagrees"):
            self.check()

    def test_missing_zero_or_failed_measurement(self):
        path = self.first / "0.csv"
        original = path.read_bytes()
        for index, bad, reason in (
            (8, "", "missing or invalid timestamps"),
            (9, "0", "missing or unordered timestamps"),
            (11, "timeout", "failed raw status"),
        ):
            with self.subTest(index=index):
                edit_field(path, 0, index, bad)
                rehash(self.first)
                with self.assertRaisesRegex(ValueError, reason):
                    self.check()
                path.write_bytes(original)

    def test_empty_rows(self):
        (self.first / "0.tsv").write_bytes(SCHEDULE_HEADER.encode("ascii"))
        (self.first / "0.csv").write_bytes(RAW_HEADER.encode("ascii"))
        rehash(self.first)
        with self.assertRaisesRegex(ValueError, "nonempty raw data"):
            self.check()

    def test_missing_rows(self):
        path = self.first / "0.csv"
        path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:-1]))
        rehash(self.first)
        with self.assertRaisesRegex(ValueError, "unequal row counts"):
            self.check()

    def test_missing_file(self):
        (self.first / "0.csv").unlink()
        with self.assertRaisesRegex(ValueError, FIRST + ".*0.csv"):
            self.check()


if __name__ == "__main__":
    unittest.main()
