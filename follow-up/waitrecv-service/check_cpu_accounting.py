"""Offline sampler and quantifier fixtures. No SSH or Linux host required."""

from copy import deepcopy
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import cpu_accounting as cpu


S = 1_000_000_000
SERVER_OFFSET = 3000 * S
CLIENT_OFFSET = 1000 * S
ORIGIN = 20 * S
READ_WIDTH = 2_000_000
HOST = "node0.jahnke-329924.cis-7000-fa26-pg0.utah.cloudlab.us"
CLIENT_BOOT = "02ba7db3-2e78-4005-91de-e9711f73217c"
IAS_TASKS = [(180, 75, 3), (183, 83, 2), (185, 85, 2), (186, 85, 2), (188, 88, 2)]


def put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def put_json(path, value):
    put(path, json.dumps(value) + "\n")


def proc_stat(path, pid, ticks, policy=0):
    fields = ["S"] + ["0"] * 38
    fields[19] = str(ticks)
    fields[38] = str(policy)
    put(path, f"{pid} (name with ) in it) " + " ".join(fields) + "\n")


def phase_clocks(mac):
    return {host: [{"mac_before": mac - 50_000, "remote": mac + offset, "mac_after": mac + 50_000}]
            for host, offset in (("server", SERVER_OFFSET), ("client", CLIENT_OFFSET))}


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.trial = self.root / "trial"
        self.proc = self.root / "proc"
        runtime = self.root / "junction"
        scheduler = self.root / "baseline/lib/caladan/iokerneld"
        self.server = {"node": "node0", "ssh": "user@amd114.utah.cloudlab.us", "root": str(self.root),
                       "boot": cpu.SERVER_BOOT, "ipv4": "10.10.1.1"}
        self.receipt = {"pid": 510, "argv": [str(runtime), "config"], "usr_mode": "stock",
                        "boot": cpu.SERVER_BOOT, "phase": {"boot": cpu.SERVER_BOOT, "iokernel": {"pid": 180}}}
        self.scheduler = {"pid": "180", "start_ticks": "75", "boot": cpu.SERVER_BOOT,
                          "threads": {str(tid): {"comm": "ias", "cpus": [core], "start_ticks": start}
                                      for tid, start, core in IAS_TASKS}}
        self.profile = cpu.make_profile(self.receipt, self.scheduler, self.server)
        self.boot_file = self.proc / "sys/kernel/random/boot_id"
        put(self.boot_file, cpu.SERVER_BOOT + "\n")
        for pid, ticks, exe, tasks in ((510, 132, runtime, [(510, 132, 4)]),
                                       (180, 75, scheduler, IAS_TASKS)):
            directory = self.proc / str(pid)
            proc_stat(directory / "stat", pid, ticks)
            put(exe, "synthetic executable\n")
            (directory / "exe").symlink_to(exe)
            for tid, start, core in tasks:
                task = directory / "task" / str(tid)
                proc_stat(task / "stat", tid, start)
                put(task / "status", f"Name:\ttask\nCpus_allowed_list:\t{core}\n")
                put(task / "schedstat", "10000 20 4\n")
        self.before = phase_clocks(18 * S)
        self.after = phase_clocks(34 * S)
        self.group = {"start_ns": ORIGIN + CLIENT_OFFSET, "boot": CLIENT_BOOT,
                      "vm": False, "diagnostic": False, "complete": True}
        self.write_trial()

    def write_trial(self):
        self.checkpoint = {"version": 2, "profile": self.profile, "argv": ["mock-ssh"],
                           "receipt": self.receipt, "scheduler": self.scheduler,
                           "server": {key: self.server[key] for key in ("boot", "root")}}
        put_json(self.trial / cpu.CHECKPOINT, self.checkpoint)
        put_json(self.trial / cpu.FINISH, {"returncode": 0, "workload_raised": False, "errors": []})
        put_json(self.trial / cpu.CLOCK_BEFORE, self.before)
        put_json(self.trial / cpu.CLOCK_AFTER, self.after)
        put_json(self.trial / "client/group.json", self.group)
        sampled = cpu.snapshot(self.proc, HOST, self.profile, 0)
        self.rows = []
        for index in range(19):
            center = SERVER_OFFSET + ORIGIN + (7 + index) * S // 2
            row = deepcopy(sampled)
            row.update(seq=index, before_ns=center - READ_WIDTH // 2, after_ns=center + READ_WIDTH // 2,
                       run_ns={"510": index * S // 4, "180": index * S // 2,
                               "183": index * S // 200, "185": index * S // 100,
                               "186": index * S * 3 // 200, "188": index * S // 50})
            self.rows.append(row)
        self.write_rows(self.rows)

    def write_rows(self, rows):
        stop = {"kind": "stop", "seq": len(rows), "at_ns": rows[-1]["after_ns"] + 1}
        put(self.trial / cpu.SAMPLES, "".join(json.dumps(row) + "\n" for row in [*rows, stop]))

    def test_scored_window(self):
        result = cpu.reduce(self.trial)
        self.assertEqual(result["sample_count"], 15)
        self.assertEqual(result["validated_sample_count"], 19)
        self.assertEqual(result["covered_seconds"], 7)
        self.assertEqual(result["covered_seconds_bounds"], [6.998, 7.002])
        self.assertEqual(result["first_snapshot_server_ns_bounds"][0], self.rows[2]["before_ns"])
        self.assertEqual(result["last_snapshot_server_ns_bounds"][1], self.rows[16]["after_ns"])
        self.assertEqual(result["cpu_fraction"], {"foreground": 0.5, "ias_poll": 1.0,
                                                 "ias_control": 0.1, "total": 1.6})
        self.assertEqual(result["cpu_run_ns"]["total"], 11_200_000_000)
        self.assertEqual(result["cpu_run_ns"]["ias_control"], 700_000_000)
        self.assertEqual([info["tid"] for info in result["roles"]["ias_control"]], [183, 185, 186, 188])
        self.assertEqual({role: {info["cpu"] for info in members} for role, members in result["roles"].items()},
                         {"foreground": {4}, "ias_poll": {3}, "ias_control": {2}})
        self.assertEqual((result["host"], result["client_boot"], result["usr_mode"]), (HOST, CLIENT_BOOT, "stock"))

    def test_same_affinity_replacement(self):
        rows = deepcopy(self.rows)
        row = rows[-1]
        row["threads"]["199"] = dict(row["threads"].pop("183"), tid=199)
        row["run_ns"]["199"] = row["run_ns"].pop("183")
        self.write_rows(rows)
        with self.assertRaisesRegex(ValueError, "membership"):
            cpu.reduce(self.trial)

        # The replacement has the same placement, policy and schedstat as the removed helper.
        task = self.proc / "180/task/199"
        (self.proc / "180/task/183").rename(task)
        proc_stat(task / "stat", 199, 283)
        with self.assertRaisesRegex(ValueError, "membership"):
            cpu.snapshot(self.proc, HOST, self.profile, 1)

    def test_reject_invalid_rows_anywhere(self):
        mutations = [
            ("boot", lambda row: row.update(boot="vm-boot")),
            ("hostname", lambda row: row.update(host="wrong-host")),
            ("affinity", lambda row: row["threads"]["183"].update(cpu=4)),
            ("SCHED_OTHER", lambda row: row["threads"]["183"].update(policy=1)),
            ("thread incarnation", lambda row: row["threads"]["183"].update(start_ticks=93)),
            ("process or thread incarnation changed", lambda row: row["threads"]["510"].update(exe_inode=999)),
            ("process start", lambda row: row["threads"]["180"].update(process_start_ticks=76)),
            ("membership", lambda row: row["threads"].pop("188")),
            ("out-of-sequence", lambda row: row.update(seq=19)),
            ("nonmonotonic sample", lambda row: row.update(before_ns=1, after_ns=2)),
            ("nonmonotonic schedstat", lambda row: row["run_ns"].update({"183": 0})),
        ]
        for reason, mutate in mutations:
            with self.subTest(reason=reason):
                rows = deepcopy(self.rows)
                mutate(rows[-1])  # Even evidence after the scored interval must agree.
                self.write_rows(rows)
                with self.assertRaisesRegex(ValueError, reason):
                    cpu.reduce(self.trial)

    def test_incomplete_or_short_sampling(self):
        self.write_rows(self.rows[:12])
        with self.assertRaisesRegex(ValueError, "shorter than five seconds"):
            cpu.reduce(self.trial)
        self.write_rows(self.rows[:3])
        with self.assertRaisesRegex(ValueError, "fewer than two"):
            cpu.reduce(self.trial)
        path = self.trial / cpu.SAMPLES
        raw = "".join(json.dumps(row) + "\n" for row in self.rows)
        put(path, raw)
        with self.assertRaisesRegex(ValueError, "missing sampler stop"):
            cpu.reduce(self.trial)
        put(path, raw + '{"kind": "stop"')
        with self.assertRaisesRegex(ValueError, "partial"):
            cpu.reduce(self.trial)

    def test_empty_clock_offset_intersection(self):
        bad = deepcopy(self.after)
        bad["server"][0]["remote"] += S
        put_json(self.trial / cpu.CLOCK_AFTER, bad)
        with self.assertRaisesRegex(ValueError, "empty clock offset intersection"):
            cpu.reduce(self.trial)

    def test_client_group_provenance_and_completion(self):
        group_path = self.trial / "client/group.json"
        for field in ("vm", "diagnostic", "diagnostics"):
            with self.subTest(field=field):
                put_json(group_path, {**self.group, field: True})
                with self.assertRaisesRegex(ValueError, "ordinary physical"):
                    cpu.reduce(self.trial)
        for field in ("vm", "diagnostic", "boot", "complete"):
            with self.subTest(missing=field):
                group = self.group.copy()
                del group[field]
                put_json(group_path, group)
                with self.assertRaises(ValueError):
                    cpu.reduce(self.trial)

        put_json(group_path, {**self.group, "boot": "other-client"})
        with self.assertRaisesRegex(ValueError, "client group boot mismatch"):
            cpu.reduce(self.trial)
        put_json(group_path, {**self.group, "complete": False})
        with self.assertRaisesRegex(ValueError, "did not complete cleanly"):
            cpu.reduce(self.trial)
        failed = self.group.copy()
        del failed["complete"]
        failed.update(error="ValueError('physical start cutoff')")
        self.assertIn("start_ns", failed)
        for group in (failed, dict(failed, complete=True)):
            put_json(group_path, group)
            with self.assertRaisesRegex(ValueError, "did not complete cleanly"):
                cpu.reduce(self.trial)

        group_path.unlink()
        with self.assertRaises(FileNotFoundError):
            cpu.reduce(self.trial)

    def test_placement_and_server_receipt(self):
        self.assertNotIn("hostname", self.server)
        self.assertNotIn("host", self.server)
        self.assertEqual(self.profile["host"], HOST)
        native = dict(self.receipt, usr_mode="native")
        self.assertEqual(cpu.make_profile(native, self.scheduler, self.server)["usr_mode"], "native")
        for component in ("server", "receipt", "phase", "scheduler"):
            with self.subTest(component=component):
                records = deepcopy(dict(server=self.server, receipt=self.receipt, scheduler=self.scheduler))
                target = records["receipt"]["phase"] if component == "phase" else records[component]
                target["boot"] = "other-server"
                with self.assertRaisesRegex(ValueError, "boot mismatch"):
                    cpu.make_profile(**records)
        checkpoint = deepcopy(self.checkpoint)
        for mode in ("diagnostic", None):
            with self.subTest(mode=mode):
                checkpoint["receipt"]["usr_mode"] = mode
                put_json(self.trial / cpu.CHECKPOINT, checkpoint)
                with self.assertRaisesRegex(ValueError, "ordinary stock or native receipt"):
                    cpu.reduce(self.trial)

    def test_scheduler_thread_receipt(self):
        scheduler = deepcopy(self.scheduler)
        scheduler["threads"]["183"]["cpus"] = [3]
        with self.assertRaisesRegex(ValueError, "affinity mismatch"):
            cpu.make_profile(self.receipt, scheduler, self.server)
        scheduler["threads"]["183"]["cpus"] = [2]
        scheduler["threads"]["183"]["start_ticks"] = 93
        profile = cpu.make_profile(self.receipt, scheduler, self.server)
        with self.assertRaisesRegex(ValueError, "thread incarnation mismatch"):
            cpu.snapshot(self.proc, HOST, profile, 0)

        # The stock lifecycle receipt provides only comm and cpus per TID.
        for member in scheduler["threads"].values():
            del member["start_ticks"]
        self.scheduler = scheduler
        for mapping, pid in ((self.receipt.setdefault("exe", {}), 510), (self.receipt["phase"]["iokernel"], 180)):
            exe = self.proc / str(pid) / "exe"
            st = exe.stat()
            mapping.update(path=os.readlink(exe), inode=st.st_ino, device=[os.major(st.st_dev), os.minor(st.st_dev)])
        self.profile = cpu.make_profile(self.receipt, self.scheduler, self.server)
        self.write_trial()
        self.assertGreater(cpu.reduce(self.trial)["covered_seconds"], 5)
        first = cpu.snapshot(self.proc, HOST, self.profile, 0)
        capture = self.root / "plain-stock-observe"
        child = ("import json, sys, time\nprint(sys.argv[1],flush=True)\nsys.stdin.buffer.read()\n"
                 "print(json.dumps(dict(kind='stop',seq=1,at_ns=time.monotonic_ns())),flush=True)")
        def sshfn(server, argv):
            self.assertEqual(json.loads(argv[-1]), self.profile)
            return [sys.executable, "-u", "-c", child, json.dumps(first)]
        timing = iter([self.before, self.after])
        with cpu.observe(capture, self.receipt, self.scheduler, sshfn, self.server, lambda: next(timing)):
            self.assertTrue((capture / cpu.SAMPLES).is_file())
        rows = [json.loads(x) for x in (self.trial / cpu.SAMPLES).read_text().splitlines()]
        rows[1]["threads"]["183"]["start_ticks"] += 1
        (self.trial / cpu.SAMPLES).write_text("".join(json.dumps(x) + "\n" for x in rows))
        with self.assertRaisesRegex(ValueError, "incarnation changed"):
            cpu.reduce(self.trial)
        self.profile["foreground"]["file"]["inode"] += 1
        with self.assertRaisesRegex(ValueError, "inode"):
            cpu.snapshot(self.proc, HOST, self.profile, 0)

    def test_emitted_sampler_reads_proc_fixture(self):
        source = cpu.sampler_source()
        compile(source, "<sampler>", "exec")
        definitions = source.rsplit("\nsampler_main()", 1)[0]
        remote = {}
        exec(compile(definitions, "<sampler definitions>", "exec"), remote)
        sample = remote["snapshot"](self.proc, HOST, self.profile, 0)
        cpu.validate_sample(sample, self.profile, 0)
        self.assertEqual(sample["threads"]["510"]["start_ticks"], 132)
        self.assertEqual(sample["run_ns"], dict.fromkeys(("510", "180", "183", "185", "186", "188"), 10000))
        task = self.proc / "180/task/183"
        put(task / "status", "Cpus_allowed_list:\t2-3\n")
        with self.assertRaisesRegex(ValueError, "affinity"):
            remote["snapshot"](self.proc, HOST, self.profile, 1)
        put(task / "status", "Cpus_allowed_list:\t2\n")
        proc_stat(task / "stat", 183, 83, policy=1)
        with self.assertRaisesRegex(ValueError, "SCHED_OTHER"):
            remote["snapshot"](self.proc, HOST, self.profile, 1)
        proc_stat(task / "stat", 183, 93)
        with self.assertRaisesRegex(ValueError, "thread incarnation mismatch"):
            remote["snapshot"](self.proc, HOST, self.profile, 1)
        proc_stat(task / "stat", 183, 83)
        proc_stat(self.proc / "180/stat", 180, 76)
        with self.assertRaisesRegex(ValueError, "process start mismatch"):
            remote["snapshot"](self.proc, HOST, self.profile, 1)
        proc_stat(self.proc / "180/stat", 180, 75)
        (self.proc / "180/task/199").mkdir()
        with self.assertRaisesRegex(ValueError, "membership"):
            remote["snapshot"](self.proc, HOST, self.profile, 1)
        (self.proc / "180/task/199").rmdir()
        put(self.boot_file, "different boot\n")
        with self.assertRaisesRegex(ValueError, "boot or hostname mismatch"):
            remote["snapshot"](self.proc, HOST, self.profile, 1)

    def test_context_closes_stdin_and_keeps_original_failure(self):
        capture = self.root / "capture"
        calls = []
        sample = cpu.snapshot(self.proc, HOST, self.profile, 0)
        child = (
            "import json, sys, time\n"
            "print(sys.argv[1], flush=True)\n"
            "sys.stdin.buffer.read()\n"
            "print(json.dumps(dict(kind='stop', seq=1, at_ns=time.monotonic_ns())), flush=True)\n"
        )

        def sshfn(server, argv):
            self.assertIs(server, self.server)
            self.assertEqual(argv[:9], ["sudo", "-n", "taskset", "-c", "0", "python3", "-B", "-u", "-c"])
            compile(argv[9], "<sampler argv>", "exec")
            self.assertEqual(json.loads(argv[10]), self.profile)
            return [sys.executable, "-u", "-c", child, json.dumps(sample)]

        def clocks():
            calls.append("clock")
            if len(calls) == 1:
                return self.before
            rows = (capture / cpu.SAMPLES).read_text().splitlines()
            self.assertEqual(json.loads(rows[-1])["kind"], "stop")
            raise OSError("after clocks failed")

        with self.assertRaisesRegex(LookupError, "client failed"):
            with cpu.observe(capture, self.receipt, self.scheduler, sshfn, self.server, clocks):
                self.assertEqual(len(calls), 1)
                raise LookupError("client failed")
        self.assertEqual(len(calls), 2)
        finish = json.loads((capture / cpu.FINISH).read_text())
        self.assertEqual(finish, {"returncode": 0, "workload_raised": True,
                                  "errors": ["after clocks: after clocks failed"]})


if __name__ == "__main__":
    unittest.main()
