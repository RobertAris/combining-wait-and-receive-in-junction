"""Boot-bound RX steering for the amd114 Linux sensitivity.

Run as root. Use a fresh 12-character lowercase hex token for each apply. Capture
observe JSON around the trial, stop the listener, then restore the same token.
The timer also restores independently if the operator or listener is still up.
Keep other writers to this NIC's n-tuple settings out of the trial: ethtool
provides no atomic compare-and-delete operation. Copy the /run journal off host.
If the verified rule disappears before authorized deletion, restore reports
treatment_drift and withholds the since-apply counter delta.
"""

import argparse
from contextlib import contextmanager
import ctypes
import datetime
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import select
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time

HOST = "amd114"
NODENAME = "node0.jahnke-329924.cis-7000-fa26-pg0.utah.cloudlab.us"
BOOT = "55c9e9ad-ad82-4822-b0e4-807c6e312591"
NIC = "enp65s0f0np0"
BDF = "0000:41:00.0"
DRIVER = "mlx5_core"
IP = "10.10.1.1"
PORT = 43081
QUEUE = CPU = 4
IRQ = 155
RINGS = 32
BASE = Path("/run/junction-burst-queue-329924")
SOURCE = Path(__file__).resolve()
CUTOFF = datetime.datetime.fromisoformat("2026-12-03T07:30:00-05:00").timestamp()
MAX_LIFETIME = 900
RESTORE_RESERVE = 150
COMMAND_TIMEOUT = 4
MAX_OUTPUT = 512 * 1024
PYTHON = "/usr/bin/python3"
FEATURE = ("ethtool", "-K", NIC, "ntuple")
INSERT = ("ethtool", "-N", NIC, "flow-type", "tcp4", "dst-ip", IP,
          "dst-port", str(PORT), "action", str(QUEUE), "loc", "0")
DELETE = ("ethtool", "-N", NIC, "delete", "0")


class PolicyError(RuntimeError):
    pass


EXPECTED_ERRORS = (PolicyError, OSError, ValueError, subprocess.SubprocessError)


def require(condition, message):
    if not condition:
        raise PolicyError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True).encode()


def run_command(argv):
    """Bound time and output even if a tool emits continuously."""
    env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}
    deadline = time.monotonic() + COMMAND_TIMEOUT
    proc = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    output = bytearray()
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([proc.stdout], [], [], remaining)[0]:
                raise subprocess.TimeoutExpired(argv, COMMAND_TIMEOUT, output=bytes(output))
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                break
            output.extend(chunk)
            if len(output) > MAX_OUTPUT:
                raise PolicyError(f"command exceeded output budget: {argv}")
        status = proc.wait(timeout=max(0, deadline - time.monotonic()))
        return status, output.decode("utf-8", errors="replace")
    finally:
        proc.stdout.close()
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                pass


class Audit:
    def __init__(self, commands, runner):
        self.commands = commands
        self.runner = runner

    def __call__(self, *argv):
        event = {"argv": list(argv), "time": time.time()}
        self.commands.append(event)
        try:
            status, output = self.runner(argv)
        except (OSError, PolicyError, subprocess.SubprocessError) as exc:
            event["error"] = str(exc)
            if isinstance(exc, subprocess.TimeoutExpired) and exc.output:
                event["partial_output"] = exc.output.decode("utf-8", errors="replace")
            raise
        event.update(status=status, output=output, sha256=digest(output.encode()))
        require(status == 0, f"command exited {status}: {argv}: {output[:400].strip()}")
        return output


def one(pattern, text, label, flags=re.M):
    matches = re.findall(pattern, text, flags)
    require(len(matches) == 1, f"missing or ambiguous {label}")
    return matches[0]


def ntuple(features):
    value = one(r"^ntuple-filters:[ \t]*(on|off)([^\n]*)$", features, "ntuple-filters")
    require(not value[1].strip(), "unsupported ntuple-filters state (must be mutable)")
    return value[0]


