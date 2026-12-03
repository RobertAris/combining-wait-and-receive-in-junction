"""Deterministic, offline fixtures for capacity_analysis (Python stdlib only)."""

import csv
import json
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

import capacity_analysis as analysis


MAC = 10_000_000_000
CLIENT = 2_000_000_000
SERVER = -4_000_000_000
SERVER_ZERO = MAC + SERVER
CYCLE_NS = 100_000_000
RATE = 80
SCHEDULE = "ordinal cycle arm position conn offset_ns key".split()
RAW = SCHEDULE + "intended_ns release_ns write_ns completion_ns status".split()
COMPRESSOR = "monotonic_ns thread_cpu_ns units verified_bytes compressed_bytes".split()


def bridge(start, stop, offset, sample=None):
    return {
        "mac_before": MAC + start,
        "remote": MAC + offset + (start if sample is None else sample),
        "mac_after": MAC + stop,
    }


def clock(before=-10_000_000, after=200_000_000):
    return {
        phase: {host: [bridge(at, at, offset)] for host, offset in
                (("client", CLIENT), ("server", SERVER))}
        for phase, at in (("before", before), ("after", after))
    }


def write_table(path, header, rows, delimiter=","):
    with path.open("w", newline="") as stream:
        writer = csv.writer(stream, delimiter=delimiter, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


class CapacityFixtures(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.trial = self.root / "trial.json"
        self.output = self.root / "analysis.json"

    def service(self, index=0, *, phase=0, lag=1_000, cycles=2, cycle_period=CYCLE_NS,
                failures=None, no_origin=False, origin_shift=0):
        schedule = self.root / f"schedule-{index}.tsv"
        raw = self.root / f"raw-{index}.csv"
        schedule_rows = []
        raw_rows = []
        for cycle in range(cycles):
            for position in range(1, 9):
                ordinal = len(schedule_rows)
                offset = round(phase + cycle * cycle_period + (position - 1) * cycle_period / 20)
                row = [ordinal, cycle, "A", position, cycle % 2, offset, ordinal % 64]
                schedule_rows.append(row)
                intended = MAC + CLIENT + origin_shift + offset
                release = intended + lag
                written = release + 1_000
                completion = written + position * 1_000
                status = (failures or {}).get(ordinal, "ok")
                if status != "ok":
                    completion = 0
                if no_origin:
                    intended = release = written = completion = 0
                    status = "setup_connect_error"
                raw_rows.append(row + [intended, release, written, completion, status])
        write_table(schedule, SCHEDULE, schedule_rows, "\t")
        write_table(raw, RAW, raw_rows)
        return {"port": 11211 + index, "schedule": schedule.name, "raw": raw.name}

    def compressor(self, ticks=range(21), units_per_tick=16):
        name = "compressor.csv"
        rows = []
        for tick in ticks:
            units = tick * units_per_tick
            rows.append([SERVER_ZERO + tick * 10_000_000, 7_000_000 + tick * 2_000_000,
                         units, units * 65_536, units * 1024])
        write_table(self.root / name, COMPRESSOR, rows)
        return name

    def manifest(self, services, **changes):
        values = {"role": "shared", "services": services, "clock": clock(),
                  "rate": RATE, "compressor": self.compressor()}
        values.update(changes)
        return values

    def save(self, manifest):
        self.trial.write_text(json.dumps(manifest), encoding="utf-8")

    def analyze(self, manifest):
        self.save(manifest)
        return analysis.analyze(self.trial)

    def cli(self, output=None):
        return subprocess.run(
            [sys.executable, "-B", str(Path(analysis.__file__)), str(self.trial),
             str(self.output if output is None else output)],
            capture_output=True, text=True, check=False
        )

    def mutate_row(self, file_name, index, column, value, delimiter=","):
        path = self.root / file_name
        with path.open(newline="") as stream:
            header, *rows = csv.reader(stream, delimiter=delimiter)
        rows[index][column] = value
        write_table(path, header, rows, delimiter)

    def check_work(self, result, start_ms, stop_ms, units_per_tick=16):
        work = result["useful_work"]
        ticks = (stop_ms - start_ms) // 10
        self.assertEqual(work["start_server_ns"], SERVER_ZERO + start_ms * 1_000_000)
        self.assertEqual(work["end_server_ns"], SERVER_ZERO + stop_ms * 1_000_000)
        self.assertEqual(work["span_ns"], (stop_ms - start_ms) * 1_000_000)
        self.assertEqual(work["thread_cpu_ns"], ticks * 2_000_000)
        self.assertEqual(work["thread_cpu_pct"], 20)
        self.assertEqual(work["units"], ticks * units_per_tick)
        self.assertEqual(work["verified_bytes"], ticks * units_per_tick * 65_536)
        self.assertEqual(work["compressed_bytes"], ticks * units_per_tick * 1024)
        self.assertEqual(work["verified_mib_per_s"], units_per_tick * 6.25)

    def test_one_service_cli_and_hand_calculated_metrics(self):
        self.save(self.manifest([self.service()]))
        process = self.cli()
        self.assertEqual(process.returncode, 0, process.stderr)
        result = json.loads(self.output.read_text())
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["common_server_window_ns"],
                         [SERVER_ZERO + 12_008, SERVER_ZERO + 134_936_968])
        service, = result["services"]
        self.assertEqual((service["scheduled"], service["completed"], service["failed"]), (16, 16, 0))
        self.assertEqual((service["first_scheduled"], service["first_failed"]), (2, 0))
        self.assertEqual((service["first_p99_ns"], service["all_p99_ns"]), (3_000, 10_000))
        self.assertEqual(service["first_release_within_10us_pct"], 100)
        self.assertEqual(service["all_release_within_10us_pct"], 100)
        self.assertEqual(service["last_observed_client_ns"], MAC + CLIENT + 135_010_000)
        self.assertEqual(service["elapsed_ns"], 200_000_000)
        self.assertEqual(service["achieved_rps"], 80)
        self.assertEqual(service["achieved_pct_of_rate"], 100)
        self.check_work(result, 10, 130)

    def test_common_burst_shape_and_phase(self):
        a = self.service()
        for filename, delimiter in ((a["schedule"], "\t"), (a["raw"], ",")):
            self.mutate_row(filename, 3, 5, 13_900_000, delimiter)
        with self.assertRaisesRegex(ValueError, "spacing disagrees"):
            self.analyze(self.manifest([a]))
        with self.assertRaisesRegex(ValueError, "different scheduled cycle counts"):
            self.analyze(self.manifest([self.service(), self.service(1, cycles=3)]))
        with self.assertRaisesRegex(ValueError, "declared stagger phase"):
            self.analyze(self.manifest([self.service(), self.service(1)], phase="stagger"))

    def test_rejects_rate_disagreement_before_crediting_work(self):
        self.save(self.manifest([self.service()], rate=160))
        process = self.cli()
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("spacing disagrees with per-service rate", process.stderr)
        self.assertFalse(self.output.exists())

    def test_rejects_single_cycle_in_isolated_trial(self):
        manifest = self.manifest([self.service(cycles=1)], role="isolated", compressor=None)
        with self.assertRaisesRegex(ValueError, "at least two complete eight-GET cycles"):
            self.analyze(manifest)

    def test_four_staggered_services_with_fractional_cycle_period(self):
        # At 120 GET/s the cycle period is 66,666,666 2/3 ns. Rounding each
        # start separately produces gaps of both 66,666,666 and 66,666,667 ns.
        period = Fraction(200_000_000, 3)
        services = [self.service(index, cycles=3, cycle_period=period, phase=index * period / 4)
                    for index in range(4)]
        result = self.analyze(self.manifest(services, rate=120, phase="stagger", clock=clock(after=260_000_000)))
        self.assertEqual(result["status"], "ok")
        starts = [item["first_intended_client_ns"] - (MAC + CLIENT) for item in result["services"]]
        self.assertEqual(starts, [0, 16_666_667, 33_333_333, 50_000_000])
        for service in result["services"]:
            self.assertEqual(service["completed"], 24)
            self.assertEqual(service["elapsed_ns"], 200_000_000)
            self.assertEqual(service["achieved_rps"], 120)
        self.check_work(result, 60, 150)

    def test_successful_drain_extends_elapsed_time_past_nominal_interval(self):
        probe = self.service()
        completion = MAC + CLIENT + 250_000_000
        self.mutate_row(probe["raw"], 15, 10, completion)
        result = self.analyze(self.manifest([probe], clock=clock(after=300_000_000)))
        service, = result["services"]
        self.assertEqual(result["status"], "ok")
        self.assertEqual(service["completed"], 16)
        self.assertEqual(service["last_observed_client_ns"], completion)
        self.assertEqual(service["elapsed_ns"], 250_000_000)
        self.assertEqual(service["achieved_rps"], 64)
        self.assertEqual(service["achieved_pct_of_rate"], 80)

    def test_probe_drain_deadline_is_exclusive(self):
        # The final intended release is 135 ms after the origin.
        deadline = MAC + CLIENT + 5_135_000_000
        probe = self.service()
        manifest = self.manifest([probe], clock=clock(after=5_200_000_000))
        self.mutate_row(probe["raw"], 15, 10, deadline - 1)
        result = self.analyze(manifest)
        service, = result["services"]
        self.assertEqual(result["status"], "ok")
        self.assertEqual(service["completed"], 16)
        self.assertEqual(service["all_p99_ns"], 4_999_999_999)
        self.assertEqual(service["elapsed_ns"], 5_134_999_999)
        self.assertIsNotNone(result["useful_work"])

        self.mutate_row(probe["raw"], 15, 10, deadline)
        self.save(manifest)
        process = self.cli()
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("drain deadline", process.stderr)
        self.assertFalse(self.output.exists())

        # An earlier row's write can run into the deadline. Its release must
        # precede it, even on a timeout row without a recorded completion.
        probe = self.service(failures={7: "timeout"})
        self.mutate_row(probe["raw"], 7, 9, deadline)
        result = self.analyze(manifest)
        self.assertEqual(result["degradation_reasons"], ["probe_failures"])
        self.assertEqual(result["services"][0]["completed"], 15)
        self.assertIsNone(result["useful_work"])
        self.mutate_row(probe["raw"], 7, 8, deadline)
        with self.assertRaisesRegex(ValueError, "drain deadline"):
            self.analyze(manifest)

    def test_four_staggered_services_and_hand_calculated_common_window(self):
        services = [
            self.service(index, phase=index * 25_000_000, lag=lag)
            for index, lag in enumerate((1_000, 10_000, 10_001, 2_000))
        ]
        result = self.analyze(self.manifest(services, phase="stagger", clock=clock(after=260_000_000)))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["degradation_reasons"], [])
        self.assertEqual(result["common_server_window_ns"],
                         [SERVER_ZERO + 75_088_046, SERVER_ZERO + 134_876_938])
        self.assertEqual([item["port"] for item in result["services"]], list(range(11211, 11215)))
        self.assertEqual([item["origin_client_ns"] for item in result["services"]],
                         [MAC + CLIENT] * 4)
        self.assertEqual([item["elapsed_ns"] for item in result["services"]], [200_000_000] * 4)
        self.assertEqual([item["first_release_within_10us_pct"] for item in result["services"]],
                         [100, 100, 0, 100])
        worst = result["worst_service"]
        self.assertEqual(worst["first_p99_ns"], 12_001)
        self.assertEqual(worst["all_p99_ns"], 19_001)
        self.assertEqual(worst["first_release_within_10us_pct"], 0)
        self.assertEqual(worst["achieved_rps"], 80)
        self.check_work(result, 80, 130)

    def test_shifted_service_origin_suppresses_verified_work(self):
        services = [self.service(), self.service(1, phase=25_000_000, origin_shift=1_000)]
        result = self.analyze(self.manifest(services))
        self.assertEqual(result["status"], "degraded")
        self.assertEqual(result["degradation_reasons"], ["mismatched_client_origins"])
        self.assertEqual([item["origin_client_ns"] for item in result["services"]],
                         [MAC + CLIENT, MAC + CLIENT + 1_000])
        self.assertEqual([item["completed"] for item in result["services"]], [16, 16])
        self.assertIsNone(result["common_server_window_ns"])
        self.assertIsNone(result["useful_work"])

    def test_three_service_isolated_and_dedicated(self):
        services = [self.service(index) for index in range(3)]
        isolated = self.analyze(self.manifest(services, role="isolated", compressor=None))
        self.assertEqual(isolated["status"], "ok")
        self.assertEqual(len(isolated["services"]), 3)
        self.assertIsNone(isolated["useful_work"])

        dedicated = self.analyze({"role": "dedicated", "services": [],
                                  "compressor": self.compressor(range(101), units_per_tick=32)})
        self.assertEqual(dedicated["status"], "ok")
        self.assertIsNone(dedicated["common_server_window_ns"])
        self.assertIsNone(dedicated["worst_service"])
        self.check_work(dedicated, 0, 1000, units_per_tick=32)

    def test_capacity_trial_manifests_for_each_role(self):
        foreground = {"services": [self.service()], "rate": RATE, "clock": clock(),
                      "client_exit": 0}
        compressor = self.compressor()
        provenance = {"phase": "sync", "seed": 124, "finished": 1_796_254_200.25}
        for role, fields in (
            ("isolated", dict(foreground, compressor=None)),
            ("shared", dict(foreground, compressor=compressor, background_exit=0)),
            ("dedicated", {"services": [], "rate": None, "clock": {},
                           "compressor": compressor, "background_exit": 0}),
        ):
            with self.subTest(role=role):
                result = self.analyze(dict(role=role, **provenance, **fields))
                self.assertEqual(result["status"], "ok")
                for name, value in provenance.items():
                    self.assertEqual(result[name], value)
                for name in ("client_exit", "background_exit"):
                    if name in fields:
                        self.assertEqual(result[name], 0)
                if role == "shared":
                    self.check_work(result, 10, 130)
                elif role == "dedicated":
                    self.assertEqual(result["services"], [])
                    self.check_work(result, 0, 200)
                else:
                    self.assertIsNone(result["useful_work"])

    def test_nonzero_client_exit_with_successful_rows(self):
        result = self.analyze(self.manifest([self.service()], client_exit=1,
                                            background_exit=0))
        self.assertEqual(result["status"], "degraded")
        self.assertEqual(result["degradation_reasons"], ["client_exit_nonzero"])
        self.assertEqual(result["client_exit"], 1)
        self.assertEqual(result["services"][0]["completed"], 16)
        self.assertIsNone(result["common_server_window_ns"])
        self.assertIsNone(result["useful_work"])

    def test_nonzero_background_exit_suppresses_compressor_credit(self):
        shared = self.analyze(self.manifest([self.service()], client_exit=0,
                                            background_exit=-15))
        self.assertEqual(shared["status"], "degraded")
        self.assertEqual(shared["degradation_reasons"], ["background_exit_nonzero"])
        self.assertEqual(shared["background_exit"], -15)
        self.assertIsNotNone(shared["common_server_window_ns"])
        self.assertIsNone(shared["useful_work"])

        dedicated = self.analyze({"role": "dedicated", "services": [], "rate": None,
                                  "clock": {}, "compressor": None, "background_exit": 1})
        self.assertEqual(dedicated["status"], "degraded")
        self.assertEqual(dedicated["degradation_reasons"], ["background_exit_nonzero"])
        self.assertIsNone(dedicated["useful_work"])

    def test_asymmetric_intersections_and_inverted_client_drift(self):
        value = clock()
        value["before"] = {
            "client": [
                bridge(-2_000_000, -1_999_000, CLIENT, -1_999_500),
                bridge(-1_000_000, -999_800, CLIENT, -999_950),
            ],
            "server": [
                bridge(-3_000_000, -2_997_000, SERVER, -2_999_000),
                bridge(-500_000, -499_900, SERVER, -499_920),
            ],
        }
        phases, gap = analysis.read_clock(value)
        # The tighter client packet gives offsets [-651,+551] around CLIENT.
        # The Mac endpoint is therefore [-551,+651] around MAC. The tighter
        # server bracket then gives offsets [-271,+331] around SERVER.
        self.assertEqual(analysis.map_endpoint(MAC + CLIENT, "before", phases, gap, "fixture"),
                         (SERVER_ZERO - 822, SERVER_ZERO + 982))

    def test_failures_contribute_to_ranks_and_suppress_verified_work(self):
        services = [self.service(failures={7: "timeout"}), self.service(1)]
        result = self.analyze(self.manifest(services))
        self.assertEqual(result["status"], "degraded")
        self.assertEqual(result["degradation_reasons"], ["probe_failures"])
        self.assertIsNone(result["useful_work"])
        self.assertIsNone(result["common_server_window_ns"])
        service = result["services"][0]
        self.assertEqual((service["scheduled"], service["completed"], service["failed"]), (16, 15, 1))
        self.assertEqual(service["failure_fraction"], 1 / 16)
        self.assertEqual(service["failures_by_status"], {"timeout": 1})
        self.assertEqual(service["first_p99_ns"], 3_000)
        self.assertIsNone(service["all_p99_ns"])
        self.assertIsNone(result["worst_service"]["all_p99_ns"])
        self.assertEqual(service["elapsed_ns"], 5_135_000_000)
        self.assertAlmostEqual(service["achieved_rps"], 15 / 5.135)
        self.assertEqual(service["all_release_within_10us_pct"], 100)
        self.assertIsNone(service["first_write_client_ns"])

        many = self.service(cycles=13, failures={103: "protocol_error"})
        # With 104 scheduled rows rank 103 is the last success. With the
        # failure discarded, rank 102 would hide the unique delayed success.
        self.mutate_row(many["raw"], 102, 10, MAC + CLIENT + 1_230_100_000)
        result = self.analyze(self.manifest([many], clock=clock(after=1_300_000_000)))
        self.assertEqual(result["services"][0]["all_p99_ns"], 100_000)

    def test_setup_failure_without_origin(self):
        services = [self.service(no_origin=True), self.service(1)]
        result = self.analyze(self.manifest(services))
        service, successful = result["services"]
        self.assertEqual(result["status"], "degraded")
        self.assertEqual(result["degradation_reasons"], ["probe_failures"])
        self.assertIsNone(service["origin_client_ns"])
        self.assertEqual(successful["origin_client_ns"], MAC + CLIENT)
        self.assertEqual((service["scheduled"], service["failed"]), (16, 16))
        self.assertEqual(service["failures_by_status"], {"setup_connect_error": 16})
        self.assertEqual(service["first_release_within_10us_pct"], 0)
        self.assertIsNone(service["first_p99_ns"])
        self.assertIsNone(service["achieved_rps"])
        self.assertIsNone(result["worst_service"]["achieved_rps"])
        self.assertIsNone(result["useful_work"])

    def test_empty_overlap_one_sample_and_missing_compressor(self):
        disjoint = [self.service(), self.service(1, phase=141_000_000)]
        result = self.analyze(self.manifest(disjoint, clock=clock(after=300_000_000)))
        self.assertEqual(result["degradation_reasons"], ["no_common_server_window"])
        self.assertIsNone(result["common_server_window_ns"])
        self.assertIsNone(result["useful_work"])

        manifest = self.manifest([self.service()])
        # Both endpoints are exactly at the bounds. Only the middle sample is
        # strictly inside, so there is no observed sample-to-sample span.
        write_table(self.root / manifest["compressor"], COMPRESSOR, [
            [SERVER_ZERO + 12_008, 0, 0, 0, 0],
            [SERVER_ZERO + 10_000_000, 1, 1, 65_536, 1024],
            [SERVER_ZERO + 134_936_968, 2, 2, 131_072, 2048],
        ])
        result = self.analyze(manifest)
        self.assertEqual(result["degradation_reasons"], ["insufficient_compressor_samples"])
        self.assertIsNone(result["useful_work"])

        manifest["compressor"] = None
        self.assertEqual(self.analyze(manifest)["degradation_reasons"], ["missing_compressor"])
        dedicated = {"role": "dedicated", "services": [], "compressor": self.compressor([0])}
        self.assertEqual(self.analyze(dedicated)["degradation_reasons"],
                         ["insufficient_compressor_samples"])

    def test_invalid_probe_rows_and_valid_numeric_formatting(self):
        for column, value, error in (
            (6, 63, "raw row differs"),
            (7, MAC + CLIENT + 11, "scheduling origin"),
            (9, MAC + CLIENT - 1, "timestamp order"),
            (11, "unrecognized", "result status"),
        ):
            with self.subTest(column=column):
                service = self.service()
                self.mutate_row(service["raw"], 1, column, value)
                with self.assertRaisesRegex(ValueError, error):
                    self.analyze(self.manifest([service]))

        service = self.service()
        self.mutate_row(service["raw"], 8, 4, 0)
        self.mutate_row(service["schedule"], 8, 4, 0, "\t")
        with self.assertRaisesRegex(ValueError, "connection alternation"):
            self.analyze(self.manifest([service]))

        service = self.service()
        self.mutate_row(service["schedule"], 0, 6, "00000000000000000000000000000000", "\t")
        self.assertEqual(self.analyze(self.manifest([service]))["status"], "ok")
        raw = self.root / service["raw"]
        raw.write_text("\n".join(raw.read_text().splitlines()[:-1]) + "\n")
        with self.assertRaisesRegex(ValueError, "row counts differ"):
            self.analyze(self.manifest([service]))

    def test_invalid_clock_drift_monotonicity_and_coverage(self):
        service = self.service()
        value = clock()
        value["before"]["client"].append(bridge(-9_000_000, -9_000_000, CLIENT + 10_000))
        with self.assertRaisesRegex(ValueError, "empty clock offset intersection"):
            self.analyze(self.manifest([service], clock=value))

        value = clock()
        value["before"]["server"].append(bridge(-11_000_000, -11_000_000, SERVER))
        with self.assertRaisesRegex(ValueError, "nonmonotonic packets"):
            self.analyze(self.manifest([service], clock=value))

        with self.assertRaisesRegex(ValueError, "insufficient clock coverage"):
            self.analyze(self.manifest([service], clock=clock(after=100_000_000)))

    def test_invalid_compressor_even_outside_window_and_cli_preserves_inputs(self):
        manifest = self.manifest([self.service()])
        self.save(manifest)
        original = self.trial.read_bytes()
        process = self.cli(output=self.trial)
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("overwrite an input", process.stderr)
        self.assertEqual(self.trial.read_bytes(), original)

        self.mutate_row(manifest["compressor"], 20, 3, 0)
        process = self.cli()
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("verified bytes must equal units", process.stderr)
        self.assertFalse(self.output.exists())

        self.output.write_text("previous analysis", encoding="utf-8")
        process = self.cli()
        self.assertNotEqual(process.returncode, 0)
        self.assertEqual(self.output.read_text(), "previous analysis")

        self.compressor()
        self.mutate_row(manifest["compressor"], 20, 1, 0)
        with self.assertRaisesRegex(ValueError, "nonmonotonic compressor"):
            self.analyze(manifest)


if __name__ == "__main__":
    unittest.main()
