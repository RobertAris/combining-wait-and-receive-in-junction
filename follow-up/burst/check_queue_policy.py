"""Offline fixtures for the fixed RX queue treatment. No host or network tools."""

from contextlib import redirect_stdout
import ctypes
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
import queue_policy as qp


NIC = "enp65s0f0np0"
BDF = "0000:41:00.0"
BOOT = "55c9e9ad-ad82-4822-b0e4-807c6e312591"
TOKEN = "124567890abc"
ON = ("ethtool", "-K", NIC, "ntuple", "on")
OFF = ("ethtool", "-K", NIC, "ntuple", "off")
ADD = ("ethtool", "-N", NIC, "flow-type", "tcp4", "dst-ip", "10.10.1.1",
       "dst-port", "43081", "action", "4", "loc", "0")
DEL = ("ethtool", "-N", NIC, "delete", "0")
RULE = """Filter: 0
        Rule Type: TCP over IPv4
        Src IP addr: 0.0.0.0 mask: 255.255.255.255
        Dest IP addr: 10.10.1.1 mask: 0.0.0.0
        TOS: 0x0 mask: 0xff
        Src port: 0 mask: 0xffff
        Dest port: 43081 mask: 0x0
        Action: Direct to queue 4
"""
DIRECT = """Filter: 0
        Rule Type: TCP over IPv4
        Src IP addr: 0.0.0.0 mask: 0.0.0.0
        Dest IP addr: 10.10.1.1 mask: 255.255.255.255
        TOS: 0x0 mask: 0x0
        Src port: 0 mask: 0x0
        Dest port: 43081 mask: 65535
        Action: Direct to queue 4
"""
NATIVE = {
    "flow_type": 1, "location": 0, "queue": 4,
    "header": "000000000a0a01010000a84900" + "00" * 39,
    "mask": "00000000ffffffff0000ffff00" + "00" * 39,
    "header_extension": "00" * 20, "mask_extension": "00" * 20,
}
FOREIGN = RULE.replace("Filter: 0", "Filter: 2").replace("Dest port: 43081", "Dest port: 80")


def listing(*rules):
    return f"32 RX rings available\nTotal {len(rules)} rules\n\n" + "\n".join(rules)


class LostProcess(BaseException):
    """A process loss after the driver executed a command."""


