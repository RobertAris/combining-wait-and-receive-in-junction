#!/usr/bin/env python3
"""Offline producer-shaped fixtures for the borrowed-receive analysis."""

import csv
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import analyze_trials as analysis
import run_study


SHA = "9a8e609313ecf2ec04c1f6d8e844c23ecf8231f8ba82384699c44dbd4bc05ac3"
ROW_HEADER = (
    "index", "phase", "connection", "intended_ns", "send_ns", "complete_ns",
    "send_lag_ns", "latency_ns", "bytes_sent", "status", "release_ns",
)
# Recorded from run_trials.design for seed 20261202125. Codes are native0,
# borrow0, native50, borrow50. Each row is one ordered size sub-block.
ORDER = (
    (1, 64, "2310"), (1, 4096, "1230"), (2, 4096, "2013"), (2, 64, "0132"),
    (3, 64, "3021"), (3, 4096, "3102"), (4, 4096, "0321"), (4, 64, "1203"),
    (5, 64, "0321"), (5, 4096, "0231"),
)
CPU_CHANGE = (-3000, 0, 3000, -6000, 6000)


def write_json(path, value):
    path.write_text(json.dumps(value) + "\n", encoding="utf-8")


def fixture_manifest(warmup, count):
    cases = []
    for block, size, order in ORDER:
        for sequence, arm in enumerate(order):
            variant, hold = (("native", 0), ("borrow", 0), ("native", 50), ("borrow", 50))[int(arm)]
            cases.append(dict(id=f"b{block}-s{size}-{variant}-h{hold}", variant=variant, hold_us=hold,
                              block=block, sequence=sequence, size=size, registered=64,
                              active=8, count=count, warmup=warmup, rate=1000))
    return dict(schema_version=1, purpose="performance", backend="dpdk", seed=20261202125,
                generator="c-poll-v1", cases=cases)


def fixture_deployment():
    return dict(
        study_key="fixture", generator="c-poll-v1", backend="dpdk",
        server_ssh="benchmark@server.example", client_ssh="benchmark@client.example",
        server_root="/server", client_root="/client", guest_ip="192.0.2.1",
        server_config="/server/directpath-qs.config", iokernel_pid=31, client_cpu=8,
        base_port=41000, drain_seconds=4,
    )


def fixture_plans(study, deployment):
    copied = dict(study, cases=[dict(c, variant="native") for c in study["cases"]])
    for case, (_, plan) in zip(study["cases"], run_study.make_plan(copied, deployment)):
        args = plan["server_argv"]
        args[args.index("--mode") + 1] = case["variant"]
        args.insert(args.index("/server/bench/echo-server") - 1, f"--env=JUNCTION_HOLD_US={case['hold_us']}")
        yield case, plan


def write_requests(path, case):
    summaries = {}
    extra = 20 if case["variant"] == "borrow" else 0
    hold = case["hold_us"] * 1000
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(ROW_HEADER)
        index = 0
        for phase, count, origin in (("warmup", case["warmup"], 1_000_000_000),
                                     ("measure", case["count"], 2_000_000_000)):
            for local in range(count):
                intended = origin + 1_000_000 * local
                release = 30 + local
                send = 50 + local
                latency = 200 + local + extra + hold
                writer.writerow((index, phase, local, intended, intended + send, intended + latency,
                                 send, latency, case["size"], "ok", intended + release))
                index += 1
            summaries[phase] = dict(
                requested=count, sent=count, validated=count, status_counts={"ok": count},
                elapsed_ns=intended + latency - origin, latency_p99_ns=latency, send_lag_p99_ns=send,
            )
    return summaries


def fingerprint(path):
    raw = path.read_bytes()
    return dict(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())


def bind_artifacts(run, execution):
    names = ("server/host.json", "server/server.log", "client/requests.csv", "client/summary.json")
    execution["artifacts"] = {name: fingerprint(run / name) for name in names}
    write_json(run / "execution.json", execution)


