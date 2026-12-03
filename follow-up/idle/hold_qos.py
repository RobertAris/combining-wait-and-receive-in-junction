#!/usr/bin/env python3
"""Run attached with sudo -n taskset -c 0 python3 hold_qos.py ROLE ID MODE SECONDS.

Creates followup/qos/ID under the existing
/users/jahnke/junction-dec02-stretch-329924/ROLE directory. Use sudo to touch
STOP there. Keep SSH attached for hangup detection.

ready.json records the hold start and deadline after pre-snapshot and effective
readback validation. Readiness is historical once the hold stops. receipt.json
records the stop reason, validity, FD state, snapshots and readback brackets
after cleanup. Both files are atomic and new-only.
The host field labels the physical machine. The nodename field records uname.
Errors before directory creation go to stderr. Forced exit can leave only
ready.json. The kernel releases any remaining request FD on process exit.

Monotonic brackets are boot-local. Snapshots span the hold and setup/cleanup.
cpuidle time, latency and residency are in µs. Host counters cannot attribute
idle state to an IRQ or application event. Package energy comes from powercap.
"""

import argparse
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import select
import signal
import stat
import struct
import sys
from time import monotonic_ns, time_ns


HOSTS = {
    "server": ("node0.jahnke-329924.cis-7000-fa26-pg0.utah.cloudlab.us",
               "55c9e9ad-ad82-4822-b0e4-807c6e312591", "amd114"),
    "client": ("node1.jahnke-329924.cis-7000-fa26-pg0.utah.cloudlab.us",
               "02ba7db3-2e78-4005-91de-e9711f73217c", "amd117"),
}
INTERFACE = "enp65s0f0np0"
BDF = "0000:41:00.0"
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
SYS = Path("/sys")
RUN_ROOT = Path("/users/jahnke/junction-dec02-stretch-329924")
DEVICE = Path("/dev/cpu_dma_latency")
INT32 = struct.Struct("=i")
NS = 1_000_000_000
# 2026-12-03 07:15 and 07:30 in America/New_York (EST).
LATEST_LAUNCH = int(datetime(2026, 12, 3, 12, 15, tzinfo=timezone.utc).timestamp()) * NS
HARD_END = int(datetime(2026, 12, 3, 12, 30, tzinfo=timezone.utc).timestamp()) * NS
POLL_MS = 250
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}\Z")