class Fixture(qp.Host):
    def __init__(self):
        self.boot = BOOT
        self.feature = "off"
        self.fixed = ""
        self.rule = None
        self.foreign = None
        self.native = NATIVE
        self.kernel_read_failures = 0
        self.listener = False
        self.writes = []
        self.called = []
        self.timer_active = False
        self.arm_failure = False
        self.fail_after = {}
        self.increment = 0
        self.rps = "00000000,00000000"
        self.affinity = "4"
        self.rss = "0: 0 1 2 3 4 5 6 7"
        self.modules = set()

    def read(self, path):
        nic = f"/sys/class/net/{NIC}"
        interrupts = (
            "CPU0 CPU1 CPU2 CPU3 CPU4 CPU5\n"
            f" 151: 100 0 0 0 0 0 IR-PCI-MSI 123-edge mlx5_comp0@pci:{BDF}\n"
            f" 155: 0 0 0 0 {42 + self.increment} 0 IR-PCI-MSI 456-edge mlx5_comp4@pci:{BDF}\n"
            " 201: 9 2 6 4 3 1 IR-PCI-MSI 789-edge mlx5_comp4@pci:0000:52:00.0"
        )
        reads = {
            "/proc/sys/kernel/random/boot_id": self.boot,
            "/proc/sys/kernel/hostname": "node0.jahnke-329924.cis-7000-fa26-pg0.utah.cloudlab.us",
            "/proc/interrupts": interrupts,
            "/proc/irq/155/effective_affinity_list": self.affinity,
            "/proc/irq/155/smp_affinity_list": "4",
            f"{nic}/type": "1",
            f"{nic}/queues/rx-4/rps_cpus": self.rps,
            f"{nic}/queues/rx-4/rps_flow_cnt": "0",
        }
        return reads[path]

    def link(self, path):
        return {
            f"/sys/class/net/{NIC}/device": BDF,
            f"/sys/class/net/{NIC}/device/driver": "mlx5_core",
        }[path]

    def namespace(self, pid):
        if pid not in ("self", 1):
            raise AssertionError(pid)
        return 2, 3

    def exists(self, path):
        if path not in ("/sys/module/ksched", "/sys/module/fake_idle"):
            raise AssertionError(path)
        return path in self.modules

    def run(self, argv):
        self.called.append(argv)
        if argv == ("ip", "-o", "-4", "addr", "show", "dev", NIC):
            return 0, f"4: {NIC} inet 10.10.1.1/24 scope global {NIC}\\       valid_lft forever\n"
        if argv == ("ss", "-H", "-ltn", "sport = :43081"):
            return 0, "LISTEN 0 128 10.10.1.1:43081 0.0.0.0:*" if self.listener else ""
        if argv == ("ethtool", "-k", NIC):
            return 0, f"Features for {NIC}:\nntuple-filters: {self.feature}{self.fixed}\nrx-checksum: on\n"
        if argv == ("ethtool", "-x", NIC):
            return 0, f"RX flow hash indirection table for {NIC} with 32 RX ring(s):\n    {self.rss}\n"
        if argv == ("ethtool", "-c", NIC):
            return 0, f"Coalesce parameters for {NIC}:\nAdaptive RX: off  TX: off\nrx-usecs: 8\n"
        if argv == ("ethtool", "-S", NIC):
            return 0, "NIC statistics:\n" + "".join(
                f"     rx{q}_packets: {500 + (self.increment if q == 4 else 0)}\n"
                for q in range(32)
            )
        if argv == ("ethtool", "-u", NIC):
            return 0, listing(*(rule for rule in (self.rule, self.foreign) if rule))
        if argv[:2] == ("/usr/bin/python3", "-I") and argv[3:] == ("--read-kernel-rule",):
            if self.kernel_read_failures:
                self.kernel_read_failures -= 1
                return 1, "mock transient kernel rule read failure"
            return 0, json.dumps(self.native)
        if argv[0] == "systemd-run":
            if self.arm_failure:
                return 1, "transient service not available"
            self.timer_active = True
            return 0, "Running timer and service"
        if argv == ("systemctl", "show", "-p", "User", f"junction-burst-queue-{TOKEN}.service"):
            return 0, "User=root\n"
        if argv == ("systemctl", "show", "-p", "ActiveState", "-p", "SubState", "-p", "Unit",
                    f"junction-burst-queue-{TOKEN}.timer"):
            active = "active\nSubState=waiting" if self.timer_active else "inactive\nSubState=dead"
            return 0, f"ActiveState={active}\nUnit=junction-burst-queue-{TOKEN}.service\n"
        if argv not in (ON, OFF, ADD, DEL):
            raise AssertionError(f"unapproved command: {argv}")
        if not self.timer_active:
            raise AssertionError(f"write without recovery timer: {argv}")
        self.writes.append(argv)
        if argv in (ON, OFF):
            if self.rule or self.foreign:
                raise AssertionError("ntuple change with existing rule")
            self.feature = argv[-1]
        if argv == ADD:
            if self.feature != "on" or self.rule or self.foreign:
                raise AssertionError("insert without empty enabled table")
            self.rule = RULE
        if argv == DEL:
            if not self.rule:
                raise AssertionError("delete of absent rule")
            self.rule = None
        failure = self.fail_after.pop(argv, None)
        if failure == "loss":
            raise LostProcess()
        if failure:
            return 1, "mock command failed after changing state"
        return 0, ""