def write_trial(root, case, plan, position):
    run = root / "runs" / case["id"]
    (run / "server").mkdir(parents=True)
    (run / "client").mkdir()
    write_json(run / "case.json", case)
    borrowed = case["variant"] == "borrow"
    completions = case["warmup"] + case["count"]
    guest_cpu = 9000 + (CPU_CHANGE[case["block"] - 1] if borrowed else 0)
    guest = dict(
        mode=case["variant"], warmup_completed=case["warmup"], measured_completed=case["count"],
        cpu_start_ns=500, cpu_end_ns=500 + guest_cpu, size=case["size"], registered=64, errors=0,
    )
    lease = dict(
        mode=case["variant"], hold_us=case["hold_us"], data_batches=completions, records=completions,
        bytes=completions * case["size"], max_batch_payload=case["size"],
        max_batch_backing=8192 if borrowed else 0, outstanding_at_end=0,
        release_calls=completions if borrowed else 0, served=case["count"],
    )
    (run / "server/server.log").write_text(
        "directpath enabled\nPCI 0000:41:00.0\nselected queue steering mode\n"
        f"LISTENING {plan['port']}\nMEASURE_START\nMEASURE_END\n"
        f"LEASE_STATS {json.dumps(lease)}\n{json.dumps(guest)}\n",
        encoding="utf-8",
    )
    server = plan["server_argv"]
    write_json(run / "server/host.json", dict(
        complete=True, errors=[], log_complete=True, returncode=0,
        command=server[server.index("--") + 1:],
        runtime_pid=47, network_pid=31, network_exe="/server/baseline/lib/caladan/iokerneld",
        clock_ticks_per_second=100, runtime_cpu_ns=90_000_000, iokernel_cpu_ns=10_000_000,
        samples=dict(
            start=dict(
                runtime=dict(pid=47, starttime=900, utime=20, stime=4,
                             stat_read_before_ns=1_000_000_000, stat_read_after_ns=1_000_001_000),
                iokernel=dict(pid=31, starttime=500, utime=600, stime=12,
                              stat_read_before_ns=1_000_002_000, stat_read_after_ns=1_000_003_000),
            ),
            end=dict(
                runtime=dict(pid=47, starttime=900, utime=28, stime=5,
                             stat_read_before_ns=2_000_000_000, stat_read_after_ns=2_000_001_000),
                iokernel=dict(pid=31, starttime=500, utime=600, stime=13,
                              stat_read_before_ns=2_000_002_000, stat_read_after_ns=2_000_003_000),
            ),
        ),
    ))
    config = {key: case[key] for key in ("registered", "active", "warmup", "count", "size", "rate")}
    config.update(generator="c-poll-v1", pacing="spin", library_sha256=SHA,
                  library="/client/bench/libwrphase.so", host="192.0.2.1", port=plan["port"],
                  drain_seconds=4.0)
    phases = write_requests(run / "client/requests.csv", case)
    write_json(run / "client/summary.json", dict(complete=True, errors=[], config=config, phases=phases))
    server = list(server)
    server[3] = "DROP_PRIV_UID=1000"
    client = ["timeout", "--kill-after=5s", f"{plan['client_timeout']}s", "env", "LC_ALL=C",
              *plan["client_argv"]]
    started = datetime(2026, 12, 2, tzinfo=timezone.utc) + timedelta(minutes=position)
    bind_artifacts(run, dict(schema_version=1, complete=True, errors=[], server_exit=0, client_exit=0,
                             started_at=started.isoformat(),
                             finished_at=(started + timedelta(minutes=1)).isoformat(),
                             plan=plan, server_argv=server, client_argv=client,
                             node_names={"server": "server", "client": "client"}))