def parse_args(argv):
    launch, _, notes = __doc__.partition("\n\n")
    parser = argparse.ArgumentParser(description=launch, epilog=notes,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("role", choices=HOSTS)
    parser.add_argument("id")
    parser.add_argument("mode", choices=("default", "limit1"))
    parser.add_argument("seconds", type=int)
    args = parser.parse_args(argv)
    if not ID_PATTERN.fullmatch(args.id):
        parser.error("ID must be 1–80 ASCII letters, digits, dots, underscores or hyphens, starting with a letter or digit")
    if not 5 <= args.seconds <= 200:
        parser.error("SECONDS must be between 5 and 200")
    return args


def check_launch(now):
    if now >= LATEST_LAUNCH:
        raise ValueError("launch cutoff was 2026-12-03 07:15 Eastern")


def host_identity(role):
    if os.geteuid() != 0:
        raise ValueError("effective UID must be root")
    host = os.uname()
    if host.sysname != "Linux" or not re.match(r"6\.8(?:[.\-]|$)", host.release):
        raise ValueError(f"expected Linux 6.8, got {host.sysname} {host.release}")
    expected_node, expected_boot, machine = HOSTS[role]
    boot = BOOT_ID.read_text().strip()
    if (host.nodename, boot) != (expected_node, expected_boot):
        raise ValueError(f"unexpected host or boot for {role}: {host.nodename}, {boot}")
    affinity = sorted(os.sched_getaffinity(0))
    if affinity != [0]:
        raise ValueError(f"expected taskset -c 0, got CPU affinity {affinity}")
    nic_device = SYS / "class/net" / INTERFACE / "device"
    pci_device = SYS / "bus/pci/devices" / BDF
    if not nic_device.resolve(strict=True).samefile(pci_device):
        raise ValueError(f"{INTERFACE} does not resolve to PCI {BDF}")
    return {"host": machine, "nodename": host.nodename, "boot_id": boot, "kernel": host.release,
            "interface": INTERFACE, "pci_bdf": BDF, "affinity": affinity}


@contextmanager
def new_run_directory(role, run_id):
    # All traversal and publication use directory FDs, with no symlink follows.
    with ExitStack() as stack:
        parent = os.open(RUN_ROOT.anchor, DIR_FLAGS)
        stack.callback(os.close, parent)
        for component in (*RUN_ROOT.parts[1:], role):
            parent = os.open(component, DIR_FLAGS, dir_fd=parent)
            stack.callback(os.close, parent)
        for component in ("followup", "qos"):
            try:
                os.mkdir(component, 0o755, dir_fd=parent)
            except FileExistsError:
                pass
            parent = os.open(component, DIR_FLAGS, dir_fd=parent)
            stack.callback(os.close, parent)
        os.mkdir(run_id, 0o755, dir_fd=parent)
        run = os.open(run_id, DIR_FLAGS, dir_fd=parent)
        stack.callback(os.close, run)
        yield run


def publish(dir_fd, name, data, *, before_link=None):
    payload = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    temp = f".{name}.tmp"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                 0o444, dir_fd=dir_fd)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(payload)
        if before_link is not None:
            before_link()
        os.link(temp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
    finally:
        os.unlink(temp, dir_fd=dir_fd)


@contextmanager
def bracket(record):
    record["monotonic_start_ns"] = monotonic_ns()
    try:
        yield
    finally:
        record["monotonic_end_ns"] = monotonic_ns()


def error_text(exc):
    return f"{type(exc).__name__}: {exc}"


def uint(raw):
    if not re.fullmatch(r"[0-9]+", raw):
        raise ValueError(f"expected an unsigned decimal integer, got {raw!r}")
    return int(raw)


def online_cpus(raw):
    if not re.fullmatch(r"[0-9]+(?:-[0-9]+)?(?:,[0-9]+(?:-[0-9]+)?)*", raw):
        raise ValueError(f"invalid online CPU list {raw!r}")
    cpus = []
    for span in raw.split(","):
        first, _, last = span.partition("-")
        first, last = int(first), int(last or first)
        if first > last or (cpus and first <= cpus[-1]):
            raise ValueError(f"invalid online CPU list {raw!r}")
        cpus.extend(range(first, last + 1))
    return cpus


def read_fields(directory, fields, sample):
    errors = {}
    for field, convert in fields.items():
        try:
            sample[field] = convert((directory / field).read_text().strip())
        except (OSError, ValueError) as exc:
            sample[field] = None
            errors[field] = error_text(exc)
    sample["errors"] = errors


def idle_snapshot(cpu_root):
    fields = {"name": str, "time": uint, "usage": uint, "latency": uint,
              "residency": uint, "disable": uint}
    record = {"cpus": {}, "complete": False}
    with bracket(record):
        try:
            raw = (cpu_root / "online").read_text().strip()
            record["online_raw"] = raw
            record["online_cpus"] = online_cpus(raw)
        except (OSError, ValueError) as exc:
            record["error"] = error_text(exc)
            return record

        record["complete"] = True
        for cpu in record["online_cpus"]:
            idle_dir = cpu_root / f"cpu{cpu}/cpuidle"
            entry = record["cpus"][str(cpu)] = {"states": {}}
            try:
                states = sorted(path for path in idle_dir.iterdir()
                                if re.fullmatch(r"state[0-9]+", path.name))
                if not states:
                    raise ValueError(f"no cpuidle states in {idle_dir}")
            except (OSError, ValueError) as exc:
                entry["error"] = error_text(exc)
                record["complete"] = False
                continue
            for state in states:
                sample = entry["states"][state.name] = {}
                with bracket(sample):
                    read_fields(state, fields, sample)
                if sample["errors"]:
                    record["complete"] = False
    return record


def package_energy(powercap):
    record = {"available": False, "packages": [], "errors": []}
    with bracket(record):
        try:
            entries = sorted(powercap.iterdir())
        except OSError as exc:
            record["errors"].append(error_text(exc))
            return record

        # Linux exposes zones directly in the class, under their control-type
        # directory, or both. A control type has no colon; child zones can.
        candidates = [path for path in entries if ":" in path.name]
        for control in entries:
            if ":" not in control.name:
                try:
                    candidates.extend(sorted(path for path in control.iterdir() if ":" in path.name))
                except NotADirectoryError:
                    pass
                except OSError as exc:
                    record["errors"].append(error_text(exc))

        seen = set()
        for path in candidates:
            try:
                zone = path.resolve(strict=True)
                if zone in seen:
                    continue
                seen.add(zone)
                name = (zone / "name").read_text().strip()
            except (OSError, ValueError, RuntimeError) as exc:
                record["errors"].append(f"{path}: {error_text(exc)}")
                continue
            if name != "package" and not name.startswith("package-"):
                continue
            sample = {"name": name, "path": str(path), "resolved_path": str(zone)}
            with bracket(sample):
                read_fields(zone, {"energy_uj": uint, "max_energy_range_uj": uint}, sample)
                if sample["max_energy_range_uj"] == 0:
                    sample["errors"]["max_energy_range_uj"] = "range is zero"
            sample["available"] = not sample["errors"]
            record["packages"].append(sample)
            record["available"] |= sample["available"]
        if not record["packages"]:
            record["errors"].append("no named package powercap zones found")
    return record


def snapshot(record):
    with bracket(record):
        record["cpuidle"] = idle_snapshot(SYS / "devices/system/cpu")
        record["package_energy"] = package_energy(SYS / "class/powercap")
    if not record["cpuidle"]["complete"]:
        raise ValueError("incomplete online-CPU cpuidle snapshot")


class LatencyDevice:
    read = staticmethod(os.read)
    write = staticmethod(os.write)
    close = staticmethod(os.close)

    def open(self, mode):
        major, minor = (SYS / "class/misc/cpu_dma_latency/dev").read_text().strip().split(":")
        expected = os.makedev(uint(major), uint(minor))
        self.verify_device(DEVICE.lstat(), expected)
        fd = os.open(DEVICE, mode | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        try:
            self.verify_device(os.fstat(fd), expected)
        except BaseException:
            os.close(fd)
            raise
        return fd

    @staticmethod
    def verify_device(info, expected):
        if not stat.S_ISCHR(info.st_mode) or info.st_rdev != expected:
            raise ValueError("/dev/cpu_dma_latency is not the kernel's cpu_dma_latency device")


def read_limit(device, sample):
    with bracket(sample):
        # Linux reads the aggregate. A fresh read-only open also avoids the
        # file position left by a previous read. Its request is neutral.
        fd = device.open(os.O_RDONLY)
        try:
            raw = device.read(fd, INT32.size)
            sample["bytes_hex"] = raw.hex()
        finally:
            device.close(fd)
        if len(raw) != INT32.size:
            raise ValueError(f"short cpu_dma_latency read: got {len(raw)} bytes")
        value = sample["limit_us"] = INT32.unpack(raw)[0]
        if value < 0:
            raise ValueError(f"negative effective limit: {value} µs")
    return value


class StopRequested(Exception):
    pass


class Stops:
    def __init__(self, poller):
        self.poller = poller
        self.signal_name = None

    def on_signal(self, signum, _frame):
        if self.signal_name is None:
            self.signal_name = signal.Signals(signum).name

    def poll(self, timeout_ms):
        events = self.poller.poll(timeout_ms)
        if self.signal_name:
            return self.signal_name
        if events:
            return "disconnect"
        return None

    def check(self, dir_fd):
        reason = self.poll(0)
        if reason:
            return reason
        try:
            marker = os.stat("STOP", dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(marker.st_mode):
            raise ValueError("STOP must be a regular file")
        return "stop_file"


@contextmanager
def stop_sources():
    poller = select.poll()
    for fd in (0, 1, 2):
        # poll reports hangup/errors without reading the input or writing probes.
        poller.register(fd, 0)
    stops = Stops(poller)
    handlers = {}
    try:
        for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            handlers[sig] = signal.signal(sig, stops.on_signal)
        yield stops
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)


def wait_for_stop(stops, dir_fd, deadline, hard_deadline):
    while True:
        now = monotonic_ns()
        hard_left = min(hard_deadline - now, HARD_END - time_ns())
        if hard_left <= 0:
            return "hard_end"
        if deadline <= now:
            return "timeout"
        reason = stops.check(dir_fd)
        if reason:
            return reason
        remaining = min(hard_left, deadline - now)
        reason = stops.poll(min(POLL_MS, (remaining + 999_999) // 1_000_000))
        if reason:
            return reason


def ensure_running(stops, dir_fd):
    reason = stops.check(dir_fd)
    if reason:
        raise StopRequested(reason)


def launch_window(stops, dir_fd, hard_deadline, deadline=None):
    ensure_running(stops, dir_fd)
    now = monotonic_ns()
    wall = time_ns()
    if now >= hard_deadline or wall >= HARD_END:
        raise StopRequested("hard_end")
    if deadline is not None and now >= deadline:
        raise StopRequested("timeout")
    check_launch(wall)
    return now


def check_effective(mode, prior, effective):
    expected = min(prior, 1) if mode == "limit1" else prior
    if effective != expected:
        raise ValueError(f"{mode} expected {expected} µs, read {effective} µs")


def add_error(record, stage, exc):
    record["errors"].append({"stage": stage, "error": error_text(exc)})


def run_hold(args, dir_fd, stops, device, record, hard_deadline):
    pre = fd = None
    active = False
    stage = "before_snapshot"
    try:
        ensure_running(stops, dir_fd)
        snapshot(record["snapshots"].setdefault("before", {}))
        stage = "pre_read"
        pre = read_limit(device, record["readback"].setdefault("pre", {}))
        record["already_at_or_below_1us"] = pre <= 1

        stage = "activate"
        launch_window(stops, dir_fd, hard_deadline)
        if args.mode == "limit1":
            fd = device.open(os.O_WRONLY)
            record["request_fd"] = {"state": "open", "number": fd}
            launch_window(stops, dir_fd, hard_deadline)
            request = record["request_write"] = {"limit_us": 1}
            payload = INT32.pack(1)
            with bracket(request):
                request["bytes_written"] = device.write(fd, payload)
                if request["bytes_written"] != len(payload):
                    raise ValueError("short cpu_dma_latency write")

        stage = "effective_read"
        effective = read_limit(device, record["readback"].setdefault("effective", {}))
        check_effective(args.mode, pre, effective)
        start = launch_window(stops, dir_fd, hard_deadline)
        deadline = start + args.seconds * NS
        record["hold_start_monotonic_ns"] = start
        record["hold_deadline_monotonic_ns"] = min(deadline, hard_deadline)
        active = True
        stage = "ready"
        record["ready_monotonic_ns"] = launch_window(stops, dir_fd, hard_deadline, deadline)
        ready = {key: record[key] for key in (
            "role", "id", "mode", "seconds", "pid", "host", "nodename", "boot_id",
            "interface", "pci_bdf",
            "readback", "already_at_or_below_1us", "hold_start_monotonic_ns",
            "hold_deadline_monotonic_ns", "ready_monotonic_ns", "hard_end_realtime_ns",
        )}
        publish(dir_fd, "ready.json", ready,
                before_link=lambda: launch_window(stops, dir_fd, hard_deadline, deadline))
        record["ready_published"] = True

        stage = "wait"
        record["stop_reason"] = wait_for_stop(stops, dir_fd, deadline, hard_deadline)
    except StopRequested as exc:
        record["stop_reason"] = str(exc)
    except Exception as exc:
        record["stop_reason"] = "error"
        add_error(record, stage, exc)
    finally:
        record["cleanup_start_monotonic_ns"] = monotonic_ns()
        try:
            if pre is not None and (active or fd is not None):
                value = read_limit(device, record["readback"].setdefault("before_close", {}))
                if active:
                    check_effective(args.mode, pre, value)
        except Exception as exc:
            add_error(record, "before_close", exc)
        finally:
            if fd is not None:
                with bracket(record["request_fd"].setdefault("close", {})):
                    try:
                        device.close(fd)
                        record["request_fd"]["state"] = "closed"
                    except Exception as exc:
                        # Linux can report a close error after releasing the FD.
                        # Retrying could close an unrelated descriptor.
                        record["request_fd"]["state"] = "close_error"
                        add_error(record, "close", exc)

        if pre is not None:
            try:
                post = read_limit(device, record["readback"].setdefault("after_close", {}))
                record["restored"] = post == pre
                if post != pre:
                    raise ValueError(f"post-close limit {post} µs differs from prior {pre} µs")
            except Exception as exc:
                add_error(record, "after_close", exc)
        if "before" in record["snapshots"]:
            try:
                snapshot(record["snapshots"].setdefault("after", {}))
            except Exception as exc:
                add_error(record, "after_snapshot", exc)


def execute(args, stops, device):
    launch_mono = monotonic_ns()
    launch_wall = time_ns()
    check_launch(launch_wall)
    identity = host_identity(args.role)
    hard_deadline = launch_mono + HARD_END - launch_wall
    with new_run_directory(args.role, args.id) as dir_fd:
        record = dict(identity, role=args.role, id=args.id, mode=args.mode, seconds=args.seconds,
                      pid=os.getpid(), launch_realtime_ns=launch_wall,
                      launch_monotonic_ns=launch_mono, hard_end_realtime_ns=HARD_END,
                      request_fd={"state": "not_opened"}, snapshots={}, readback={}, errors=[],
                      ready_published=False, restored=None)
        run_hold(args, dir_fd, stops, device, record, hard_deadline)
        record["finished_monotonic_ns"] = monotonic_ns()
        record["valid"] = (record["ready_published"] and record["restored"] is True
                           and record["stop_reason"] in ("timeout", "stop_file")
                           and not record["errors"])
        publish(dir_fd, "receipt.json", record)
        return record


def main(argv=None):
    args = parse_args(argv)
    try:
        with stop_sources() as stops:
            record = execute(args, stops, LatencyDevice())
        if record["valid"]:
            return 0
        print(f"hold_qos: {record['stop_reason']}; see receipt.json for {args.role}/{args.id}",
              file=sys.stderr)
    except (OSError, ValueError, RuntimeError) as exc:
        try:
            print(f"hold_qos: {error_text(exc)}", file=sys.stderr)
        except OSError:
            pass  # The SSH output pipe may already be gone.
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