class RuleChecks(unittest.TestCase):
    def test_complete_inverse_and_direct_formats(self):
        for rule in (RULE, DIRECT):
            with self.subTest(rule=rule):
                self.assertTrue(qp.exact_display(qp.rule_table(listing(rule))["0"]))
        self.assertEqual(qp.rule_table(listing()), {})

    def test_weak_and_foreign_display(self):
        for old, new in (
            ("10.10.1.1 mask: 0.0.0.0", "10.10.1.1 mask: 0.0.0.255"),
            ("43081 mask: 0x0", "43081 mask: 0x1"),
            ("43081 mask: 0x0", "43081 mask: 0xffff"),
            ("0.0.0.0 mask: 255.255.255.255", "0.0.0.0 mask: 0.0.0.0"),
            ("Dest port: 43081", "Dest port: 43080"),
            ("queue 4", "queue 5"),
            ("TOS: 0x0 mask: 0xff", "TOS: 0x0 mask: 0xff\n        VLAN: 0"),
        ):
            with self.subTest(new=new):
                block = qp.rule_table(listing(RULE.replace(old, new)))["0"]
                self.assertFalse(qp.exact_display(block))
        with self.assertRaises(qp.PolicyError):
            qp.rule_table(listing(RULE).replace("Total 1 rules", "Total 2 rules"))
        with self.assertRaises(qp.PolicyError):
            qp.rule_table(listing() + "Filter: unknown\n")

    def test_native_ioctl_shape_and_positive_masks(self):
        def ioctl(fd, operation, buffer):
            self.assertEqual(operation, 0x8946)
            request = qp.Ifreq.from_buffer(buffer)
            self.assertEqual(request.name, NIC.encode())
            query = qp.Rxnfc.from_address(request.data)
            self.assertEqual(query.cmd, 0x2f)
            self.assertEqual(query.fs.location, 0)
            query.fs.flow_type = 1
            query.fs.ring_cookie = 4
            query.fs.header[:] = bytes.fromhex(NATIVE["header"])
            query.fs.mask[:] = bytes.fromhex(NATIVE["mask"])
            self.assertEqual(ctypes.sizeof(query), 192)
        with patch.object(qp.socket, "socket"), patch.object(qp.fcntl, "ioctl", ioctl):
            self.assertEqual(qp.kernel_rule(), NATIVE)
        self.assertEqual(qp.EXPECTED_KERNEL, NATIVE)