def rule_table(text):
    rings = int(one(r"^(\d+) RX rings available\s*$", text, "RX ring count"))
    require(rings == RINGS, f"unexpected RX ring count: {rings}")
    count = int(one(r"^Total (\d+) rules?\s*$", text, "rule count"))
    # Retain the entire block for change detection, including unfamiliar fields.
    blocks = re.split(r"^Filter:[ \t]*(\d+)[ \t]*$", text, flags=re.M)
    require(all(re.fullmatch(r"\d+ RX rings available|Total \d+ rules?", line.strip())
                for line in blocks[0].splitlines() if line.strip()),
            "unfamiliar header in filter listing")
    ids = [int(value) for value in blocks[1::2]]
    require(len(ids) == count == len(set(ids)), "incomplete or duplicate filter listing")
    return {str(loc): block.strip() for loc, block in zip(ids, blocks[2::2])}


def exact_display(block):
    fields = {}
    for line in block.splitlines():
        label, sep, value = line.strip().partition(":")
        if not sep or label in fields:
            return False
        fields[label] = value.strip()
    expected = {
        "Rule Type": "TCP over IPv4",
        "Action": f"Direct to queue {QUEUE}",
        "Src IP addr": ("0.0.0.0", 32, 0),
        "Dest IP addr": (IP, 32, 0xffffffff),
        "TOS": ("0", 8, 0),
        "Src port": ("0", 16, 0),
        "Dest port": (str(PORT), 16, 0xffff),
    }
    if fields.keys() != expected.keys():
        return False
    polarities = set()
    for label, spec in expected.items():
        if isinstance(spec, str):
            if fields[label] != spec:
                return False
            continue
        wanted, bits, mask = spec
        match = re.fullmatch(r"(\S+)\s+mask:\s+(\S+)", fields[label])
        if not match:
            return False
        value, displayed = match.groups()

        def number(word):
            if bits == 32 and "." in word:
                return int(ipaddress.IPv4Address(word))
            return int(word, 16 if word.lower().startswith("0x") else 10)

        try:
            if number(value) != number(wanted):
                return False
            shown = number(displayed)
        except ValueError:
            return False
        if shown == mask:
            polarities.add("direct")
        elif shown == mask ^ ((1 << bits) - 1):
            polarities.add("inverse")
        else:
            return False
    return len(polarities) == 1


# Linux UAPI (linux/ethtool.h, linux/if.h) on the fixed x86_64 host.
# ETHTOOL_GRXCLSRULE is read-only. Its masks anchor the ambiguous CLI display.
class FlowSpec(ctypes.Structure):
    _fields_ = [
        ("flow_type", ctypes.c_uint32),
        ("header", ctypes.c_ubyte * 52),
        ("header_extension", ctypes.c_ubyte * 20),
        ("mask", ctypes.c_ubyte * 52),
        ("mask_extension", ctypes.c_ubyte * 20),
        ("ring_cookie", ctypes.c_uint64),
        ("location", ctypes.c_uint32),
    ]


class Rxnfc(ctypes.Structure):
    _fields_ = [
        ("cmd", ctypes.c_uint32), ("flow_type", ctypes.c_uint32),
        ("data", ctypes.c_uint64), ("fs", FlowSpec), ("rule_count", ctypes.c_uint32),
    ]


class Ifreq(ctypes.Structure):
    _fields_ = [("name", ctypes.c_char * 16), ("data", ctypes.c_void_p),
                ("padding", ctypes.c_ubyte * 16)]


def kernel_rule():
    require((ctypes.sizeof(Rxnfc), FlowSpec.ring_cookie.offset, ctypes.sizeof(Ifreq))
            == (192, 152, 40), "unsupported ethtool ioctl ABI")
    query = Rxnfc(cmd=0x2f)  # ETHTOOL_GRXCLSRULE
    query.fs.location = 0
    request = Ifreq(name=NIC.encode(), data=ctypes.addressof(query))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as fd:
        fcntl.ioctl(fd, 0x8946, bytearray(request))  # SIOCETHTOOL
    fs = query.fs
    return {
        "flow_type": fs.flow_type, "location": fs.location, "queue": fs.ring_cookie,
        "header": bytes(fs.header).hex(), "mask": bytes(fs.mask).hex(),
        "header_extension": bytes(fs.header_extension).hex(),
        "mask_extension": bytes(fs.mask_extension).hex(),
    }


