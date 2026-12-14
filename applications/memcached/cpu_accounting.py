"""Observe and reduce schedstat for one physical Memcached acquisition.

Pass the directory containing client/group.json to observe() and reduce().
The cpu-* files in that directory are independent evidence. The sampler runs
on CPU 0 and brackets its sequential reads with server monotonic timestamps.
Call observe() with the server placement and receipts for an ordinary physical
acquisition. The scheduler receipt must include verified per-TID start ticks.
"""

import argparse
from contextlib import contextmanager
import inspect
import json
import os
from pathlib import Path, PurePosixPath
import runpy
import shlex
import subprocess
import sys
import time
from types import SimpleNamespace


# The verified allocation identity in follow-up/burst/queue_policy.py.
SERVER_BOOT = "55c9e9ad-ad82-4822-b0e4-807c6e312591"
SERVER_HOST = "node0.jahnke-329924.cis-7000-fa26-pg0.utah.cloudlab.us"
CLIENT_BOOT = "02ba7db3-2e78-4005-91de-e9711f73217c"  # group.py
CUTOFF = 1796301000  # 2026-12-03 07:30 America/New_York
LIFETIME = 130
PERIOD = 0.5
SECOND = 1_000_000_000
ROLE_CPUS = {"foreground": 4, "ias_poll": 3, "ias_control": 2}
CHECKPOINT = "cpu-checkpoint.json"
FINISH = "cpu-finish.json"
CLOCK_BEFORE = "cpu-clock-before.json"
CLOCK_AFTER = "cpu-clock-after.json"
SAMPLES = "cpu-samples.jsonl"
STDERR = "cpu-stderr.txt"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def uint(value):
    return type(value) is int and 0 <= value < (1 << 64)


def parse_stat(path, tid):
    # comm can include spaces, parentheses and newlines. The last ')' ends it.
    prefix, fields = path.read_text().rsplit(")", 1)
    require(prefix.startswith(f"{tid} ("), f"unexpected task ID in {path}")
    fields = fields.split()
    require(len(fields) >= 39 and fields[0] not in ("X", "Z"), f"dead or invalid task: {path}")
    return int(fields[19]), int(fields[38])  # /proc stat fields 22 and 41


def thread_starts(profile, process):
    expected = profile[process]
    if process == "foreground":
        return {str(expected["pid"]): expected["start_ticks"]}
    return expected["threads"]


def thread_role(process, pid, tid):
    if process == "foreground":
        return "foreground"
    return "ias_poll" if tid == pid else "ias_control"


def read_identity(proc, host, profile):
    boot = (proc / "sys/kernel/random/boot_id").read_text().strip()
    require(boot == profile["boot"] and host == profile["host"], "server boot or hostname mismatch")
    threads = {}
    for process in ("foreground", "iokernel"):
        expected = profile[process]
        pid = expected["pid"]
        directory = proc / str(pid)
        start_ticks, _ = parse_stat(directory / "stat", pid)
        check_ticks = expected["start_ticks"]
        require(check_ticks is None or check_ticks == start_ticks, f"{process} process start mismatch")
        exe_link = directory / "exe"
        exe = os.readlink(exe_link)
        require(exe == expected["exe"], f"{process} executable mismatch: {exe}")
        exe_stat = exe_link.stat()
        device = [os.major(exe_stat.st_dev), os.minor(exe_stat.st_dev)]
        mapped = {"device": device, "inode": exe_stat.st_ino}
        require(expected.get("file") is None or mapped == expected["file"],
                f"{process} executable inode does not match the service receipt")
        tasks = directory / "task"
        expected_threads = thread_starts(profile, process)
        require({path.name for path in tasks.iterdir()} == expected_threads.keys(),
                f"{process} thread membership mismatch")
        for key, expected_start in expected_threads.items():
            tid = int(key)
            role = thread_role(process, pid, tid)
            thread = tasks / key
            thread_start, policy = parse_stat(thread / "stat", tid)
            require(expected_start is None or thread_start == expected_start,
                    f"{role} TID {tid} thread incarnation mismatch")
            status = (thread / "status").read_text().splitlines()
            affinity = [line.split(":", 1)[1].strip() for line in status
                        if line.startswith("Cpus_allowed_list:")]
            cpu = ROLE_CPUS[role]
            require(affinity == [str(cpu)], f"{role} affinity must be exactly CPU {cpu}")
            require(process == "foreground" or policy == 0, f"{role} must use SCHED_OTHER")
            require(tid != pid or thread_start == start_ticks, f"{role} leader start mismatch")
            threads[key] = {"pid": pid, "process_start_ticks": start_ticks, "exe": exe,
                            "exe_device": exe_stat.st_dev, "exe_devno": device, "exe_inode": exe_stat.st_ino,
                            "tid": tid, "start_ticks": thread_start, "cpu": cpu, "policy": policy,
                            "role": role}
    return {"boot": boot, "host": host, "threads": threads}


