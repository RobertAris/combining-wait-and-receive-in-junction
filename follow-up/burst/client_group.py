"""Run disjoint Memcached clients from one absolute client monotonic epoch."""
import argparse
import datetime
import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BASE = Path('/users/jahnke/junction-dec02-stretch-329924/client/followup')
BOOT_FILE = Path('/proc/sys/kernel/random/boot_id')
BOOT = '02ba7db3-2e78-4005-91de-e9711f73217c'
IP = '10.10.1.1'
LAUNCH_AT = datetime.datetime.fromisoformat('2026-12-03T07:15:00-05:00').timestamp()
STOP_AT = datetime.datetime.fromisoformat('2026-12-03T07:30:00-05:00').timestamp()
KILL_GRACE = 2


def regular(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError(f'expected a regular file: {path}')
    return os.fdopen(fd, 'rb')


def sha(path):
    with regular(path) as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def save(dest, receipt):
    with tempfile.NamedTemporaryFile(mode='w', dir=dest, delete=False) as f:
        pending = Path(f.name)
        try:
            json.dump(receipt, f, indent=2)
            f.write('\n')
            f.close()
            pending.replace(dest / 'client-group.json')
        finally:
            pending.unlink(missing_ok=True)


def remaining(deadline):
    return min(deadline - time.monotonic(), STOP_AT - time.time())


def watchdog_exited(child):
    return os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def signal_groups(children, sig):
    for child in children:
        try:
            os.killpg(child.pid, sig)
        except ProcessLookupError:
            pass
        except PermissionError:
            # macOS can return EPERM for a group containing only its zombie leader.
            if sys.platform != 'darwin' or not watchdog_exited(child):
                raise


def cleanup(children):
    active = any(not watchdog_exited(child) for child in children)
    signal_groups(children, signal.SIGTERM)
    if active:
        grace = time.monotonic() + KILL_GRACE
        while remaining(grace) > 0:
            time.sleep(min(.05, max(0, remaining(grace))))
    # An exited watchdog can leave a worker in its group. Keep all leader
    # PIDs reserved until the last group signal has been sent.
    signal_groups(children, signal.SIGKILL)
    reap_by = time.monotonic() + 1
    for child in children:
        try:
            child.wait(timeout=max(0, remaining(reap_by)))
        except subprocess.TimeoutExpired:
            pass


def run_group(manifest, dest):
    with regular(BOOT_FILE) as f:
        boot = f.read().decode().strip()
    if boot != BOOT:
        raise ValueError(f'wrong client boot: {boot}')
    with regular(manifest) as f:
        cfg = json.load(f)
    items = cfg['items']
    seconds = cfg['timeout']
    if not (cfg['ip'] == IP and type(seconds) in (int, float) and 10 <= seconds <= 240
            and 1 <= len(items) <= 4
            and len({x['cpu'] for x in items}) == len(items)
            and len({x['port'] for x in items}) == len(items)):
        raise ValueError('invalid client group address, duration or placement')
    if not dest.is_absolute() or not dest.resolve().is_relative_to(BASE / 'runs'):
        raise ValueError('unexpected client output path')

    binary_digest = sha(BASE / 'mc_coordinated')
    for item in items:
        schedule = Path(item['schedule'])
        if not (schedule.resolve().is_relative_to(BASE / 'schedules')
                and sha(schedule) == item['schedule_sha256']
                and type(item['cpu']) is int and item['cpu'] in (8, 9, 10, 11)
                and type(item['port']) is int and 42000 <= item['port'] <= 47999):
            raise ValueError(f'invalid client item: {item}')
    if time.time() >= LAUNCH_AT or time.time() + seconds + KILL_GRACE >= STOP_AT:
        raise ValueError('outside authorized launch window')

    stopped = []
    handlers = {sig: signal.signal(sig, lambda signum, _: stopped.append(signum))
                for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
    children = []
    reason = 'launch_failure'
    error = None
    try:
        if stopped:
            return 1
        dest.mkdir(mode=0o700, parents=True, exist_ok=False)
        deadline = time.monotonic() + seconds
        origin = time.monotonic_ns() + 2_000_000_000
        receipt = dict(boot=boot, origin_ns=origin, items=items, sha256=binary_digest,
                       start_wall_ns=time.time_ns())
        try:
            save(dest, receipt)
            env = {**os.environ, 'MC_COMMON_EPOCH_NS': str(origin)}
            for i, item in enumerate(items):
                budget = min(remaining(deadline), STOP_AT - time.time() - KILL_GRACE)
                if stopped or budget <= 0 or time.time() >= LAUNCH_AT:
                    reason = 'signal' if stopped else 'watchdog'
                    break
                cmd = ['timeout', '-k', f'{KILL_GRACE}s', f'{budget:.6f}s',
                       'taskset', '-c', str(item['cpu']), str(BASE / 'mc_coordinated'),
                       IP, str(item['port']), item['schedule'], str(dest / f'{i}.csv')]
                with (dest / f'{i}.log').open('x') as log:
                    # Register the group before acting on a signal seen during Popen.
                    children.append(subprocess.Popen(cmd, env=env, stdout=log,
                                                     stderr=subprocess.STDOUT,
                                                     start_new_session=True))
            else:
                while not stopped and remaining(deadline) > 0:
                    if all(watchdog_exited(child) for child in children):
                        reason = 'child_exit'
                        break
                    time.sleep(min(.05, max(0, remaining(deadline))))
                else:
                    reason = 'signal' if stopped else 'watchdog'
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            error = str(exc)
            raise
        finally:
            cleanup(children)
            exits = [child.returncode for child in children]
            if reason == 'child_exit' and all(code == 0 for code in exits):
                reason = 'completed'
            receipt.update(exits=exits + [None] * (len(items) - len(exits)),
                           started_children=len(children), reason=reason,
                           signal=stopped[0] if stopped else None, error=error,
                           end_wall_ns=time.time_ns())
            save(dest, receipt)
    finally:
        for sig, previous in handlers.items():
            signal.signal(sig, previous)
    return 0 if reason == 'completed' and not stopped else 1


def main():
    p = argparse.ArgumentParser()
    p.add_argument('manifest', type=Path)
    p.add_argument('dest', type=Path)
    a = p.parse_args()
    raise SystemExit(run_group(a.manifest, a.dest))


if __name__ == '__main__':
    main()