EXPECTED_KERNEL = {
    "flow_type": 1,  # TCP_V4_FLOW, without extension, RSS or VF flags.
    "location": 0, "queue": QUEUE,
    "header": struct.pack("!4s4sHHB", bytes(4), socket.inet_aton(IP), 0, PORT, 0)
                    .ljust(52, b"\0").hex(),
    "mask": struct.pack("!IIHHB", 0, 0xffffffff, 0, 0xffff, 0)
                  .ljust(52, b"\0").hex(),
    "header_extension": bytes(20).hex(), "mask_extension": bytes(20).hex(),
}


class Host:
    def read(self, path):
        with Path(path).open() as stream:
            value = stream.read(MAX_OUTPUT + 1)
        require(len(value) <= MAX_OUTPUT, f"oversize read: {path}")
        return value.strip()

    def exists(self, path):
        return Path(path).exists()

    def link(self, path):
        return Path(path).resolve(strict=True).name

    def namespace(self, pid):
        info = os.stat(f"/proc/{pid}/ns/net")
        return info.st_dev, info.st_ino

    def identity(self):
        require(os.geteuid() == 0 and sys.platform == "linux" and os.uname().machine == "x86_64",
                "requires root on the fixed x86_64 Linux host")
        require(self.read("/proc/sys/kernel/random/boot_id") == BOOT, "wrong boot")
        hostname = self.read("/proc/sys/kernel/hostname")
        require(hostname == NODENAME, f"wrong hostname: {hostname}")
        require(self.namespace("self") == self.namespace(1),
                "requires the host network namespace")
        return hostname

    def device(self, cmd):
        path = f"/sys/class/net/{NIC}"
        for module in ("ksched", "fake_idle"):
            require(not self.exists(f"/sys/module/{module}"), f"{module} loaded")
        require(self.read(f"{path}/type") == "1"
                and self.link(f"{path}/device") == BDF
                and self.link(f"{path}/device/driver") == DRIVER, "wrong physical Ethernet device")
        address = cmd("ip", "-o", "-4", "addr", "show", "dev", NIC)
        one(rf"^\d+:\s+{NIC}\s+inet\s+{re.escape(IP)}/24(?:\s|$)",
            address, "dedicated IPv4 address")
        return address

    def sockets(self, cmd):
        return cmd("ss", "-H", "-ltn", f"sport = :{PORT}")

    def rules(self, cmd, helper):
        raw = cmd("ethtool", "-u", NIC)
        filters = rule_table(raw)
        native = None
        owned = None
        error = None
        if "0" in filters:
            try:
                native = json.loads(cmd(PYTHON, "-I", str(helper), "--read-kernel-rule"))
                if exact_display(filters["0"]) and native == EXPECTED_KERNEL:
                    owned = digest(canonical([filters["0"], native]))
            except EXPECTED_ERRORS as exc:
                error = str(exc)
        return {"filters": filters, "native_loc0": native, "exact_digest": owned,
                "native_error": error}

    def interrupts(self):
        raw = self.read("/proc/interrupts")
        cpus = raw.splitlines()[0].split() if raw else []
        require(f"CPU{CPU}" in cpus and all(re.fullmatch(r"CPU\d+", c) for c in cpus),
                "missing Linux per-CPU interrupt counts")
        mapping = {}
        counts = {}
        for line in raw.splitlines()[1:]:
            match = re.fullmatch(rf"\s*(\d+):\s+(.*?)\s+(mlx5_comp\d+@pci:{re.escape(BDF)})",
                                 line)
            if not match:
                continue
            irq, columns, name = match.groups()
            values = columns.split()[:len(cpus)]
            require(len(values) == len(cpus) and all(v.isdecimal() for v in values)
                    and irq not in mapping, "invalid mlx5 interrupt counters")
            mapping[irq] = name
            counts[irq] = dict(zip(cpus, map(int, values)))
        require(mapping.get(str(IRQ)) == f"mlx5_comp{QUEUE}@pci:{BDF}"
                and list(mapping.values()).count(f"mlx5_comp{QUEUE}@pci:{BDF}") == 1,
                "queue 4 IRQ mapping changed")
        affinity = {
            name: self.read(f"/proc/irq/{IRQ}/{name}")
            for name in ("effective_affinity_list", "smp_affinity_list")
        }
        require(affinity["effective_affinity_list"] == str(CPU),
                "queue 4 IRQ must have effective affinity solely on CPU 4")
        return mapping, affinity, counts

    def snapshot(self, cmd):
        address = self.device(cmd)
        rps_path = f"/sys/class/net/{NIC}/queues/rx-{QUEUE}"
        rps = {name: self.read(f"{rps_path}/{name}") for name in ("rps_cpus", "rps_flow_cnt")}
        require(re.fullmatch(r"0+(?:,0+)*", rps["rps_cpus"]) and rps["rps_flow_cnt"] == "0",
                "queue 4 RPS/RFS must be disabled")
        features = cmd("ethtool", "-k", NIC)
        initial_feature = ntuple(features)
        rss = cmd("ethtool", "-x", NIC)
        one(rf"^RX flow hash indirection table for {NIC} with {RINGS} RX ring\(s\):\s*$",
            rss, "default RSS indirection table")
        require(re.search(r"^\s*0:\s+\d+", rss, re.M), "missing RSS indirection entries")
        coalesce = cmd("ethtool", "-c", NIC)
        require(re.search(r"^rx-usecs:\s*\d+", coalesce, re.M), "missing coalescing readback")
        stats = cmd("ethtool", "-S", NIC)
        rows = re.findall(r"^\s*rx(\d+)_packets:\s*(\d+)\s*$", stats, re.M)
        packets = {queue: int(value) for queue, value in rows}
        require(len(rows) == RINGS and packets.keys() == {str(i) for i in range(RINGS)},
                "missing or ambiguous per-RX-queue packet counters")
        mapping, affinity, counts = self.interrupts()
        invariants = {
            "address": address, "rps": rps, "rss": rss, "coalesce": coalesce,
            "other_features": re.sub(r"^ntuple-filters:[^\n]*\n?", "", features, flags=re.M),
            "irq_mapping": mapping, "target_irq_affinity": affinity,
        }
        return {
            "time": time.time(), "ntuple": initial_feature, "invariants": invariants,
            "invariants_sha256": digest(canonical(invariants)),
            "rx_packets": packets, "irq_counts_by_cpu": counts,
        }