def snapshot(proc, host, profile, seq):
    before = time.monotonic_ns()
    identity = read_identity(proc, host, profile)
    runtime = {}
    for tid, thread in identity["threads"].items():
        path = proc / str(thread["pid"]) / "task" / tid / "schedstat"
        values = list(map(int, path.read_text().split()))
        require(len(values) == 3 and all(map(uint, values)), f"invalid schedstat: {path}")
        runtime[tid] = values[0]
    require(read_identity(proc, host, profile) == identity, "identity changed during schedstat reads")
    return {"kind": "sample", "seq": seq, "before_ns": before, "after_ns": time.monotonic_ns(),
            **identity, "run_ns": runtime}


def sampler_main():
    import select
    import signal

    budget = min(LIFETIME, CUTOFF - time.time())
    require(budget > 0, "acquisition cutoff reached")
    signal.setitimer(signal.ITIMER_REAL, budget)
    require(os.geteuid() == 0 and os.sched_getaffinity(0) == {0}, "sampler needs root on CPU 0")
    profile = json.loads(sys.argv[1])
    proc = Path("/proc")
    host = os.uname().nodename
    first = None
    seq = 0
    delay = 0
    while not select.select([sys.stdin], [], [], delay)[0]:
        require(time.time() < CUTOFF, "acquisition cutoff reached")
        tick = time.monotonic()
        row = snapshot(proc, host, profile, seq)
        identity = (row["boot"], row["host"], row["threads"])
        if first is None:
            first = identity
        require(identity == first, "process or thread incarnation changed")
        print(json.dumps(row), flush=True)
        seq += 1
        delay = max(0, tick + PERIOD - time.monotonic())
    print(json.dumps({"kind": "stop", "seq": seq, "at_ns": time.monotonic_ns()}), flush=True)


def sampler_source():
    # Ship the same sampling functions exercised by the local fixture.
    functions = (require, uint, parse_stat, thread_starts, thread_role, read_identity, snapshot, sampler_main)
    constants = (f"{name} = {globals()[name]!r}" for name in
                 ("LIFETIME", "CUTOFF", "PERIOD", "ROLE_CPUS"))
    return "\n".join(["import json, os, sys, time", "from pathlib import Path", *constants,
                      *(inspect.getsource(fn) for fn in functions), "sampler_main()"])


def capacity_module():
    path = Path(__file__).resolve().parents[2] / "legacy-tools" / "burst" / "capacity_analysis.py"
    return SimpleNamespace(**runpy.run_path(str(path)))


def read_json(path, capacity):
    with path.open() as stream:
        return json.load(stream, object_pairs_hook=capacity.unique_object)


def write_json(path, data):
    with path.open("x") as stream:
        json.dump(data, stream, indent=2)
        stream.write("\n")


def integer(value, label):
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 20:
        value = int(value)
    require(uint(value) and value > 0, f"invalid {label}")
    return value


def absolute_path(value, label):
    require(isinstance(value, str) and PurePosixPath(value).is_absolute()
            and "\x00" not in value, f"{label} must be an absolute server path")
    return value


def check_group(group):
    require(group.get("vm") is False and group.get("diagnostic") is False
            and group.get("diagnostics", False) is False,
            "CPU accounting requires an ordinary physical client group")
    require(group.get("boot") == CLIENT_BOOT, "client group boot mismatch")
    require(group.get("complete") is True and "error" not in group,
            "client group did not complete cleanly")