def read_csv(path):
    with path.open(newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


class AnalysisChecks(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name) / "study"
        self.root.mkdir()
        self.output = self.root.parent / "results"

    def fixture(self, complete=False, executed_base_port=41000):
        # Keep the production design validation, with just five requests per fixture arm.
        override = patch.dict(analysis.WORKLOAD, warmup=2, count=3)
        override.start()
        self.addCleanup(override.stop)
        manifest = fixture_manifest(warmup=2, count=3)
        write_json(self.root / "study.json", manifest)
        deployment = fixture_deployment()
        write_json(self.root / "deployment.json", deployment)
        frozen = [plan for _, plan in fixture_plans(manifest, deployment)]
        write_json(self.root / "commands.json", frozen)
        plans = list(fixture_plans(manifest, dict(deployment, base_port=executed_base_port)))
        for position, (case, plan) in enumerate(plans if complete else plans[:1]):
            write_trial(self.root, case, plan, position)
        return self.root / "runs" / plans[0][0]["id"]

    def assert_rejected(self, pattern):
        with self.assertRaisesRegex(ValueError, pattern):
            analysis.analyze(self.root, self.output)
        self.assertFalse(self.output.exists())

    def test_production_design(self):
        study = fixture_manifest(warmup=5000, count=10000)
        self.assertEqual(analysis.study_cases(study), study["cases"])
        study["cases"][-1] = study["cases"][0]
        with self.assertRaisesRegex(ValueError, "case 40"):
            analysis.study_cases(study)

    def test_nearest_rank(self):
        self.assertEqual(analysis.p99([99999, *range(99)]), 98)
        self.assertEqual(analysis.p99(list(range(101))), 99)

    def test_complete_outputs_and_paired_formulae(self):
        self.fixture(complete=True)
        self.output.mkdir()
        analysis.analyze(self.root, self.output)
        trials = read_csv(self.output / "trials.csv")
        pairs = read_csv(self.output / "paired.csv")
        summary = read_csv(self.output / "summary.csv")
        method = json.loads((self.output / "method.json").read_text(encoding="utf-8"))
        for key in ("study", "deployment", "commands"):
            name = f"{key}.json"
            self.assertEqual(method[key], dict(path=name, **fingerprint(self.root / name)))
        self.assertEqual(len(trials), 40)
        self.assertEqual(len(pairs), 20)
        trial = next(t for t in trials if t["id"] == "b1-s64-borrow-h0")
        expected = dict(guest_cpu_ns="6000", runtime_cpu_ns="90000000", iokernel_cpu_ns="10000000",
                        guest_cpu_us_per_completion="2.0", intended_p99_ns="222",
                        release_to_completion_p99_ns="190", release_delay_p99_ns="32",
                        bytes="320", max_batch_backing="8192", release_calls="5")
        self.assertEqual({key: trial[key] for key in expected}, expected)
        self.assertAlmostEqual(float(trial["iokernel_cpu_us_per_completion"]), 10_000 / 3)
        pair = pairs[0]
        self.assertEqual((pair["borrowed_id"], pair["copied_id"]),
                         ("b1-s64-borrow-h0", "b1-s64-native-h0"))
        self.assertEqual((pair["guest_cpu_us_per_completion"], pair["intended_p99_ns"],
                          pair["release_delay_p99_ns"], pair["max_batch_backing"]),
                         ("-1.0", "20", "0", "8192"))
        entry = next(s for s in summary if (s["size"], s["hold_us"], s["metric"]) ==
                     ("64", "0", "guest_cpu_us_per_completion"))
        self.assertEqual(tuple(entry[key] for key in ("blocks", "median", "minimum", "maximum",
                                                     "negative", "zero", "positive")),
                         ("5", "0.0", "-2.0", "2.0", "2", "1", "2"))

    def test_missing_case(self):
        self.fixture()
        self.assert_rejected(r"runs/b1-s64-borrow-h50.*execution.json")

    def test_consistent_receipts_differ_from_frozen_deployment(self):
        self.fixture(complete=True, executed_base_port=42000)
        self.assert_rejected(r"runs/b1-s64-native-h50.*plan differs from the frozen launch")

    def test_frozen_commands_must_match_replay_order(self):
        self.fixture()
        path = self.root / "commands.json"
        commands = json.loads(path.read_text(encoding="utf-8"))
        commands[0], commands[1] = commands[1], commands[0]
        write_json(path, commands)
        self.assert_rejected(r"commands.json: plan for b1-s64-native-h50 differs")

    def test_swapped_execution_intervals_with_frozen_plans(self):
        first = self.fixture(complete=True)
        first_path = first / "execution.json"
        second_path = first.with_name("b1-s64-borrow-h50") / "execution.json"
        earlier = json.loads(first_path.read_text(encoding="utf-8"))
        later = json.loads(second_path.read_text(encoding="utf-8"))
        for key in ("started_at", "finished_at"):
            earlier[key], later[key] = later[key], earlier[key]
        write_json(first_path, earlier)
        write_json(second_path, later)
        self.assert_rejected(r"runs/b1-s64-borrow-h50.*started_at precedes.*frozen order")

    def test_overlapping_execution_intervals_in_frozen_order(self):
        run = self.fixture(complete=True)
        path = run / "execution.json"
        execution = json.loads(path.read_text(encoding="utf-8"))
        # This is one microsecond after the second case starts, expressed at another UTC offset.
        execution["finished_at"] = "2026-12-01T19:01:00.000001-05:00"
        write_json(path, execution)
        self.assert_rejected(r"runs/b1-s64-borrow-h50.*started_at precedes.*frozen order")

    def test_invalid_execution_interval(self):
        run = self.fixture()
        path = run / "execution.json"
        original = json.loads(path.read_text(encoding="utf-8"))
        for key, value, message in (
            ("started_at", None, "started_at: expected"),
            ("started_at", "2026-02-30T00:00:00Z", "started_at: expected"),
            ("finished_at", "2026-12-02T00:01:00", "finished_at: expected"),
            ("finished_at", original["started_at"], "finished_at must follow started_at"),
            ("finished_at", "2026-12-01T23:59:00Z", "finished_at must follow started_at"),
        ):
            with self.subTest(key=key, value=value):
                write_json(path, {**original, key: value})
                self.assert_rejected(message)

    def test_executed_hold_differs_from_plan(self):
        run = self.fixture()
        path = run / "execution.json"
        execution = json.loads(path.read_text(encoding="utf-8"))
        args = execution["server_argv"]
        args[args.index("--env=JUNCTION_HOLD_US=50")] = "--env=JUNCTION_HOLD_US=0"
        write_json(path, execution)
        self.assert_rejected("executed server argv differs")

    def test_unbound_edit(self):
        run = self.fixture()
        with (run / "client/requests.csv").open("a", encoding="utf-8") as file:
            file.write("bad\n")
        self.assert_rejected("SHA-256 differs")

    def test_bad_raw_row_with_current_fingerprint(self):
        run = self.fixture()
        path = run / "client/requests.csv"
        rows = read_csv(path)
        rows[-1]["latency_ns"] = "123"
        with path.open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, ROW_HEADER)
            writer.writeheader()
            writer.writerows(rows)
        bind_artifacts(run, json.loads((run / "execution.json").read_text(encoding="utf-8")))
        self.assert_rejected("recorded latency or send lag")

    def test_phase_release_order_and_connection_fifo(self):
        # Two streams with timestamps in milliseconds. Both sends and completions
        # can overtake another stream. The two rows on stream 0 tie.
        times = [(5, 7, 9), (6, 6, 8), (6, 7, 9), (6, 8, 10)]
        ns = 1_000_000
        case = dict(active=2, size=64, rate=1000)

        def replay(timings):
            rows = []
            for index, (release, send, complete) in enumerate(timings):
                intended = index + 1
                row = (index + 2, "measure", index % 2, intended * ns, send * ns,
                       complete * ns, (send - intended) * ns, (complete - intended) * ns,
                       64, "ok", release * ns)
                rows.append(tuple(map(str, row)))
            return analysis.read_phase(iter(rows), ROW_HEADER, "measure", 2, len(rows), case)

        self.assertEqual(replay(times), (ns, 10 * ns, dict(
            intended_p99_ns=8 * ns, release_to_completion_p99_ns=4 * ns,
            release_delay_p99_ns=4 * ns, send_lag_p99_ns=6 * ns,
        )))
        for timing, message in (
            ((5, 7, 9), "release_ns goes backwards within measure"),
            ((6, 6, 9), "send_ns goes backwards on connection 0"),
            ((6, 7, 8), "complete_ns goes backwards on connection 0"),
        ):
            with self.subTest(timing=timing), self.assertRaisesRegex(ValueError, message):
                replay([*times[:2], timing, times[3]])

    def test_one_tick_cpu_discrepancy_with_current_fingerprint(self):
        run = self.fixture()
        path = run / "server/host.json"
        original = json.loads(path.read_text(encoding="utf-8"))
        execution = json.loads((run / "execution.json").read_text(encoding="utf-8"))
        for key in ("runtime_cpu_ns", "iokernel_cpu_ns"):
            with self.subTest(key=key):
                host = dict(original)
                host[key] += 10_000_000
                write_json(path, host)
                bind_artifacts(run, execution)
                self.assert_rejected(rf"server/host.json: {key}: expected")

    def test_cpu_tick_conversion_and_sample_identity(self):
        run = self.fixture()
        host = json.loads((run / "server/host.json").read_text(encoding="utf-8"))
        plan = json.loads((run / "execution.json").read_text(encoding="utf-8"))["plan"]
        host.update(clock_ticks_per_second=7, runtime_cpu_ns=1_285_714_285, iokernel_cpu_ns=142_857_142)
        self.assertEqual(analysis.validate_host(host, plan), dict(
            clock_ticks_per_second=7, runtime_cpu_ns=1_285_714_285, iokernel_cpu_ns=142_857_142,
        ))
        runtime = host["samples"]["end"]["runtime"]
        for key, bad in (("pid", 48), ("starttime", 901), ("utime", 19),
                         ("stat_read_before_ns", 999_999_999), ("stat_read_after_ns", 1_999_999_999),
                         ("stat_read_after_ns", None)):
            with self.subTest(key=key), patch.dict(runtime, {key: bad}):
                with self.assertRaisesRegex(ValueError, rf"runtime CPU samples: {key}:"):
                    analysis.validate_host(host, plan)

    def test_disjoint_host_windows_with_valid_cpu_ticks(self):
        run = self.fixture()
        path = run / "server/host.json"
        host = json.loads(path.read_text(encoding="utf-8"))
        execution = json.loads((run / "execution.json").read_text(encoding="utf-8"))
        for phase, before in (("start", 3_000_000_000), ("end", 4_000_000_000)):
            host["samples"][phase]["iokernel"].update(
                stat_read_before_ns=before, stat_read_after_ns=before + 1_000,
            )
        write_json(path, host)
        bind_artifacts(run, execution)
        self.assert_rejected(r"server/host.json: runtime and iokernel CPU sampling windows lack guaranteed overlap")

        # The outer bounds overlap here, but the latest start read can still
        # occur after the earliest end read.
        host["samples"]["start"]["iokernel"].update(
            stat_read_before_ns=1_999_999_000, stat_read_after_ns=2_000_000_500,
        )
        write_json(path, host)
        bind_artifacts(run, execution)
        self.assert_rejected(r"server/host.json: runtime and iokernel CPU sampling windows lack guaranteed overlap")

    def test_wrong_block_log_and_port_with_fresh_fingerprint(self):
        first = self.fixture(complete=True)
        case = json.loads((first / "case.json").read_text())
        other = next(d for d in first.parent.iterdir() if d != first and
                     all(json.loads((d / "case.json").read_text())[k] == case[k]
                         for k in ("size","hold_us","variant")))
        (first / "server/server.log").write_bytes((other / "server/server.log").read_bytes())
        bind_artifacts(first, json.loads((first / "execution.json").read_text()))
        self.assert_rejected("listening port or measurement marker")

    def test_reported_warmup_interval_overlaps_measured_phase(self):
        run = self.fixture()
        path = run / "client/summary.json"
        obj = json.loads(path.read_text())
        obj["phases"]["warmup"]["elapsed_ns"] = 1000000001
        write_json(path,obj)
        bind_artifacts(run,json.loads((run / "execution.json").read_text()))
        self.assert_rejected("measurement phase begins before warm-up completes")

    def test_missing_measurement_with_current_fingerprint(self):
        run = self.fixture()
        path = run / "client/requests.csv"
        rows = path.read_text(encoding="utf-8").splitlines()
        path.write_text("\n".join(rows[:-1]) + "\n", encoding="utf-8")
        bind_artifacts(run, json.loads((run / "execution.json").read_text(encoding="utf-8")))
        self.assert_rejected("missing measure row 2")

    def test_lease_and_client_treatment_mismatch(self):
        run = self.fixture()
        execution = json.loads((run / "execution.json").read_text(encoding="utf-8"))
        path = run / "server/server.log"
        original = path.read_text(encoding="utf-8")
        path.write_text(original.replace('"outstanding_at_end": 0', '"outstanding_at_end": 1'),
                        encoding="utf-8")
        bind_artifacts(run, execution)
        self.assert_rejected("unretired leases")

        path.write_text(original, encoding="utf-8")
        client = run / "client/summary.json"
        summary = json.loads(client.read_text(encoding="utf-8"))
        summary["config"]["library_sha256"] = "0" * 64
        write_json(client, summary)
        bind_artifacts(run, execution)
        self.assert_rejected("library_sha256")

    def test_peak_batch_payload_requires_bytes_for_other_records(self):
        case = next(case for case in fixture_manifest(5000, 10000)["cases"]
                    if case["size"] == 64 and case["variant"] == "borrow")
        lease = dict(
            mode=case["variant"], hold_us=case["hold_us"], data_batches=120_000, records=960_000,
            bytes=960_000, max_batch_payload=8, max_batch_backing=8192, outstanding_at_end=0,
            release_calls=120_000,
        )
        self.assertEqual(analysis.validate_lease(lease, case)["max_batch_payload"], 8)
        lease["max_batch_payload"] = 64
        with self.assertRaisesRegex(ValueError, "maximum batch payload leaves too few bytes"):
            analysis.validate_lease(lease, case)


if __name__ == "__main__":
    unittest.main()
