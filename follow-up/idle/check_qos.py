#!/usr/bin/env python3
"""Offline holder checks using temporary files, fake identity, time and device I/O."""

from contextlib import ExitStack, contextmanager, redirect_stderr
import io
import json
from pathlib import Path
import select
import signal
import stat
import struct
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
import hold_qos as qos


# Literal nodenames and boot UUIDs from the archived pre-calibration inventories.
INVENTORY = {
    "server": ("node0.jahnke-329924.cis-7000-fa26-pg0.utah.cloudlab.us",
               "55c9e9ad-ad82-4822-b0e4-807c6e312591", "amd114"),
    "client": ("node1.jahnke-329924.cis-7000-fa26-pg0.utah.cloudlab.us",
               "02ba7db3-2e78-4005-91de-e9711f73217c", "amd117"),
}


class Clock:
    def __init__(self):
        self.mono = 12_000_000_000
        self.wall = qos.LATEST_LAUNCH - 10 * qos.NS
        self.poll_ms = []
        self.on_wait = lambda: []

    def monotonic_ns(self):
        # Give successive brackets distinct observable endpoints.
        self.mono += 100
        return self.mono

    def time_ns(self):
        return self.wall

    def poll(self, millis):
        if not millis:
            return []
        self.poll_ms.append(millis)
        self.mono += millis * 1_000_000
        self.wall += millis * 1_000_000
        return self.on_wait()


class Device:
    def __init__(self, prior=2_000_000_000):
        self.prior = prior
        self.request = None
        self.events = []
        self.open_fds = {}
        self.next_fd = 100
        self.read_overrides = {}
        self.read_count = 0
        self.write_result = 4
        self.honor_request = True
        self.fail_write_open = False
        self.fail_write_close = False

    def open(self, flags):
        if flags == qos.os.O_WRONLY and self.fail_write_open:
            raise OSError("injected write-open failure")
        fd = self.next_fd
        self.next_fd += 1
        self.open_fds[fd] = flags
        self.events.append(("open", fd, flags))
        return fd

    def read(self, fd, count):
        assert self.open_fds[fd] == qos.os.O_RDONLY and count == 4
        self.events.append(("read", fd))
        effective = self.prior if self.request is None else min(self.prior, self.request)
        self.read_count += 1
        value = self.read_overrides.get(self.read_count, effective)
        if isinstance(value, Exception):
            raise value
        return struct.pack("=i", value) if isinstance(value, int) else value

    def write(self, fd, data):
        assert self.open_fds[fd] == qos.os.O_WRONLY and self.request is None
        self.events.append(("write", fd, data))
        if self.honor_request:
            self.request = struct.unpack("=i", data)[0]
        return self.write_result

    def close(self, fd):
        self.events.append(("close", fd))
        if self.open_fds.pop(fd) == qos.os.O_WRONLY:
            self.request = None
            if self.fail_write_close:
                raise OSError("injected write-close failure")