def file_identity(mapping, path):
    if not isinstance(mapping, dict) or not {"device", "inode"}.intersection(mapping):
        return None
    dev = mapping.get("device")
    require(mapping.get("path") == path and isinstance(dev, list) and len(dev) == 2
            and all(uint(part) for part in dev) and uint(mapping.get("inode")) and mapping["inode"] > 0,
            "invalid executable mapping identity")
    return {"device": dev, "inode": mapping["inode"]}


def make_profile(receipt, scheduler, server):
    phase = receipt["phase"]
    mode = receipt.get("usr_mode")
    require(mode in ("stock", "native"), "CPU accounting requires an ordinary stock or native receipt")
    require(receipt.get("boot") == phase.get("boot") == scheduler.get("boot") == server["boot"] == SERVER_BOOT,
            "server placement, receipt, phase and scheduler boot mismatch")
    command = receipt["argv"]
    if isinstance(command, str):
        command = shlex.split(command)
    require(isinstance(command, list) and command, "verified server argv is missing")
    phase_iokernel = phase["iokernel"]
    if isinstance(phase_iokernel, dict):
        phase_iokernel = phase_iokernel["pid"]
    pid = integer(scheduler["pid"], "scheduler PID")
    require(pid == integer(phase_iokernel, "phase iokernel PID"), "phase scheduler PID mismatch")
    scheduler_start = integer(scheduler["start_ticks"], "scheduler start ticks")
    threads = {}
    for key, member in scheduler["threads"].items():
        tid = integer(key, "scheduler TID")
        require(key == str(tid), f"invalid scheduler TID key: {key}")
        role = thread_role("iokernel", pid, tid)
        require(member.get("cpus") == [ROLE_CPUS[role]], f"receipt {role} TID {tid} affinity mismatch")
        ticks = member.get("start_ticks")
        if tid == pid and ticks is None:
            ticks = scheduler_start
        threads[key] = None if ticks is None else integer(ticks, f"scheduler TID {tid} start ticks")
    require(threads.get(str(pid)) == scheduler_start and len(threads) >= 2,
            "scheduler thread receipt requires the matching leader and control helpers")
    require(all(ticks is None or ticks >= scheduler_start for ticks in threads.values()),
            "a scheduler helper start precedes the scheduler process start")
    foreground_pid = integer(receipt["pid"], "foreground PID")
    require(str(foreground_pid) not in threads, "service and IAS share a TID")
    root = absolute_path(server["root"], "server root")
    start = receipt.get("start_ticks")
    fg_path = absolute_path(command[0], "Junction runtime")
    io_path = str(PurePosixPath(root) / "baseline/lib/caladan/iokerneld")
    return {
        "boot": server["boot"],
        "host": SERVER_HOST,
        "usr_mode": mode,
        "root": root,
        "foreground": {"pid": foreground_pid,
                       "start_ticks": None if start is None else integer(start, "foreground start ticks"),
                       "exe": fg_path, "file": file_identity(receipt.get("exe"), fg_path)},
        "iokernel": {"pid": pid, "start_ticks": scheduler_start, "threads": threads,
                     "exe": io_path, "file": file_identity(phase["iokernel"], io_path)},
    }