def delta(before, after):
    result = {}
    for key in ("rx_packets", "irq_counts_by_cpu"):
        def subtract(old, new):
            if isinstance(old, dict):
                require(old.keys() == new.keys(), f"{key} counter inventory changed")
                return {name: subtract(value, new[name]) for name, value in old.items()}
            require(new >= old, f"{key} counter reset")
            return new - old

        result[key] = subtract(before[key], after[key])
    return result


class Store:
    def __init__(self, path, uid=0):
        self.path = path
        self.uid = uid

    def check(self, info, kind, mode):
        require(kind(info.st_mode) and info.st_uid == self.uid
                and stat.S_IMODE(info.st_mode) == mode, "unsafe queue policy runtime path")

    @contextmanager
    def locked(self, wait=0):
        self.path.mkdir(mode=0o700, exist_ok=True)
        self.check(self.path.lstat(), stat.S_ISDIR, 0o700)
        lock = self.path / "lock"
        fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "rb") as stream:
            self.check(os.fstat(stream.fileno()), stat.S_ISREG, 0o600)
            deadline = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as exc:
                    if time.monotonic() >= deadline:
                        raise PolicyError("queue policy lock busy; retry") from exc
                    time.sleep(0.1)
            yield

    def state_path(self, token):
        require(re.fullmatch(r"[0-9a-f]{12}", token), "expected a 12-character lowercase hex token")
        return self.path / (token + ".json")

    def helper(self, token):
        return self.state_path(token).with_suffix(".py")

    def load(self, token):
        path = self.state_path(token)
        self.check(path.lstat(), stat.S_ISREG, 0o600)
        record = json.loads(path.read_text())
        require(record["token"] == token and record["boot"] == BOOT, "journal identity mismatch")
        return record

    def active(self):
        active = []
        for path in self.path.glob("*.json"):
            record = self.load(path.stem)
            if not record["complete"]:
                active.append(record)
        require(len(active) <= 1, "multiple unfinished journals")
        return active[0] if active else None

    def sync_directory(self):
        fd = os.open(self.path, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def save(self, record):
        path = self.state_path(record["token"])
        fd, temp = tempfile.mkstemp(dir=self.path, prefix=".state-")
        try:
            with os.fdopen(fd, "w") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(record, stream, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
            self.sync_directory()
        finally:
            Path(temp).unlink(missing_ok=True)

    def freeze(self, token, source):
        path = self.helper(token)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o500)
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o500)
            stream.write(source)
            stream.flush()
            os.fsync(stream.fileno())
        self.sync_directory()

    def check_helper(self, record):
        path = self.helper(record["token"])
        self.check(path.lstat(), stat.S_ISREG, 0o500)
        require(digest(path.read_bytes()) == record["helper_sha256"],
                "recovery helper content changed")