class PolicyChecks(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.base = Path(workspace.name) / "run"
        self.store = qp.Store(self.base, uid=os.getuid())
        self.host = Fixture()
        self.wall = qp.CUTOFF - 2000
        self.policy = qp.Policy(self.host, self.store, self.host.run,
                                wall=lambda: self.wall, monotonic=lambda: 100)

    def apply(self, token=TOKEN):
        with self.store.locked():
            return self.policy.apply(token, self.policy.attempt("apply"))

    def restore(self, automatic=False):
        with self.store.locked():
            return self.policy.restore(self.store.load(TOKEN), self.policy.attempt("restore"),
                                       automatic=automatic)

    def observe(self):
        with self.store.locked():
            return self.policy.observe(self.policy.attempt("observe"))

    def test_roundtrip_counter_evidence_locked_helper_and_unique_token(self):
        self.assertIsNone(self.observe().get("token"))
        applied = self.apply()
        self.assertEqual(self.host.writes, [ON, ADD])
        self.assertEqual(applied["helper_sha256"], qp.digest(self.store.helper(TOKEN).read_bytes()))
        self.assertEqual(self.store.helper(TOKEN).stat().st_mode & 0o777, 0o500)
        timer = next(args for args in self.host.called if args[0] == "systemd-run")
        self.assertIn("--property=User=root", timer)
        self.assertIn("--timer-property=AccuracySec=1us", timer)
        self.assertEqual(timer[-7:], ("--", "/usr/bin/python3", "-I", str(self.store.helper(TOKEN)),
                                      "restore", TOKEN, "--automatic"))
        self.assertLessEqual(applied["timer"]["relative_seconds"], 900)
        with self.assertRaisesRegex(qp.PolicyError, "prior queue policy"):
            self.apply("124567890abd")
        self.host.increment = 11
        obs = self.observe()
        self.assertEqual(obs["since_apply_counter_delta"]["rx_packets"]["4"], 11)
        self.assertEqual(obs["since_apply_counter_delta"]["irq_counts_by_cpu"]["155"]["CPU4"], 11)
        self.assertNotIn("201", obs["samples"]["observed"]["irq_counts_by_cpu"])
        restored = self.restore()
        self.assertTrue(restored["complete"])
        self.assertEqual(restored["since_apply_counter_delta"], obs["since_apply_counter_delta"])
        self.assertTrue(self.restore(automatic=True)["complete"])
        self.assertEqual(self.host.writes, [ON, ADD, DEL, OFF])
        with self.assertRaisesRegex(qp.PolicyError, "token already reserved"):
            self.apply()

    def test_initially_enabled_and_capped_by_cutoff(self):
        self.wall = qp.CUTOFF - 300
        self.host.feature = "on"
        rec = self.apply()
        self.assertLess(rec["timer"]["wall_expiry"], qp.CUTOFF)
        self.assertLess(rec["timer"]["relative_seconds"], 300)
        self.assertTrue(self.restore()["complete"])
        self.assertEqual(self.host.writes, [ADD, DEL])

    def test_wrong_boot_rejected_before_any_system_command_or_journal(self):
        self.host.boot = "some-other-boot"
        stdout = io.StringIO()
        with patch.object(qp, "Host", return_value=self.host), patch.object(qp, "BASE", self.base), \
                patch.object(qp.os, "geteuid", return_value=0), patch.object(qp.sys, "platform", "linux"), \
                patch.object(qp.os, "uname", return_value=SimpleNamespace(machine="x86_64")), \
                redirect_stdout(stdout):
            self.assertEqual(qp.main(["apply", TOKEN]), 1)
        self.assertRegex(stdout.getvalue(), "wrong boot")
        self.assertFalse(self.base.exists())
        self.assertEqual(self.host.called, [])

    def test_unsupported_feature_state_is_read_only(self):
        self.host.fixed = " [fixed]"
        with self.assertRaisesRegex(qp.PolicyError, "must be mutable"):
            self.apply()
        self.assertFalse(self.host.writes)
        self.assertFalse(self.host.timer_active)

    def test_mismatched_physical_placement_is_read_only(self):
        for name, value in (("rps", "10"), ("affinity", "4,6"), ("modules", {"/sys/module/ksched"})):
            with self.subTest(name=name), patch.object(self.host, name, value):
                with self.assertRaises(qp.PolicyError):
                    self.apply()
                self.assertFalse(self.host.writes)

    def test_arm_failure_is_read_only(self):
        self.host.arm_failure = True
        with self.assertRaisesRegex(qp.PolicyError, "transient service not available"):
            self.apply()
        self.assertFalse(self.host.writes)
        self.assertTrue(self.store.load(TOKEN)["complete"])

    def test_expired_apply_is_read_only_and_lock_serializes(self):
        self.wall = qp.CUTOFF
        with self.assertRaisesRegex(qp.PolicyError, "hard cutoff"):
            self.apply()
        self.assertFalse(self.host.writes)
        self.assertFalse(self.host.timer_active)
        with self.store.locked():
            with self.assertRaisesRegex(qp.PolicyError, "lock busy"):
                self.apply()

    def test_command_error_after_enable_or_insert_rolls_back(self):
        for first, expected in ((ON, [ON, OFF]), (ADD, [ON, ADD, DEL, OFF])):
            with self.subTest(first=first), tempfile.TemporaryDirectory() as workspace:
                self.host = Fixture()
                self.host.fail_after[first] = "reported failure"
                self.store = qp.Store(Path(workspace) / "run", uid=os.getuid())
                self.policy = qp.Policy(self.host, self.store, self.host.run, wall=lambda: self.wall)
                with self.assertRaisesRegex(qp.PolicyError, "failed after changing state"):
                    self.apply()
                self.assertEqual(self.host.writes, expected)
                self.assertTrue(self.store.load(TOKEN)["complete"])

    def test_crash_after_insert_and_during_delete_are_retryable(self):
        self.host.fail_after[ADD] = "loss"
        with self.assertRaises(LostProcess):
            self.apply()
        rec = self.store.load(TOKEN)
        self.assertTrue(rec["insert_attempted"])
        self.assertIsNone(rec["installed_digest"])
        self.host.fail_after[DEL] = "loss"
        with self.assertRaises(LostProcess):
            self.restore(automatic=True)
        self.assertTrue(self.restore(automatic=True)["complete"])
        self.assertEqual(self.host.writes, [ON, ADD, DEL, OFF])

    def test_transient_kernel_read_error_defers_restore(self):
        self.apply()
        self.host.kernel_read_failures = 1
        with self.assertRaisesRegex(qp.PolicyError, "mock transient kernel rule read failure"):
            self.restore()
        record = self.store.load(TOKEN)
        self.assertFalse(record["loc0_conflict"])
        self.assertFalse(record["foreign_seen"])
        self.assertIn("mock transient kernel rule read failure",
                      record["attempts"][-1]["samples"]["before_restore"]["rules"]["native_error"])
        self.assertEqual(self.host.writes, [ON, ADD])
        self.assertTrue(self.restore(automatic=True)["complete"])
        self.assertEqual(self.host.writes, [ON, ADD, DEL, OFF])

    def test_external_rule_removal_invalidates_interval_but_allows_cleanup(self):
        self.apply()
        self.host.rule = None
        self.host.increment = 11
        stdout = io.StringIO()
        with patch.object(qp, "Host", return_value=self.host), \
                patch.object(self.host, "identity", return_value="amd114"), \
                patch.object(qp, "Policy", return_value=self.policy), redirect_stdout(stdout):
            self.assertEqual(qp.main(["restore", TOKEN]), 0)
        record = self.store.load(TOKEN)
        result = json.loads(stdout.getvalue())
        self.assertTrue(record["complete"])
        self.assertTrue(result["complete"])
        self.assertTrue(record["rule_retired"])
        self.assertNotIn("delete_intent", record)
        drift = record["treatment_drift"]
        self.assertIn("disappeared before authorized deletion", drift["reason"])
        self.assertFalse(drift["placement_interval_valid"])
        self.assertEqual(result["treatment_drift"], drift)
        self.assertNotIn("since_apply_counter_delta", record)
        self.assertEqual(record["total_counter_delta"]["rx_packets"]["4"], 11)
        self.assertEqual(self.host.writes, [ON, ADD, OFF])

    def test_resume_after_authorized_delete_uses_pre_delete_counters(self):
        self.apply()
        self.host.increment = 11
        self.host.fail_after[DEL] = "loss"

        def verify_intent(argv):
            if argv == DEL:
                record = self.store.load(TOKEN)
                deletion = record["attempts"][record["delete_intent"]]
                self.assertEqual(deletion["samples"]["before_restore"]["rx_packets"]["4"], 511)
            return self.host.run(argv)

        with patch.object(self.policy, "runner", verify_intent), self.assertRaises(LostProcess):
            self.restore()
        self.assertIsNone(self.host.rule)
        self.host.increment += 3
        record = self.restore(automatic=True)
        self.assertTrue(record["complete"])
        self.assertNotIn("treatment_drift", record)
        self.assertEqual(record["since_apply_counter_delta"]["rx_packets"]["4"], 11)
        self.assertEqual(record["since_apply_counter_delta"]["irq_counts_by_cpu"]["155"]["CPU4"], 11)
        self.assertEqual(record["total_counter_delta"]["rx_packets"]["4"], 14)
        self.assertEqual(self.host.writes, [ON, ADD, DEL, OFF])

    def test_different_or_ambiguous_loc0_preserved(self):
        self.apply()
        for rule, native in (
            (RULE.replace("queue 4", "queue 5"), NATIVE),
            (DIRECT, {**NATIVE, "mask": "ff" * 4 + "00" * 4 + "ff" * 2
                      + "00" * 2 + "ff" + "00" * 39}),
            (RULE.replace("Dest port: 43081", "Dest port: 43082"), NATIVE),
        ):
            with self.subTest(rule=rule):
                self.host.rule, self.host.native = rule, native
                with self.assertRaisesRegex(qp.PolicyError, "filters still present"):
                    self.restore()
                self.assertEqual(self.host.rule, rule)
                self.assertTrue(self.store.load(TOKEN)["foreign_seen"])
                self.assertEqual(self.host.writes, [ON, ADD])

    def test_foreign_filter_blocks_feature_disable_even_after_it_disappears(self):
        self.apply()
        self.host.foreign = FOREIGN
        with self.assertRaisesRegex(qp.PolicyError, "filters still present"):
            self.restore()
        self.assertEqual(self.host.writes, [ON, ADD, DEL])
        self.assertEqual(self.host.foreign, FOREIGN)
        self.host.foreign = None
        with self.assertRaisesRegex(qp.PolicyError, "unfamiliar filters were observed"):
            self.restore()
        self.assertEqual(self.host.feature, "on")

    def assert_failed_capture_invalidates_placement(self,name,value):
        self.apply()
        original=getattr(self.host,name)
        setattr(self.host,name,value)
        with self.assertRaises(qp.PolicyError):
            self.observe()
        rec=self.store.load(TOKEN)
        self.assertIn("error",rec["attempts"][-1])
        setattr(self.host,name,original)
        self.host.increment=11
        self.assertNotIn("since_apply_counter_delta",self.observe())
        rec=self.restore()
        self.assertTrue(rec["complete"])
        self.assertFalse(rec["treatment_drift"]["placement_interval_valid"])
        self.assertNotIn("since_apply_counter_delta",rec)

    def test_irq_migration_interval(self):
        self.assert_failed_capture_invalidates_placement("affinity","5")

    def test_rps_change_interval(self):
        self.assert_failed_capture_invalidates_placement("rps","10")

    def test_recovered_rss_preserves_invalid_interval(self):
        self.apply()
        original=self.host.rss
        self.host.rss="0: 2 3 4 5 6 7 0 1"
        with self.assertRaisesRegex(qp.PolicyError,"unexpected NIC/IRQ changes: rss"):
            self.observe()
        self.host.rss=original
        self.host.increment=11
        now=self.observe()
        self.assertNotIn("since_apply_counter_delta",now)
        record=self.restore()
        self.assertTrue(record["complete"])
        self.assertFalse(record["treatment_drift"]["placement_interval_valid"])
        self.assertNotIn("since_apply_counter_delta",record)

    def test_rss_drift_leaves_evidence_and_does_not_change_rss(self):
        self.apply()
        self.host.rss = "0: 2 3 4 5 6 7 0 1"
        with self.assertRaisesRegex(qp.PolicyError, "unexpected NIC/IRQ changes: rss"):
            self.observe()
        with self.assertRaisesRegex(qp.PolicyError, "unexpected NIC/IRQ changes: rss"):
            self.restore()
        self.assertEqual(self.host.writes, [ON, ADD, DEL, OFF])
        self.assertEqual(self.host.rss, "0: 2 3 4 5 6 7 0 1")
        rec = self.store.load(TOKEN)
        self.assertFalse(rec["complete"])
        self.assertIn("rss", rec["attempts"][-1]["error"])
        self.assertIn("restored", rec["attempts"][-1]["samples"])

    def test_replaced_loc0_is_never_reclaimed_on_retry(self):
        self.apply()
        self.host.rule = RULE.replace("queue 4", "queue 5")
        with self.assertRaisesRegex(qp.PolicyError, "filters still present"):
            self.restore()
        self.host.rule = RULE
        with self.assertRaisesRegex(qp.PolicyError, "filters still present"):
            self.restore()
        self.assertEqual(self.host.rule, RULE)
        self.assertEqual(self.host.writes, [ON, ADD])

    def test_retired_loc0_stays_retired_across_restarts(self):
        self.host.feature = "on"
        self.apply()
        self.host.rss = "0: 1 2 3 4 5 6 7 0"
        with self.assertRaisesRegex(qp.PolicyError, "unexpected NIC/IRQ changes: rss"):
            self.restore()
        self.host.rule = RULE
        for _ in range(2):
            with self.assertRaisesRegex(qp.PolicyError, "filters still present"):
                self.restore()
            self.assertTrue(self.store.load(TOKEN)["rule_retired"])
        self.assertEqual(self.host.rule, RULE)
        self.assertEqual(self.host.writes, [ADD, DEL])

    def test_observed_external_removal_cannot_be_reclaimed(self):
        self.apply()
        self.host.rule = None
        self.host.feature = "off"
        with self.assertRaisesRegex(qp.PolicyError, "active policy readback changed"):
            self.observe()
        self.host.feature = "on"
        with self.assertRaisesRegex(qp.PolicyError, "ntuple-filters changed outside"):
            self.restore()
        self.assertEqual(self.host.feature, "on")
        self.assertEqual(self.host.writes, [ON, ADD])
        self.assertTrue(self.store.load(TOKEN)["rule_retired"])

    def test_manual_restore_waits_for_stop_and_timer_can_still_recover(self):
        self.host.listener = True
        with self.assertRaisesRegex(qp.PolicyError, "listener still"):
            self.apply()
        self.assertEqual(self.host.writes, [])
        self.host.listener = False
        self.apply()
        self.host.listener = True
        with self.assertRaisesRegex(qp.PolicyError, "stop TCP listener"):
            self.restore()
        self.assertTrue(self.restore(automatic=True)["complete"])
        self.assertEqual(self.host.writes, [ON, ADD, DEL, OFF])


if __name__ == "__main__":
    unittest.main()
