"""Offline fixtures for the C6525 Linux data-port collector and replay."""

import builtins
from contextlib import ExitStack, redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from port_counters import check, snapshot_command


PLACEMENT = (
    Path(__file__).resolve().parents[2]
    / "artifacts/extension-2026-12-02/operations/current-placement.json"
)
HOSTS = json.loads(PLACEMENT.read_text(encoding="utf-8"))
IFACE = "enp65s0f0np0"
PORT = Path("/sys/class/net") / IFACE
PCI = Path("/sys/bus/pci/devices/0000:41:00.0")
DEVICE = Path("/sys/devices/pci0000:40/0000:40:03.1/0000:41:00.0")
LINK = "../../../0000:41:00.0"
DRIVER = b"""driver: mlx5_core
version: 6.8.0-149-generic
firmware-version: 16.28.4512 (DEL0000000015)
bus-info: 0000:41:00.0
supports-statistics: yes
"""
BASE = {
    "rx_bytes_phy": 2**55, "tx_bytes_phy": 2**56,
    "rx_packets_phy": 1_000_000, "tx_packets_phy": 2_000_000,
    "rx_discards_phy": 7, "rx_crc_errors_phy": 0, "rx_symbol_err_phy": 0,
    "tx_discards_phy": 0, "rx_out_of_buffer": 3,
}
ADVANCE = {
    "rx_bytes_phy": 2_500_000_000, "tx_bytes_phy": 1_250_000_000,
    "rx_packets_phy": 2_000_000, "tx_packets_phy": 1_000_000,
}
AFTER = {name: value + ADVANCE.get(name, 0) for name, value in BASE.items()}
START = (10_000_000_000, 10_020_000_000)
END = (12_000_000_000, 12_020_000_000)
DRIVER_ARGV = ["ethtool", "-i", IFACE]
STATS_ARGV = ["ethtool", "-S", IFACE]