def validate_sample(row, profile, seq):
    require(row["kind"] == "sample" and type(row["seq"]) is int and row["seq"] == seq,
            "missing or out-of-sequence sample")
    require(row["boot"] == profile["boot"] and row["host"] == profile["host"], "sample boot or hostname mismatch")
    require(uint(row["before_ns"]) and uint(row["after_ns"]) and row["before_ns"] < row["after_ns"],
            "invalid sample time bracket")
    threads, runtime = row["threads"], row["run_ns"]
    expected_tids = thread_starts(profile, "foreground").keys() | thread_starts(profile, "iokernel").keys()
    require(threads.keys() == runtime.keys() == expected_tids, "sample thread membership mismatch")
    for process in ("foreground", "iokernel"):
        expected = profile[process]
        pid, start = expected["pid"], expected["start_ticks"]
        leader = threads[str(pid)]
        for key, expected_start in thread_starts(profile, process).items():
            member = threads[key]
            tid = int(key)
            role = thread_role(process, pid, tid)
            require(all(uint(member[field]) for field in ("pid", "process_start_ticks", "exe_device", "exe_inode",
                                                          "tid", "start_ticks", "cpu", "policy")),
                    f"invalid {role} identity")
            require(member["process_start_ticks"] > 0 and member["start_ticks"] > 0
                    and member["exe_inode"] > 0, f"incomplete {role} identity")
            require(member["pid"] == pid and member["exe"] == expected["exe"], f"{role} process identity mismatch")
            dev = member["exe_devno"]
            require(type(dev) is list and len(dev) == 2 and all(uint(v) for v in dev), "invalid executable device")
            require(expected.get("file") is None or expected["file"] == {"device": dev, "inode": member["exe_inode"]},
                    f"{role} executable inode differs from receipt")
            require(member["start_ticks"] >= member["process_start_ticks"], f"{role} thread predates its process start")
            require(start is None or start == member["process_start_ticks"], f"{role} process start mismatch")
            require(member["tid"] == tid and member["role"] == role, f"{role} thread identity mismatch")
            require(expected_start is None or member["start_ticks"] == expected_start,
                    f"{role} TID {tid} thread incarnation mismatch")
            require(tid != pid or member["start_ticks"] == member["process_start_ticks"],
                    f"{role} leader start mismatch")
            require(member["cpu"] == ROLE_CPUS[role], f"{role} affinity mismatch")
            require(role == "foreground" or member["policy"] == 0, f"{role} must use SCHED_OTHER")
            require(uint(runtime[key]), f"invalid {role} runtime counter")
            for field in ("process_start_ticks", "exe_device", "exe_inode"):
                require(member[field] == leader[field], f"{process} members disagree on process identity")


def wait_first_sample(path, process, profile):
    deadline = time.monotonic() + 8
    with path.open() as stream:
        while time.monotonic() < deadline:
            require(process.poll() is None, f"sampler quit at startup, see {STDERR}")
            stream.seek(0)
            line = stream.readline(16384)
            if line.endswith("\n"):
                validate_sample(json.loads(line), profile, 0)
                return
            time.sleep(0.025)
    raise TimeoutError(f"no complete initial sampler row, see {STDERR}")


def close_sampler(process):
    premature = process.poll() is not None
    try:
        process.stdin.close()
        process.wait(timeout=5)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
    require(not premature and process.returncode == 0, f"sampler did not close cleanly, see {STDERR}")


@contextmanager
def observe(folder, receipt, scheduler, sshfn, server, clocks):
    """Wrap the ordinary physical load. sshfn must preserve stdin and stdout."""
    folder = Path(folder)
    profile = make_profile(receipt, scheduler, server)
    remote = ["sudo", "-n", "taskset", "-c", "0", "python3", "-B", "-u", "-c",
              sampler_source(), json.dumps(profile)]
    argv = sshfn(server, remote)
    folder.mkdir(parents=True, exist_ok=True)
    write_json(folder / CHECKPOINT, {"version": 2, "profile": profile, "argv": argv,
                                     "receipt": receipt, "scheduler": scheduler,
                                     "server": {key: server[key] for key in ("boot", "root")}})
    write_json(folder / CLOCK_BEFORE, clocks())
    with (folder / SAMPLES).open("xb") as raw, (folder / STDERR).open("xb") as stderr:
        process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=raw, stderr=stderr)
        try:
            wait_first_sample(folder / SAMPLES, process, profile)
            yield
        finally:
            workload_raised = sys.exc_info()[0] is not None
            errors = []
            try:
                close_sampler(process)
            except Exception as error:
                errors.append(f"sampler shutdown: {error}")
            try:
                write_json(folder / CLOCK_AFTER, clocks())
            except Exception as error:
                errors.append(f"after clocks: {error}")
            try:
                write_json(folder / FINISH, {"returncode": process.returncode,
                                            "workload_raised": workload_raised, "errors": errors})
            except Exception as error:
                errors.append(f"sampler finish record: {error}")
            if errors and not workload_raised:
                raise RuntimeError("; ".join(errors))