class HolderChecks(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.temp = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.sys = self.temp / "sys"
        self.boot = self.temp / "boot_id"
        self.root = self.temp / "run-root"
        self.clock = Clock()
        self.stops = qos.Stops(self.clock)
        self.device = Device()
        stack.enter_context(patch.multiple(qos, SYS=self.sys, BOOT_ID=self.boot, RUN_ROOT=self.root,
                                           monotonic_ns=self.clock.monotonic_ns,
                                           time_ns=self.clock.time_ns))
        stack.enter_context(patch.object(qos.os, "geteuid", return_value=0))
        stack.enter_context(patch.object(qos.os, "getpid", return_value=31415))
        stack.enter_context(patch.object(qos.os, "sched_getaffinity", return_value={0}, create=True))
        self.host = stack.enter_context(patch.object(qos.os, "uname"))
        self.use_role("server")
        for role in INVENTORY:
            (self.root / role).mkdir(parents=True)

        pci = self.sys / "devices/pci" / qos.BDF
        pci.mkdir(parents=True)
        pci_alias = self.sys / "bus/pci/devices" / qos.BDF
        pci_alias.parent.mkdir(parents=True)
        pci_alias.symlink_to(pci, target_is_directory=True)
        self.nic = self.sys / "class/net" / qos.INTERFACE / "device"
        self.nic.parent.mkdir(parents=True)
        self.nic.symlink_to(pci, target_is_directory=True)

        cpu_root = self.sys / "devices/system/cpu"
        cpu_root.mkdir(parents=True)
        (cpu_root / "online").write_text("0-1,4\n")
        for cpu in (0, 1, 4, 5):
            for state in (0, 1):
                fields = {"name": f"C{state + 1}", "time": 900 + cpu, "usage": 40 + state,
                          "latency": (1, 400)[state], "residency": (1, 1000)[state], "disable": 0}
                path = cpu_root / f"cpu{cpu}/cpuidle/state{state}"
                path.mkdir(parents=True)
                for field, value in fields.items():
                    (path / field).write_text(f"{value}\n")
        self.state = cpu_root / "cpu4/cpuidle/state1"

    def use_role(self, role):
        nodename, boot, _ = INVENTORY[role]
        self.host.return_value = SimpleNamespace(sysname="Linux", nodename=nodename,
                                                 release="6.8.0-fixture")
        self.boot.write_text(boot + "\n")

    def path(self, run_id="example", role="server"):
        return self.root / role / "followup/qos" / run_id

    def load(self, name, run_id="example", role="server"):
        return json.loads((self.path(run_id, role) / name).read_text())

    def execute(self, mode="limit1", role="server", run_id="example", seconds=5):
        args = qos.parse_args([role, run_id, mode, str(seconds)])
        record = qos.execute(args, self.stops, self.device)
        self.assertEqual(self.load("receipt.json", run_id, role), record)
        evidence = [record]
        expected = {"receipt.json"}
        if record["ready_published"]:
            expected.add("ready.json")
            evidence.append(self.load("ready.json", run_id, role))
        for item in evidence:
            self.assertEqual((item["nodename"], item["boot_id"], item["host"]), INVENTORY[role])
        actual = {path.name for path in self.path(run_id, role).iterdir()}
        self.assertEqual(actual - {"STOP"}, expected)
        self.assertEqual(self.device.open_fds, {})
        return record

    def add_energy(self):
        cap = self.sys / "class/powercap"
        zone = cap / "intel-rapl/intel-rapl:0"
        zone.mkdir(parents=True)
        (cap / "intel-rapl:0").symlink_to(zone, target_is_directory=True)
        dram = cap / "intel-rapl:0:0"
        dram.mkdir()
        (dram / "name").write_text("dram\n")
        (zone / "name").write_text("package-0\n")
        (zone / "max_energy_range_uj").write_text("100000\n")
        (zone / "energy_uj").write_text("12500\n")
        return zone

    def test_limit_holds_one_native_int32_request_and_samples_only_outside_hold(self):
        zone = self.add_energy()

        def during_hold():
            self.assertEqual(self.device.request, 1)
            self.assertEqual(list(self.device.open_fds.values()), [qos.os.O_WRONLY])
            self.assertEqual(self.device.read_count, 2)
            ready = self.load("ready.json")
            self.assertEqual(ready["readback"]["effective"]["limit_us"], 1)
            self.assertEqual(ready["readback"]["pre"]["limit_us"], self.device.prior)
            self.assertEqual(ready["pid"], 31415)
            self.assertFalse((self.path() / "receipt.json").exists())
            (self.state / "time").write_text("1200\n")
            (self.state / "usage").write_text("43\n")
            (zone / "energy_uj").write_text("12580\n")
            return []

        self.clock.on_wait = during_hold
        with patch.object(qos, "snapshot", wraps=qos.snapshot) as capture:
            result = self.execute()
        self.assertEqual(capture.call_count, 2)
        self.assertTrue(result["valid"])
        self.assertTrue(result["restored"])
        self.assertFalse(result["already_at_or_below_1us"])
        self.assertEqual(result["stop_reason"], "timeout")
        self.assertEqual(result["request_fd"]["state"], "closed")
        self.assertEqual(self.device.events, [
            ("open", 100, qos.os.O_RDONLY), ("read", 100), ("close", 100),
            ("open", 101, qos.os.O_WRONLY), ("write", 101, struct.pack("=i", 1)),
            ("open", 102, qos.os.O_RDONLY), ("read", 102), ("close", 102),
            ("open", 103, qos.os.O_RDONLY), ("read", 103), ("close", 103),
            ("close", 101), ("open", 104, qos.os.O_RDONLY), ("read", 104), ("close", 104),
        ])
        self.assertEqual(result["readback"]["before_close"]["limit_us"], 1)
        self.assertEqual(result["readback"]["after_close"]["limit_us"], self.device.prior)
        before, after = (result["snapshots"][when] for when in ("before", "after"))
        for snap, state_time, usage, energy in ((before, 904, 41, 12500), (after, 1200, 43, 12580)):
            self.assertEqual(snap["cpuidle"]["online_cpus"], [0, 1, 4])
            self.assertEqual(set(snap["cpuidle"]["cpus"]), {"0", "1", "4"})
            state = snap["cpuidle"]["cpus"]["4"]["states"]["state1"]
            self.assertEqual([state[k] for k in ("time", "usage", "latency", "residency", "name", "disable")],
                             [state_time, usage, 400, 1000, "C2", 0])
            power = snap["package_energy"]
            self.assertTrue(power["available"])
            self.assertEqual(len(power["packages"]), 1)
            self.assertEqual(power["packages"][0]["energy_uj"], energy)
            self.assertEqual(power["packages"][0]["max_energy_range_uj"], 100000)
            self.assertLess(snap["monotonic_start_ns"], state["monotonic_start_ns"])
            self.assertLess(state["monotonic_end_ns"], snap["monotonic_end_ns"])
        close = result["request_fd"]["close"]
        reads = result["readback"]
        self.assertLess(before["monotonic_end_ns"], reads["pre"]["monotonic_start_ns"])
        self.assertLess(reads["before_close"]["monotonic_end_ns"], close["monotonic_start_ns"])
        self.assertLess(close["monotonic_end_ns"], reads["after_close"]["monotonic_start_ns"])
        self.assertLess(reads["after_close"]["monotonic_end_ns"], after["monotonic_start_ns"])
        self.assertLessEqual(sum(self.clock.poll_ms), 5000)

    def test_default_observes_both_ends_without_writes_for_maximum_duration(self):
        self.use_role("client")
        result = self.execute("default", role="client", run_id="qos", seconds=200)
        self.assertTrue(result["valid"])
        self.assertTrue(result["restored"])
        self.assertEqual(result["request_fd"]["state"], "not_opened")
        self.assertEqual(self.device.read_count, 4)
        self.assertEqual(len(self.device.events), 12)
        self.assertTrue(all(event[2] == qos.os.O_RDONLY for event in self.device.events
                            if event[0] == "open"))
        self.assertFalse(result["snapshots"]["before"]["package_energy"]["available"])
        self.assertTrue(result["snapshots"]["before"]["package_energy"]["errors"])
        self.assertEqual(result["hold_deadline_monotonic_ns"] - result["hold_start_monotonic_ns"],
                         200 * qos.NS)
        self.assertLessEqual(sum(self.clock.poll_ms), 200_000)
        self.assertGreater(sum(self.clock.poll_ms), 199_750)
        self.assertLessEqual(max(self.clock.poll_ms), qos.POLL_MS)

    def test_already_constrained_and_partly_accessible_energy(self):
        self.device.prior = 0
        zone = self.add_energy()
        (zone / "max_energy_range_uj").unlink()
        result = self.execute()
        self.assertTrue(result["valid"])
        self.assertTrue(result["already_at_or_below_1us"])
        self.assertEqual(result["readback"]["effective"]["limit_us"], 0)
        power = result["snapshots"]["after"]["package_energy"]
        self.assertFalse(power["available"])
        self.assertEqual(power["packages"][0]["energy_uj"], 12500)
        self.assertIn("max_energy_range_uj", power["packages"][0]["errors"])

    def test_device_guard_uses_kernel_major_minor_and_nofollow(self):
        misc = self.sys / "class/misc/cpu_dma_latency"
        misc.mkdir(parents=True)
        (misc / "dev").write_text("10:123\n")
        expected = SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=qos.os.makedev(10, 123))
        wrong = SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=qos.os.makedev(10, 124))
        real = qos.LatencyDevice()
        with patch.object(qos, "DEVICE") as path, patch.object(qos.os, "open", return_value=123) as opening, \
                patch.object(qos.os, "close") as closing, patch.object(qos.os, "fstat") as status:
            path.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFLNK, st_rdev=0)
            with self.assertRaises(ValueError):
                real.open(qos.os.O_WRONLY)
            opening.assert_not_called()
            path.lstat.return_value = expected
            status.return_value = wrong
            with self.assertRaises(ValueError):
                real.open(qos.os.O_WRONLY)
            closing.assert_called_once_with(123)
            status.return_value = expected
            self.assertEqual(real.open(qos.os.O_RDONLY), 123)
            opening.assert_called_with(path, qos.os.O_RDONLY | qos.os.O_NOFOLLOW |
                                       qos.os.O_NONBLOCK | qos.os.O_CLOEXEC)

    def test_args_and_wrong_root_role_boot_kernel_affinity_nic_or_time(self):
        for argv in (["proxy", "id", "default", "5"], ["server", "id", "other", "5"],
                     *(["server", bad, "default", "5"] for bad in (".", "..", "../hop", "/hop", "a/b", "a\\b")),
                     *(["server", "id", "limit1", bad] for bad in ("4", "201", "5.5"))):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                qos.parse_args(argv)
        with patch.object(qos.os, "geteuid", return_value=1000), self.assertRaisesRegex(ValueError, "root"):
            self.execute()
        for role, other in (("server", "client"), ("client", "server")):
            name, boot, _ = INVENTORY[role]
            other_name, other_boot, _ = INVENTORY[other]
            for nodename, boot_id in ((other_name, other_boot), (name, other_boot),
                                      (other_name, boot), (name.split(".")[0], boot)):
                self.host.return_value.nodename = nodename
                self.boot.write_text(boot_id)
                with self.subTest(role=role, nodename=nodename, boot=boot_id):
                    with self.assertRaisesRegex(ValueError, "host or boot"):
                        self.execute(role=role)
            self.assertFalse(self.path(role=role).parent.exists())
            self.assertEqual(self.device.events, [])
        self.use_role("server")
        with patch.object(qos.os, "sched_getaffinity", return_value={0, 4}, create=True):
            with self.assertRaisesRegex(ValueError, "affinity"):
                self.execute()
        self.host.return_value.release = "6.80.0-off"
        with self.assertRaisesRegex(ValueError, "Linux 6.8"):
            self.execute()
        self.use_role("server")
        self.nic.unlink()
        with self.assertRaises(FileNotFoundError):
            self.execute()
        self.nic.symlink_to(self.sys, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "PCI"):
            self.execute()
        self.clock.wall = qos.LATEST_LAUNCH
        with self.assertRaisesRegex(ValueError, "cutoff"):
            self.execute()
        self.assertFalse(self.path().parent.exists())
        self.assertEqual(self.device.events, [])

    def test_path_components_and_run_id_are_new_and_no_symlink_is_followed(self):
        outside = self.temp / "outside"
        outside.mkdir()
        (self.root / "server/followup").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            self.execute()
        (self.root / "server/followup").unlink()
        self.path().parent.mkdir(parents=True)
        self.path().symlink_to(outside, target_is_directory=True)
        with self.assertRaises(FileExistsError):
            self.execute()
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(self.device.events, [])
        self.path().unlink()
        self.assertTrue(self.execute(run_id="server")["valid"])
        saved = (self.path("server") / "receipt.json").read_bytes()
        with self.assertRaises(FileExistsError):
            self.execute(run_id="server")
        self.assertEqual((self.path("server") / "receipt.json").read_bytes(), saved)

    def test_bad_pre_or_effective_has_evidence_and_never_publishes_ready(self):
        cases = (("short-pre", {1: b"\x01\x00"}, "pre_read", "not_opened"),
                 ("negative-pre", {1: -1}, "pre_read", "not_opened"),
                 ("bad-effective", {2: 8}, "effective_read", "closed"),
                 ("io-effective", {2: OSError("injected effective read failure")},
                  "effective_read", "closed"))
        for run_id, overrides, cause, fd_state in cases:
            with self.subTest(run_id=run_id):
                self.device = Device()
                self.device.read_overrides = overrides
                result = self.execute(run_id=run_id)
                self.assertFalse(result["valid"])
                self.assertEqual(result["stop_reason"], "error")
                self.assertEqual(result["errors"][0]["stage"], cause)
                self.assertEqual(result["request_fd"]["state"], fd_state)
                self.assertFalse(result["ready_published"])
                if fd_state == "closed":
                    self.assertTrue(result["restored"])
                else:
                    self.assertIn("bytes_hex", result["readback"]["pre"])
                    self.assertFalse(any(event[0] == "write" for event in self.device.events))

    def test_stop_file_signal_disconnect_and_hard_end(self):
        for reason in ("stop_file", "SIGTERM", "SIGHUP", "disconnect", "hard_end", "bad-stop"):
            with self.subTest(reason=reason):
                self.device = Device()
                self.clock.wall = qos.LATEST_LAUNCH - qos.NS
                self.stops.signal_name = None

                def stop():
                    self.assertEqual(self.device.request, 1)
                    marker = self.path(reason) / "STOP"
                    if reason == "stop_file":
                        marker.touch()
                    elif reason in ("SIGTERM", "SIGHUP"):
                        self.stops.on_signal(getattr(signal, reason), None)
                    elif reason == "disconnect":
                        return [(0, select.POLLHUP)]
                    elif reason == "hard_end":
                        self.clock.wall = qos.HARD_END
                    elif reason == "bad-stop":
                        marker.symlink_to(self.boot)
                    return []

                self.clock.on_wait = stop
                result = self.execute(run_id=reason)
                self.assertEqual(result["stop_reason"], reason if reason != "bad-stop" else "error")
                self.assertEqual(result["valid"], reason == "stop_file")
                self.assertTrue(result["restored"])
                self.assertEqual(result["request_fd"]["state"], "closed")
                self.assertLessEqual(self.clock.poll_ms[-1], qos.POLL_MS)

    def test_launch_cutoff_rechecked_after_slow_snapshot(self):
        def snapshot_at_cutoff(record):
            qos_snapshot(record)
            self.clock.wall = qos.LATEST_LAUNCH

        qos_snapshot = qos.snapshot
        with patch.object(qos, "snapshot", side_effect=snapshot_at_cutoff):
            result = self.execute()
        self.assertFalse(result["ready_published"])
        self.assertEqual(result["errors"][0]["stage"], "activate")
        self.assertTrue(result["restored"])
        self.assertTrue(all(event[2] == qos.os.O_RDONLY for event in self.device.events
                            if event[0] == "open"))

    def test_launch_cutoff_rechecked_after_open_before_write(self):
        def open_past_cutoff(flags):
            fd = open_device(flags)
            if flags == qos.os.O_WRONLY:
                self.clock.wall = qos.LATEST_LAUNCH
            return fd

        open_device = self.device.open
        with patch.object(self.device, "open", side_effect=open_past_cutoff):
            result = self.execute()
        self.assertFalse(result["ready_published"])
        self.assertTrue(result["restored"])
        self.assertEqual(result["request_fd"]["state"], "closed")
        self.assertFalse(any(event[0] == "write" for event in self.device.events))

        self.assertEqual([e["stage"] for e in result["errors"]], ["activate"])

    def test_slow_open_precedes_entire_requested_hold(self):
        open_device = self.device.open
        def delayed(flags):
            if flags == qos.os.O_WRONLY:
                self.clock.mono += 4*qos.NS
                self.clock.wall += 4*qos.NS
            return open_device(flags)
        with patch.object(self.device, "open", side_effect=delayed):
            result = self.execute()
        self.assertTrue(result["valid"], result["errors"])
        self.assertGreaterEqual(result["hold_start_monotonic_ns"], result["readback"]["effective"]["monotonic_end_ns"])
        self.assertGreaterEqual(result["cleanup_start_monotonic_ns"]-result["hold_start_monotonic_ns"], 5*qos.NS)

    def test_default_drift_and_incomplete_idle_counters_are_invalid(self):
        self.device.read_overrides[2] = self.device.prior - 1
        result = self.execute("default", run_id="drift")
        self.assertEqual(result["errors"][0]["stage"], "effective_read")
        self.assertFalse(result["ready_published"])
        self.assertEqual(result["request_fd"]["state"], "not_opened")

        self.device = Device()
        (self.state / "usage").write_text("garbage\n")
        result = self.execute(run_id="broken-idle")
        state = result["snapshots"]["before"]["cpuidle"]["cpus"]["4"]["states"]["state1"]
        self.assertIsNone(state["usage"])
        self.assertIn("usage", state["errors"])
        self.assertEqual(result["errors"][0]["stage"], "before_snapshot")
        self.assertFalse(result["ready_published"])
        self.assertEqual(self.device.events, [])

    def test_cleanup_after_write_open_write_ready_and_close_failures(self):
        for cause in ("open", "short-write", "ready", "close"):
            with self.subTest(cause=cause):
                self.device = Device()
                self.device.fail_write_open = cause == "open"
                self.device.fail_write_close = cause == "close"
                self.device.write_result = 2 if cause == "short-write" else 4
                original_publish = qos.publish

                def publishing(dir_fd, name, data, **kwargs):
                    if name == "ready.json" and cause == "ready":
                        raise OSError("injected ready publish failure")
                    original_publish(dir_fd, name, data, **kwargs)

                with patch.object(qos, "publish", side_effect=publishing):
                    result = self.execute(run_id=cause)
                self.assertTrue(result["restored"])
                self.assertEqual(result["ready_published"], cause == "close")
                self.assertFalse(result["valid"])
                expected = {"open": "not_opened", "close": "close_error"}
                self.assertEqual(result["request_fd"]["state"], expected.get(cause, "closed"))

    def test_ready_staging_cannot_publish_after_the_hold_deadline(self):
        fdopen = qos.os.fdopen

        @contextmanager
        def slow_stage(*args):
            with fdopen(*args) as stream:
                yield stream
            if self.device.request == 1:
                self.clock.mono += 6 * qos.NS
                self.clock.wall += 6 * qos.NS

        with patch.object(qos.os, "fdopen", slow_stage):
            result = self.execute()
        self.assertFalse(result["ready_published"])
        self.assertEqual(result["stop_reason"], "timeout")
        self.assertEqual(result["request_fd"]["state"], "closed")
        self.assertTrue(result["restored"])
        self.assertFalse(result["valid"])

    def test_invalid_readbacks_do_not_hide_cleanup(self):
        prior = self.device.prior
        cases = (
            ("activation-drift", 0, {2: 1}, ["effective_read"]),
            ("held-drift", 0, {3: 1}, ["before_close"]),
            ("failed-restoration", prior, {3: b"", 4: prior - 1}, ["before_close", "after_close"]),
        )
        for run_id, prior, overrides, stages in cases:
            with self.subTest(run_id=run_id):
                self.device = Device(prior=prior)
                self.device.read_overrides = overrides
                result = self.execute(run_id=run_id)
                self.assertEqual(result["ready_published"], "effective_read" not in stages)
                self.assertEqual(result["restored"], "after_close" not in stages)
                self.assertEqual([e["stage"] for e in result["errors"]], stages)
                self.assertEqual(result["request_fd"]["state"], "closed")
                self.assertFalse(result["valid"])

    def test_publication_does_not_replace_an_existing_file(self):
        with qos.new_run_directory("server", "example") as dir_fd:
            qos.publish(dir_fd, "ready.json", {"value": 1})
            with self.assertRaises(FileExistsError):
                qos.publish(dir_fd, "ready.json", {"value": 2})
        self.assertEqual(self.load("ready.json"), {"value": 1})
        self.assertEqual([p.name for p in self.path().iterdir()], ["ready.json"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