class PortCountersTest(unittest.TestCase):
    def capture(self, role, counters, ticks, *, extra=b"", driver=DRIVER,
                boot=None, speed=b"25000\n", device=DEVICE, carrier_after=b"7\n",
                status=0, netdev=None):
        """Run the actual SSH payload with only the pinned Linux reads emulated."""
        host = HOSTS[role]
        argv = snapshot_command(host)
        self.assertIsInstance(argv, list)
        self.assertEqual(argv[:4], ["python3", "-I", "-B", "-c"])
        self.assertEqual(shlex.split(shlex.join(argv)), argv)
        program = compile(argv[4], "<remote port snapshot>", "exec")
        clocks = iter(ticks)
        events = []
        changes = iter((b"7\n", carrier_after))
        stats = b"NIC statistics:\n" + b"".join(
            f"     {name}: {value}\n".encode("ascii") for name, value in counters.items()
        ) + extra
        read_values = {
            Path("/proc/sys/kernel/random/boot_id"): (
                (host["boot"] + "\n").encode("ascii") if boot is None else boot
            ),
            PORT / "ifindex": b"6\n", PORT / "carrier": b"1\n",
            PORT / "speed": speed,
        }
        netdev_names = {
            "rx_bytes", "tx_bytes", "rx_packets", "tx_packets",
            "rx_dropped", "tx_dropped", "rx_errors", "tx_errors", "rx_missed_errors",
        }
        netdev_values = {**dict.fromkeys(netdev_names, b"0\n"), "rx_missed_errors": None}
        netdev_values.update(netdev or {})

        def read(path):
            if path in read_values:
                return read_values[path]
            if path == PORT / "carrier_changes":
                return next(changes)
            self.assertEqual(path.parent, PORT / "statistics")
            self.assertIn(path.name, netdev_names)
            value = netdev_values[path.name]
            if value is None:
                raise FileNotFoundError
            return value

        def resolve(path, *, strict):
            self.assertTrue(strict)
            return {PORT / "device": device, PCI: DEVICE, PORT: DEVICE / "net" / IFACE}[path]

        def readlink(path):
            self.assertEqual(path, PORT / "device")
            return LINK

        def run(command, **kwargs):
            self.assertIn(command, (DRIVER_ARGV, STATS_ARGV))
            self.assertEqual(kwargs["env"]["LC_ALL"], "C")
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            self.assertFalse(kwargs.get("shell"))
            self.assertGreater(kwargs["timeout"], 0)
            events.append(command)
            if command == DRIVER_ARGV:
                return subprocess.CompletedProcess(command, 0, driver, b"")
            return subprocess.CompletedProcess(command, status, stats, b"private stderr")

        def monotonic_ns():
            events.append("clock")
            return next(clocks)

        def forbidden(*args, **kwargs):
            self.fail("snapshot attempted a direct open, mutation or shell command")

        stdout = io.StringIO()
        with ExitStack() as stack:
            for owner, name, replacement in (
                (Path, "read_bytes", read), (Path, "resolve", resolve),
                (os, "readlink", readlink), (subprocess, "run", run),
                (time, "monotonic_ns", monotonic_ns), (builtins, "open", forbidden),
                (io, "open", forbidden), (os, "open", forbidden),
                (os, "unlink", forbidden), (os, "system", forbidden),
            ):
                stack.enter_context(patch.object(owner, name, replacement))
            stack.enter_context(patch.object(sys, "argv", ["-c", argv[5]]))
            stack.enter_context(redirect_stdout(stdout))
            exec(program, {})
        self.assertEqual(events, [DRIVER_ARGV, "clock", STATS_ARGV, "clock", DRIVER_ARGV])
        self.assertNotIn("private", stdout.getvalue())
        return json.loads(stdout.getvalue())

    def pair(self, role="server"):
        return self.capture(role, BASE, START), self.capture(role, AFTER, END)

    def test_unknown_unsigned_speed_is_not_wire_headroom(self):
        before = self.capture("server", BASE, START)
        after = deepcopy(before)
        before["identity"]["speed_mbps"] = after["identity"]["speed_mbps"] = 4294967295
        result = check(before, after, HOSTS["server"])
        self.assertFalse(result["valid"] or result["clean"])
        self.assertIsNone(result["rx_link_fraction"])
        self.assertIsNone(result["tx_link_fraction"])

    def test_valid_c6525(self):
        for role, host in HOSTS.items():
            with self.subTest(role=role):
                before = self.capture(role, BASE, START, extra=b"     private: secret\n")
                after = self.capture(role, AFTER, END)
                result = check(before, after, host)
                self.assertTrue(result["valid"])
                self.assertTrue(result["clean"])
                self.assertEqual(result["commands"], {"driver": DRIVER_ARGV, "statistics": STATS_ARGV})
                identity = result["identity"]
                self.assertEqual(identity["boot"], host["boot"])
                self.assertEqual(identity["ssh_host"], host["ssh"].split("@")[1])
                self.assertEqual(identity["bdf"], host["bdf"])
                self.assertEqual(identity["device_link"], LINK)
                self.assertEqual(identity["device_path"], str(DEVICE))
                self.assertEqual(identity["driver"], "mlx5_core")
                self.assertEqual(identity["ifindex"], 6)
                self.assertEqual(identity["speed_mbps"], 25_000)
                self.assertEqual(before["ethtool"]["tx_bytes_phy"], BASE["tx_bytes_phy"])
                self.assertEqual(result["ethtool_deltas"]["rx_packets_phy"], ADVANCE["rx_packets_phy"])
                self.assertTrue(result["physical_packets_complete"])
                self.assertTrue(result["physical_bytes_complete"])
                self.assertTrue(result["loss_counters_complete"])
                self.assertEqual(result["interval"], {
                    "min_ns": 1_980_000_000, "max_ns": 2_020_000_000, "midpoint_ns": 2_000_000_000,
                })
                self.assertEqual((result["rx_bps"], result["tx_bps"]), (10e9, 5e9))
                self.assertEqual((result["rx_link_fraction"], result["tx_link_fraction"]), (0.4, 0.2))
                self.assertEqual(result["netdev_deltas"]["rx_bytes"], 0)
                self.assertIsNone(result["netdev_deltas"]["rx_missed_errors"])
                self.assertFalse(result["netdev_counters_complete"])
                self.assertEqual(result["netdev_losses"], {})
                self.assertIn("include setup", result["time_basis"])

    def test_missing_counters_and_generic_zeros(self):
        before = self.capture("server", BASE, START)
        counters = dict(AFTER)
        del counters["rx_out_of_buffer"], counters["rx_packets_phy"]
        counters.update(rx_packets=0, rx_bytes=0, rx_dropped=0)
        after = self.capture("server", counters, END)
        result = check(before, after, HOSTS["server"])
        self.assertTrue(result["valid"])
        self.assertFalse(result["clean"])
        self.assertFalse(result["loss_counters_complete"])
        self.assertFalse(result["physical_packets_complete"])
        self.assertIsNone(result["ethtool_deltas"]["rx_packets_phy"])
        self.assertIsNone(result["ethtool_deltas"]["rx_out_of_buffer"])
        self.assertEqual(result["netdev_losses"], {})
        del counters["rx_bytes_phy"]
        result = check(before, self.capture("server", counters, END), HOSTS["server"])
        self.assertFalse(result["valid"])
        self.assertFalse(result["physical_bytes_complete"])
        self.assertIsNone(result["rx_bps"])

    def test_unsupported_placement_or_live_identity(self):
        host = HOSTS["server"]
        for drift in (
            {"ssh": "amd115.utah.cloudlab.us"}, {"boot": HOSTS["client"]["boot"]},
            {"lower_interface": "eno33np0"}, {"bdf": "0000:01:00.0"},
            {"ssh": host["ssh"] + "; invalid"},
        ):
            with self.subTest(drift=drift), self.assertRaises(ValueError):
                snapshot_command({**host, **drift})
        for drift in (
            {"boot": (HOSTS["client"]["boot"] + "\n").encode("ascii")},
            {"boot": host["boot"].encode("ascii") + b" \n"},
            {"speed": b"10000\n"}, {"speed": b"-1\n"}, {"speed": b"4294967295\n"},
            {"device": DEVICE.with_name("0000:41:00.1")},
            {"driver": DRIVER.replace(b"mlx5_core", b"other_driver")},
            {"driver": DRIVER.replace(b"0000:41:00.0", b"0000:41:00.1")},
            {"driver": DRIVER + b"driver: mlx5_core\n"},
            {"carrier_after": b"8\n"},
        ):
            with self.subTest(drift=drift), self.assertRaises(SystemExit):
                self.capture("server", BASE, START, **drift)

    def test_capture_rejects_malformed_known_fields(self):
        for line in (
            b"rx_bytes_phy: -1", b"rx_bytes_phy: 1.0", b"rx_bytes_phy: 1,000",
            b"rx_bytes_phy: 18446744073709551616", b"rx_bytes_phy=7",
            b"rx_bytes_phy:", b"rx_bytes_phy: invalid private value",
        ):
            counters = {name: value for name, value in BASE.items() if name != "rx_bytes_phy"}
            with self.subTest(line=line):
                with self.assertRaises(SystemExit) as error:
                    self.capture("server", counters, START, extra=line + b"\n")
                self.assertNotIn("private", str(error.exception))
        with self.assertRaisesRegex(SystemExit, "duplicate"):
            self.capture("server", BASE, START, extra=b"     tx_bytes_phy: 7\n")
        with self.assertRaisesRegex(SystemExit, "^ethtool -S failed$"):
            self.capture("server", BASE, START, status=1)

    def test_replay_rejects_identity_and_time_drift(self):
        before, after = self.pair()
        other = Path("/sys/devices/pci0000:42/0000:42:03.1/0000:41:00.0")
        for field, value in (
            ("boot", HOSTS["client"]["boot"]), ("bdf", "0000:41:00.1"),
            ("speed_mbps", 50_000), ("speed_mbps", 24_999), ("ifindex", 17),
            ("carrier_changes", 9), ("device_link", str(DEVICE)),
            ("device_link", "../../../0000:41:00.1"), ("device_path", str(other)),
            ("interface", "eno33np0"), ("driver", "other_driver"),
        ):
            with self.subTest(field=field, value=value):
                candidate = {**after, "identity": {**after["identity"], field: value}}
                result = check(before, candidate, HOSTS["server"])
                self.assertFalse(result["valid"])
                self.assertFalse(result["clean"])
                self.assertIsNone(result["rx_bps"])
        for candidate in (
            {**after, "start_ns": START[0] + 1},
            {**after, "end_ns": END[0]},
            {**after, "end_ns": str(END[1])},
            {**after, "commands": {"driver": DRIVER_ARGV, "statistics": ["ethtool", "-S", "eno33np0"]}},
        ):
            self.assertFalse(check(before, candidate, HOSTS["server"])["valid"])
        self.assertFalse(check(after, before, HOSTS["server"])["valid"])
        self.assertFalse(check(before, after, HOSTS["client"])["valid"])

    def test_replay_rejects_reset_malformed_and_flat_traffic(self):
        before, after = self.pair()
        for source, field, value in (
            ("ethtool", "rx_bytes_phy", BASE["rx_bytes_phy"] - 1),
            ("ethtool", "tx_bytes_phy", BASE["tx_bytes_phy"]),
            ("ethtool", "tx_packets_phy", BASE["tx_packets_phy"]),
            ("ethtool", "rx_packets_phy", 0),
            ("ethtool", "rx_out_of_buffer", 0),
            ("ethtool", "rx_crc_errors_phy", False),
            ("ethtool", "rx_bytes_phy", str(AFTER["rx_bytes_phy"])),
            ("netdev", "rx_errors", -1),
        ):
            with self.subTest(source=source, field=field, value=value):
                candidate = deepcopy(after)
                candidate[source][field] = value
                result = check(before, candidate, HOSTS["server"])
                self.assertFalse(result["valid"])
                self.assertFalse(result["clean"])
                self.assertIsNone(result["tx_bps"])
        first = deepcopy(before)
        first["netdev"]["rx_bytes"] = 10
        self.assertFalse(check(first, after, HOSTS["server"])["valid"])

    def test_every_observed_driver_loss_invalidates_clean_status(self):
        before, after = self.pair()
        for name in ("rx_discards_phy", "rx_crc_errors_phy", "rx_symbol_err_phy",
                     "tx_discards_phy", "rx_out_of_buffer"):
            with self.subTest(name=name):
                candidate = deepcopy(after)
                candidate["ethtool"][name] += 1
                result = check(before, candidate, HOSTS["server"])
                self.assertTrue(result["valid"])
                self.assertFalse(result["clean"])
                self.assertTrue(result["loss_counters_complete"])
                self.assertEqual(result["mlx5_losses"], {name: 1})

    def test_replay_rejects_impossible_ethernet_deltas(self):
        before = self.capture("server", BASE, START)
        for deltas, problem in (
            ({"rx_bytes_phy": 10_000_000_000}, "rx_bytes_phy.*link capacity"),
            ({"rx_packets_phy": 4_000_000_000}, "rx_packets_phy.*packet capacity"),
            ({"tx_packets_phy": 21_000_000}, "tx_packets_phy.*minimum Ethernet frame"),
            ({"rx_packets_phy": 1}, "rx_packets_phy.*maximum Ethernet frame"),
            ({"tx_packets_phy": 1}, "tx_packets_phy.*maximum Ethernet frame"),
            ({"tx_bytes_phy": 6_300_000_000}, "tx_bytes_phy.*Ethernet overhead"),
        ):
            with self.subTest(deltas=deltas):
                counters = {**AFTER, **{name: BASE[name] + delta for name, delta in deltas.items()}}
                after = self.capture("server", counters, END)
                result = check(before, after, HOSTS["server"])
                self.assertFalse(result["valid"])
                self.assertFalse(result["clean"])
                self.assertRegex("\n".join(result["problems"]), problem)
                self.assertIsNone(result["rx_bps"])
                self.assertIsNone(result["tx_bps"])
                self.assertIsNone(result["rx_link_fraction"])
                self.assertIsNone(result["tx_link_fraction"])

    def test_replay_accepts_jumbo_frames(self):
        before = self.capture("server", BASE, START)
        jumbo_octets = 9_000 + 14 + 4 + 4  # Payload, Ethernet header, VLAN tag, FCS.
        counters = {
            **AFTER,
            "rx_bytes_phy": BASE["rx_bytes_phy"] + 100_000 * jumbo_octets,
            "rx_packets_phy": BASE["rx_packets_phy"] + 100_000,
            "tx_bytes_phy": BASE["tx_bytes_phy"] + 50_000 * jumbo_octets,
            "tx_packets_phy": BASE["tx_packets_phy"] + 50_000,
        }
        after = self.capture("server", counters, END)
        result = check(before, after, HOSTS["server"])
        self.assertTrue(result["valid"])
        self.assertTrue(result["clean"])
        self.assertEqual((result["rx_bps"], result["tx_bps"]), (3_608_800_000, 1_804_400_000))

    def test_replay_accepts_midpoint_over_line_rate_within_longest_interval(self):
        before = self.capture("server", BASE, START)
        counters = {**AFTER, "rx_bytes_phy": BASE["rx_bytes_phy"] + 6_260_000_000}
        after = self.capture("server", counters, END)
        result = check(before, after, HOSTS["server"])
        self.assertTrue(result["valid"])
        self.assertTrue(result["clean"])
        self.assertEqual(result["interval"]["max_ns"], 2_020_000_000)
        self.assertGreater(result["rx_link_fraction"], 1)

    def test_every_observed_netdev_loss_invalidates_clean_status(self):
        for name in ("rx_dropped", "tx_dropped", "rx_errors", "tx_errors", "rx_missed_errors"):
            with self.subTest(name=name):
                before = self.capture("server", BASE, START, netdev={name: b"7\n"})
                after = self.capture("server", AFTER, END, netdev={name: b"8\n"})
                result = check(before, after, HOSTS["server"])
                self.assertTrue(result["valid"])
                self.assertFalse(result["clean"])
                self.assertTrue(result["loss_counters_complete"])
                self.assertEqual(result["mlx5_losses"], {})
                self.assertEqual(result["netdev_losses"], {name: 1})


if __name__ == "__main__":
    unittest.main()