class Policy:
    def __init__(self, host, store, runner=run_command, wall=time.time, monotonic=time.monotonic):
        self.host = host
        self.store = store
        self.runner = runner
        self.wall = wall
        self.monotonic = monotonic

    def attempt(self, action):
        return {"action": action, "started_at": self.wall(), "commands": [], "samples": {}}

    def capture(self, attempt, cmd, label, helper=SOURCE):
        # Save the raw command evidence even if a parser rejects the snapshot.
        sample = self.host.snapshot(cmd)
        sample["rules"] = self.host.rules(cmd, helper)
        attempt["samples"][label] = sample
        return sample

    def timer(self, record, cmd):
        wall = self.wall()
        # Leave time for recovery before the hard cutoff. The calendar trigger
        # also guards the wall cutoff if the wall and monotonic clocks diverge.
        expiry = int(min(wall + MAX_LIFETIME - 10, CUTOFF - RESTORE_RESERVE))
        lifetime = int(expiry - wall) - COMMAND_TIMEOUT
        require(lifetime >= 30, "insufficient time before the hard cutoff")
        unit = record["unit"]
        helper = self.store.helper(record["token"])
        calendar = datetime.datetime.fromtimestamp(expiry, datetime.timezone.utc)
        record["timer"] = {
            "wall_expiry": expiry, "monotonic_budget_end": self.monotonic() + lifetime,
            "relative_seconds": lifetime, "cutoff": CUTOFF,
        }
        self.store.save(record)
        cmd(
            "systemd-run", "--unit=" + unit, f"--on-active={lifetime}s",
            "--on-calendar=" + calendar.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "--timer-property=AccuracySec=1us", "--timer-property=RandomizedDelaySec=0",
            "--timer-property=RemainAfterElapse=no",
            "--property=User=root", "--property=Restart=on-failure",
            "--property=RestartSec=4s", "--property=RuntimeMaxSec=120s",
            "--property=StartLimitIntervalSec=900s", "--property=StartLimitBurst=3",
            "--", PYTHON, "-I", str(helper), "restore", record["token"], "--automatic",
        )
        service = cmd("systemctl", "show", "-p", "User", unit + ".service")
        require(service.strip() == "User=root", "recovery service is not root-owned")
        self.timer_waiting(record, cmd)

    def timer_waiting(self, record, cmd):
        unit = record["unit"]
        show = cmd("systemctl", "show", "-p", "ActiveState", "-p", "SubState",
                   "-p", "Unit", unit + ".timer")
        require(set(show.splitlines()) == {"ActiveState=active", "SubState=waiting",
                                           f"Unit={unit}.service"},
                "independent recovery timer is not waiting")
        self.timer_budget(record)

    def timer_budget(self, record):
        remaining = min(record["timer"]["wall_expiry"] - self.wall(),
                        record["timer"]["monotonic_budget_end"] - self.monotonic())
        require(remaining > 2 * COMMAND_TIMEOUT, "recovery timer is about to expire")

    @staticmethod
    def unchanged(record, sample):
        before = record["before"]["invariants"]
        changed = [key for key, value in before.items() if sample["invariants"][key] != value]
        if changed and record.get("installed_digest"):
            record.setdefault("treatment_drift", {"reason": "observed changes in " + ", ".join(changed),
                                                   "placement_interval_valid": False})
        require(not changed, f"unexpected NIC/IRQ changes: {', '.join(changed)}")

    @staticmethod
    def classify(record, rules):
        filters = rules["filters"]
        if record["insert_attempted"] and "0" not in filters:
            record["rule_retired"] = True
            if record["installed_digest"] and "delete_intent" not in record:
                record["treatment_drift"] = {
                    "reason": "verified filter at location 0 disappeared before authorized deletion",
                    "placement_interval_valid": False,
                }
        eligible = (record["insert_attempted"] and not record["rule_retired"]
                    and not record["loc0_conflict"])
        owned = (eligible and rules["exact_digest"] is not None
                 and record["installed_digest"] in (None, rules["exact_digest"]))
        native_error = rules["native_error"]
        unverified = eligible and native_error is not None and exact_display(filters["0"])
        foreign = set(filters) - ({"0"} if owned or unverified else set())
        if foreign and record.get("installed_digest"):
            record.setdefault("treatment_drift", {"reason":"foreign filters observed during treatment",
                                                   "placement_interval_valid":False})
        record["foreign_seen"] |= bool(foreign)
        record["loc0_conflict"] |= "0" in foreign
        require(native_error is None, f"kernel rule readback failed: {native_error}")
        return owned, foreign

    def require_empty(self, record, cmd, helper, feature):
        live_feature = ntuple(cmd("ethtool", "-k", NIC))
        rules = self.host.rules(cmd, helper)
        self.classify(record, rules)
        require(live_feature == feature and not rules["filters"],
                "feature or filter table changed before mutation")

    def apply(self, token, attempt):
        require(self.store.active() is None, "prior queue policy needs restoration")
        require(not self.store.state_path(token).exists() and not self.store.helper(token).exists(),
                "token already reserved")
        cmd = Audit(attempt["commands"], self.runner)
        require(not self.host.sockets(cmd).strip(), f"TCP listener still on port {PORT}")
        before = self.capture(attempt, cmd, "before")
        require(not before["rules"]["filters"], "apply requires an empty RX filter table")
        require(self.wall() < CUTOFF - RESTORE_RESERVE - 35,
                "insufficient time before the hard cutoff")
        source = SOURCE.read_bytes()
        record = {
            "token": token, "boot": BOOT, "host": HOST, "nic": NIC, "bdf": BDF,
            "driver": DRIVER, "address": IP + "/24", "port": PORT,
            "queue": QUEUE, "irq": IRQ, "cpu": CPU,
            "unit": "junction-burst-queue-" + token, "helper_sha256": digest(source),
            "before": before, "before_sha256": digest(canonical(before)),
            "complete": False, "feature_attempted": False, "insert_attempted": False,
            "rule_retired": False, "feature_reverted": False, "installed_digest": None,
            "foreign_seen": False, "loc0_conflict": False, "attempts": [attempt],
            "plan": {"insert": list(INSERT), "enable": [*FEATURE, "on"]},
            "undo": {"delete": list(DELETE), "restore_feature": [*FEATURE, before["ntuple"]],
                     "original_ntuple": before["ntuple"]},
        }
        self.store.save(record)
        try:
            self.store.freeze(token, source)
            self.store.check_helper(record)
            helper = self.store.helper(token)
            self.timer(record, cmd)
            require(not self.host.sockets(cmd).strip(), f"TCP listener still on port {PORT}")
            ready = self.capture(attempt, cmd, "armed", helper)
            self.classify(record, ready["rules"])
            self.unchanged(record, ready)
            require(not ready["rules"]["filters"] and ready["ntuple"] == before["ntuple"],
                    "feature or filter table changed while arming")
            if before["ntuple"] == "off":
                self.timer_waiting(record, cmd)
                self.require_empty(record, cmd, helper, "off")
                self.timer_budget(record)
                record["feature_attempted"] = True
                self.store.save(record)
                cmd(*FEATURE, "on")
                ready = self.capture(attempt, cmd, "feature_enabled", helper)
                self.classify(record, ready["rules"])
                self.unchanged(record, ready)
            require(ready["ntuple"] == "on" and not ready["rules"]["filters"],
                    "ntuple did not enable with an empty filter table")
            require(not self.host.sockets(cmd).strip(), f"TCP listener still on port {PORT}")
            self.timer_waiting(record, cmd)
            self.require_empty(record, cmd, helper, "on")
            self.timer_budget(record)
            record["insert_attempted"] = True
            self.store.save(record)
            cmd(*INSERT)
            applied = self.capture(attempt, cmd, "applied", helper)
            owned, foreign = self.classify(record, applied["rules"])
            self.unchanged(record, applied)
            require(applied["ntuple"] == "on" and owned and not foreign,
                    "driver did not return the sole exact TCP rule on RX queue 4")
            self.timer_waiting(record, cmd)
            record["installed_digest"] = applied["rules"]["exact_digest"]
            record["applied"] = applied
            record["applied_sha256"] = digest(canonical(applied))
            record["apply_counter_delta"] = delta(before, applied)
            self.store.save(record)
            return record
        except EXPECTED_ERRORS as exc:
            attempt["error"] = str(exc)
            self.store.save(record)
            cleanup = self.attempt("apply-failure recovery")
            try:
                self.restore(record, cleanup, automatic=True)
            except EXPECTED_ERRORS as rollback_error:
                raise PolicyError(f"{exc}; recovery pending: {rollback_error}") from exc
            raise

    def restore(self, record, attempt, automatic=False):
        if record["complete"]:
            return record
        attempt["automatic"] = automatic
        record["attempts"].append(attempt)
        cmd = Audit(attempt["commands"], self.runner)
        try:
            self.undo(record, attempt, cmd, automatic)
        except EXPECTED_ERRORS as exc:
            attempt["error"] = str(exc)
            if record.get("installed_digest") and "delete_intent" not in record:
                record.setdefault("treatment_drift", {"reason":"pre-deletion check failed: " + str(exc),
                                                      "placement_interval_valid":False})
            raise
        finally:
            self.store.save(record)
        return record

    def undo(self, record, attempt, cmd, automatic):
        if not (record["feature_attempted"] or record["insert_attempted"]):
            record["complete"] = True
            return
        self.store.check_helper(record)
        helper = self.store.helper(record["token"])
        if not automatic:
            require(not self.host.sockets(cmd).strip(), f"stop TCP listener on port {PORT} first")
        # Counter or invariant drift must not prevent undoing a verifiably
        # owned rule. Device identity, current feature and rules are mandatory.
        self.host.device(cmd)
        try:
            current = self.capture(attempt, cmd, "before_restore", helper)
        except EXPECTED_ERRORS as exc:
            current = None
            attempt["before_restore_error"] = str(exc)
            if record.get("installed_digest") and "delete_intent" not in record:
                record.setdefault("treatment_drift", {"reason":"pre-restore observation failed: " + str(exc),
                                                       "placement_interval_valid":False})
        if current is not None:
            self.classify(record, current["rules"])
        rules = self.host.rules(cmd, helper)
        owned, _ = self.classify(record, rules)
        original = record["before"]["ntuple"]
        feature = ntuple(cmd("ethtool", "-k", NIC))
        record["feature_reverted"] |= feature == original
        self.store.save(record)
        may_disable = record["feature_attempted"] and not record["feature_reverted"]
        require(feature == original or (may_disable and original == "off" and feature == "on"),
                "ntuple-filters changed outside the policy")
        if owned:
            require(feature == "on", "unexpected ntuple state while rule is present")
            # The readback immediately before deletion must still identify loc 0.
            rules = self.host.rules(cmd, helper)
            owned, _ = self.classify(record, rules)
            require(owned, "filter at location 0 changed before deletion")
            # Refer to the first pre-delete sample across retries.
            record.setdefault("delete_intent", len(record["attempts"]) - 1)
            self.store.save(record)
            cmd(*DELETE)
        rules = self.host.rules(cmd, helper)
        self.classify(record, rules)
        self.store.save(record)
        require(not rules["filters"], f"filters still present at {sorted(rules['filters'])}")
        feature = ntuple(cmd("ethtool", "-k", NIC))
        if feature != original:
            require(may_disable and original == "off" and feature == "on",
                    "ntuple-filters changed outside the policy")
            require(not record["foreign_seen"],
                    "left ntuple enabled because unfamiliar filters were observed")
            rules = self.host.rules(cmd, helper)
            self.classify(record, rules)
            require(not rules["filters"], "left ntuple enabled because filters appeared")
            cmd(*FEATURE, "off")
            feature = ntuple(cmd("ethtool", "-k", NIC))
        require(feature == original, "original ntuple-filters state did not restore")
        record["feature_reverted"] = True
        self.store.save(record)
        after = self.capture(attempt, cmd, "restored", helper)
        self.classify(record, after["rules"])
        self.unchanged(record, after)
        require(not after["rules"]["filters"] and after["ntuple"] == original,
                "restored filters or ntuple state changed")
        require(current is not None, "before-restore counter/invariant evidence unavailable")
        self.unchanged(record, current)
        record["restore_counter_delta"] = delta(current, after)
        record["total_counter_delta"] = delta(record["before"], after)
        if "applied" in record and "delete_intent" in record and "treatment_drift" not in record:
            deletion = record["attempts"][record["delete_intent"]]
            before_delete = deletion["samples"].get("before_restore")
            if (before_delete is not None and before_delete["ntuple"] == "on"
                    and before_delete["rules"]["exact_digest"] == record["installed_digest"]
                    and before_delete["invariants"] == record["before"]["invariants"]):
                record["since_apply_counter_delta"] = delta(record["applied"], before_delete)
        record["restored"] = after
        record["restored_sha256"] = digest(canonical(after))
        record["complete"] = True

    def observe(self, attempt):
        record = self.store.active()
        try:
            helper = SOURCE
            if record and (record["feature_attempted"] or record["insert_attempted"]):
                self.store.check_helper(record)
                helper = self.store.helper(record["token"])
            cmd = Audit(attempt["commands"], self.runner)
            sample = self.capture(attempt, cmd, "observed", helper)
            attempt["sample_sha256"] = digest(canonical(sample))
            if record:
                attempt["token"] = record["token"]
                owned, foreign = self.classify(record, sample["rules"])
                record["feature_reverted"] |= (
                    record["feature_attempted"] and sample["ntuple"] == record["before"]["ntuple"]
                )
                self.unchanged(record, sample)
                require(record["installed_digest"] and owned and not foreign
                        and sample["ntuple"] == "on", "active policy readback changed or incomplete")
                if "treatment_drift" not in record:
                    attempt["since_apply_counter_delta"] = delta(record["applied"], sample)
                else:
                    attempt["treatment_drift"] = record["treatment_drift"]
        except EXPECTED_ERRORS as exc:
            if record:
                attempt["error"] = str(exc)
                if record.get("installed_digest"):
                    record.setdefault("treatment_drift", {"reason":"active observation failed: " + str(exc),
                                                         "placement_interval_valid":False})
                record["attempts"].append(attempt)
                self.store.save(record)
            raise
        return attempt


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    host = Host()
    if argv == ["--read-kernel-rule"]:
        try:
            host.identity()
            print(json.dumps(kernel_rule()))
            return 0
        except EXPECTED_ERRORS as exc:
            print(str(exc), file=sys.stderr)
            return 1
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="action", required=True)
    modes.add_parser("apply").add_argument("token")
    restore = modes.add_parser("restore")
    restore.add_argument("token")
    restore.add_argument("--automatic", action="store_true", help=argparse.SUPPRESS)
    modes.add_parser("observe")
    args = parser.parse_args(argv)
    policy = Policy(host, Store(BASE))
    attempt = policy.attempt(args.action)
    try:
        attempt.update(host=host.identity(), boot=BOOT, nic=NIC, bdf=BDF, queue=QUEUE, irq=IRQ)
        automatic = args.action == "restore" and args.automatic
        # An in-flight observation must not exhaust the timer's restart budget.
        with policy.store.locked(wait=45 if automatic else 0):
            if args.action == "observe":
                result = policy.observe(attempt)
            else:
                path = policy.store.state_path(args.token)
                attempt["journal"] = str(path)
                if args.action == "apply":
                    record = policy.apply(args.token, attempt)
                else:
                    record = policy.restore(policy.store.load(args.token), attempt, automatic)
                result = {"journal": str(path), "token": record["token"], "boot": record["boot"],
                          "complete": record["complete"], "installed_digest": record["installed_digest"],
                          "timer": record.get("timer")}
                if "treatment_drift" in record:
                    result["treatment_drift"] = record["treatment_drift"]
        print(json.dumps(result))
        return 0
    except EXPECTED_ERRORS as exc:
        attempt["error"] = str(exc)
        print(json.dumps(attempt))
        return 1


if __name__ == "__main__":
    sys.exit(main())