def checked_samples(path, profile, capacity):
    samples = []
    end = None
    with path.open() as stream:
        for line in stream:
            require(end is None and line.endswith("\n"), "extra or partial sampler record")
            row = json.loads(line, object_pairs_hook=capacity.unique_object)
            if row["kind"] == "stop":
                require(samples and type(row["seq"]) is int and row["seq"] == len(samples)
                        and uint(row["at_ns"]) and row["at_ns"] >= samples[-1]["after_ns"],
                        "invalid sampler stop record")
                end = row
                continue
            validate_sample(row, profile, len(samples))
            if samples:
                previous = samples[-1]
                require(previous["after_ns"] < row["before_ns"], "nonmonotonic sample brackets")
                require(row["threads"] == previous["threads"], "process or thread incarnation changed")
                require(all(value >= previous["run_ns"][tid] for tid, value in row["run_ns"].items()),
                        "nonmonotonic schedstat counters")
            samples.append(row)
    require(end is not None, "missing sampler stop record")
    return samples


def reduce(folder):
    """Return core-equivalents measured within the actual client 4–12 s interval."""
    folder = Path(folder)
    capacity = capacity_module()
    group = read_json(folder / "client/group.json", capacity)
    check_group(group)
    start = group["start_ns"]
    require(uint(start) and start > 0 and uint(start + 12 * SECOND), "invalid client group start_ns")
    checkpoint = read_json(folder / CHECKPOINT, capacity)
    require(checkpoint["version"] == 2 and checkpoint["argv"], "missing sampler version or command")
    profile = make_profile(checkpoint["receipt"], checkpoint["scheduler"], checkpoint["server"])
    require(checkpoint["profile"] == profile, "sampler profile disagrees with the source receipts")
    finish = read_json(folder / FINISH, capacity)
    code = finish["returncode"]
    require(type(code) is int and code == 0 and finish["workload_raised"] is False
            and finish["errors"] == [], "acquisition or sampler did not finish cleanly")
    clock = {"before": read_json(folder / CLOCK_BEFORE, capacity), "after": read_json(folder / CLOCK_AFTER, capacity)}
    phases, gap = capacity.read_clock(clock)
    server_start = capacity.map_endpoint(start + 4 * SECOND, "before", phases, gap, "measurement start")
    server_end = capacity.map_endpoint(start + 12 * SECOND, "after", phases, gap, "measurement end")
    samples = checked_samples(folder / SAMPLES, profile, capacity)
    selected = [row for row in samples if server_start[1] < row["before_ns"]
                and row["after_ns"] < server_end[0]]
    require(len(selected) >= 2, "fewer than two complete snapshots inside the measurement window")
    first, last = selected[0], selected[-1]
    shortest = last["before_ns"] - first["after_ns"]
    longest = last["after_ns"] - first["before_ns"]
    require(shortest >= 5 * SECOND, "sample coverage shorter than five seconds")
    span = (shortest + longest) / 2
    runtime = dict.fromkeys(ROLE_CPUS, 0)
    roles = {role: [] for role in ROLE_CPUS}
    for tid, member in first["threads"].items():
        role = member["role"]
        runtime[role] += last["run_ns"][tid] - first["run_ns"][tid]
        roles[role].append(member)
    runtime["total"] = sum(runtime.values())
    return {"covered_seconds": span / SECOND, "covered_seconds_bounds": [shortest / SECOND, longest / SECOND],
            "sample_count": len(selected), "validated_sample_count": len(samples),
            "server_measurement_start_ns_bounds": list(server_start),
            "server_measurement_end_ns_bounds": list(server_end),
            "first_snapshot_server_ns_bounds": [first["before_ns"], first["after_ns"]],
            "last_snapshot_server_ns_bounds": [last["before_ns"], last["after_ns"]],
            "cpu_run_ns": runtime, "cpu_fraction": {role: ns / span for role, ns in runtime.items()},
            "boot": first["boot"], "host": first["host"], "client_boot": group["boot"],
            "usr_mode": profile["usr_mode"], "roles": roles}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial_directory", type=Path)
    args = parser.parse_args()
    try:
        result = reduce(args.trial_directory)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        parser.exit(1, f"invalid CPU accounting evidence: {error}\n")
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
