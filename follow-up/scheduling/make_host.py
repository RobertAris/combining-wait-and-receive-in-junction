"""Derive the Linux scheduling supervisor from the pinned burst supervisor."""

import argparse
import hashlib
import os
import tempfile
from pathlib import Path
from textwrap import dedent


SOURCE_SHA256 = 'b6f10224b4ed07795e8b077e7c009f1b46aaef3c3c9b7315b0e5759bb8c2fdc2'


def replace_once(source, old, new):
    if source.count(old) != 1:
        raise ValueError(f'expected one source anchor for {old.splitlines()[0].strip()!r}')
    return source.replace(old, new, 1)


SCHEDULING = dedent('''\
    def scheduling(tid):
        return dict(policy=os.sched_getscheduler(tid),
                    priority=os.sched_getparam(tid).sched_priority,
                    cpus=sorted(os.sched_getaffinity(tid)))


    def target_scheduling(policy, workers):
        cpus = [4] if workers == 1 else [4, 5, 6, 7]
        if policy == 'rr':
            return dict(policy=os.SCHED_RR, priority=1, cpus=cpus)
        return dict(policy=os.SCHED_OTHER, priority=0, cpus=cpus)


    def kernel_scheduler():
        settings = {}
        for name in ('sched_rr_timeslice_ms', 'sched_rt_period_us', 'sched_rt_runtime_us'):
            try:
                settings[name] = int(read(PROC / 'sys/kernel' / name).strip())
            except (OSError, ValueError) as exc:
                raise ValueError(f'cannot read kernel scheduler setting {name}: {exc}') from exc
        return settings


    def validate_kernel_scheduler(settings, policy):
        period = settings['sched_rt_period_us']
        budget = settings['sched_rt_runtime_us']
        quantum = settings['sched_rr_timeslice_ms']
        if policy == 'rr' and not (0 < budget < period):
            raise ValueError(f'RR requires strictly bounded RT bandwidth: {budget=} {period=}')
        if period <= 0 or quantum <= 0:
            raise ValueError(f'invalid kernel scheduler settings: {period=} {quantum=}')


    def start_ticks(stat_line):
        # Field 22, after skipping the parenthesized comm (which may contain spaces or ")").
        return int(stat_line.rsplit(')', 1)[1].split()[19])


    def task_ids(task_dir):
        return sorted(int(path.name) for path in task_dir.iterdir() if path.name.isdecimal())


    def process_sample(pid, target, workers, user, policy, launch_kernel, primed):
        proc = PROC / str(pid)
        task_dir = proc / 'task'
        errors = []
        data = dict(monotonic_ns=time.monotonic_ns(), pid=pid, threads={}, thread_set=[],
                    stat=None, errors=errors, kernel_scheduler=None, kernel_error=None)
        try:
            data['kernel_scheduler'] = kernel_scheduler()
            validate_kernel_scheduler(data['kernel_scheduler'], policy)
        except ValueError as exc:
            data['kernel_error'] = str(exc)
            errors.append(str(exc))
        if data['kernel_scheduler'] != launch_kernel:
            errors.append('kernel scheduler settings differ from launch')
        try:
            supervisor = scheduling(0)
            data['supervisor_scheduling'] = supervisor
            if supervisor != dict(policy=os.SCHED_OTHER, priority=0, cpus=[0]):
                errors.append('supervisor left SCHED_OTHER priority 0 on CPU 0')
        except OSError as exc:
            errors.append(f'cannot inspect supervisor scheduling: {exc}')

        try:
            data['stat'] = read(proc / 'stat')
            tids = task_ids(task_dir)
        except OSError as exc:
            errors.append(f'cannot enumerate service threads: {exc}')
            return data
        if pid not in tids or len(tids) < workers + 1:
            errors.append('service leader and requested workers are not all visible')
        for tid in tids:
            task = task_dir / str(tid)
            record = {}
            data['threads'][str(tid)] = record
            try:
                record['stat'] = read(task / 'stat')
                record['start_ticks'] = start_ticks(record['stat'])
                data['thread_set'].append([tid, record['start_ticks']])
                record.update(scheduling(tid))
                if any(record[key] != target[key] for key in target):
                    errors.append(f'TID {tid} scheduling or affinity differs from target')
                ids = {}
                for line in read(task / 'status').splitlines():
                    name, _, values = line.partition(':')
                    if name in ('Uid', 'Gid'):
                        ids[name] = [int(value) for value in values.split()]
                record['ids'] = ids
                if ids != {'Uid': [user.pw_uid] * 4, 'Gid': [user.pw_gid] * 4}:
                    errors.append(f'TID {tid} credentials differ from jahnke')
                record['name'] = read(task / 'comm').strip()
                record['schedstat'] = read(task / 'schedstat')
                if start_ticks(read(task / 'stat')) != record['start_ticks']:
                    errors.append(f'TID {tid} changed identity during sampling')
            except (OSError, ValueError, IndexError) as exc:
                record['error'] = str(exc)
                errors.append(f'cannot inspect TID {tid}: {exc}')
        try:
            if task_ids(task_dir) != tids:
                errors.append('service thread set changed during sampling')
        except OSError as exc:
            errors.append(f'cannot re-enumerate service threads: {exc}')
        if primed is not None and data['thread_set'] != primed:
            errors.append('service thread set differs from admission')
        return data


    ''')


MONITOR = '''\
            previous = None
            while not child_exited(child):
                now = time.monotonic()
                if now >= deadline or time.time() >= STOP_AT - 5:
                    reason = 'watchdog'
                    break
                requested = stop[0] or (folder / 'STOP').exists()
                if requested:
                    reason = 'requested'
                    if verified is None:
                        break
                if now >= next_ticks or requested:
                    mapped = None
                    if verified is None:
                        try:
                            maps = read(proc / 'maps')
                            latest = dict(pid=child.pid, maps=maps)
                            exe = check_exe(proc, exe_path, exe_sha)
                            latest['exe'] = exe
                            mapped = verify_maps(proc, maps, exe, elf_sha, libevent_sha, stack=a.stack)
                            ranges = {entry['range'] for entry in mapped.values()}
                            rows = {line for line in maps.splitlines()
                                    if line.partition(' ')[0] in ranges}
                        except (OSError, ValueError) as exc:
                            error = str(exc)

                    primed = None if verified is None else verified['primed_thread_set']
                    data = process_sample(child.pid, target, a.threads, user, a.foreground_policy,
                                          settings, primed)
                    data['stage'] = 'stop' if requested else 'priming' if primed is None else 'running'
                    if mapped is None and primed is None:
                        data['mapping_error'] = error
                    samples.write(json.dumps(data) + '\\n')
                    samples.flush()
                    if primed is not None and data['errors']:
                        degraded_samples += 1
                    if a.foreground_policy == 'rr' and data['kernel_error'] is not None:
                        reason = 'rt_guard'
                        error = data['kernel_error']
                        break

                    if verified is None:
                        try:
                            if data['errors']:
                                raise ValueError('; '.join(data['errors']))
                            if mapped is None:
                                raise ValueError(error)
                            if (not rows <= set(read(proc / 'maps').splitlines())
                                    or os.readlink(proc / 'exe') != exe['path'] or child_exited(child)):
                                raise ValueError('service changed during mapping verification')
                            if (stop[0] or (folder / 'STOP').exists() or time.monotonic() >= ready_by
                                    or time.time() >= STOP_AT - 5):
                                raise ValueError('service stopped or verification window elapsed')
                        except (OSError, ValueError) as exc:
                            previous = None
                            error = str(exc)
                        else:
                            if previous is not None and previous['thread_set'] == data['thread_set']:
                                latest.update(data, sched=observe(proc / 'sched'))
                                dump(folder / 'process-maps.json', latest)
                                ready = {**context, 'pid': child.pid, 'exe': exe, 'mapped': mapped,
                                         'kernel_scheduler': data['kernel_scheduler'],
                                         'supervisor_scheduling': data['supervisor_scheduling'],
                                         'primed_thread_set': data['thread_set'],
                                         'priming_monotonic_ns': [previous['monotonic_ns'],
                                                                  data['monotonic_ns']],
                                         'verified_wall_ns': time.time_ns()}
                                dump(folder / 'verified-server.json', ready)
                                verified = ready
                                error = None
                            else:
                                previous = data
                                error = 'waiting for a second matching service thread sample'
                    next_ticks = time.monotonic() + (.1 if verified is None else 1)
                if requested:
                    # The final sample and flush can run past either cutoff.
                    if time.monotonic() >= deadline or time.time() >= STOP_AT - 5:
                        reason = 'watchdog'
                    break
                if verified is None and time.monotonic() >= ready_by:
                    reason = 'unverified_service'
                    break
                time.sleep(.1)
'''


def derive(original):
    actual = hashlib.sha256(original).hexdigest()
    if actual != SOURCE_SHA256:
        raise ValueError(f'stale supervisor source: expected {SOURCE_SHA256}, got {actual}')
    source = original.decode('utf-8')
    source = replace_once(source, 'import argparse\n',
                          f'# Derived by make_host.py from burst/host_service.py SHA-256 {actual}.\n'
                          'import argparse\n')
    start = source.index('def process(pid, maps):\n')
    end = source.index('def child_exited(child):\n', start)
    source = source[:start] + SCHEDULING + source[end:]
    source = replace_once(source, "    p.add_argument('stack', choices=['linux', 'junction'])",
                          "    p.add_argument('stack', choices=['linux'])\n"
                          "    p.add_argument('--foreground-policy', choices=['other', 'rr'], required=True)")
    source = replace_once(source, '    a = p.parse_args()\n', '    a = p.parse_args()\n'
                          "    if sys.platform != 'linux':\n"
                          "        p.error('the scheduling supervisor requires Linux')\n")
    source = replace_once(source, "a.cpu in (4, 5) and (a.threads == 1 or a.stack == 'linux')", 'a.cpu == 4')
    source = replace_once(source, '    context = dict(stack=a.stack',
                          '    degraded_samples = 0\n'
                          '    target = target_scheduling(a.foreground_policy, a.threads)\n'
                          '    context = dict(stack=a.stack')
    source = replace_once(source, 'boot=BOOT, launch_token=a.launch_token)',
                          'boot=BOOT, launch_token=a.launch_token,\n'
                          f'                   source_sha256={actual!r},\n'
                          '                   foreground_policy=a.foreground_policy, target_scheduling=target)')
    source = replace_once(source, "        manifest_path = base / 'software.json'",
                          '        os.sched_setaffinity(0, {0})\n'
                          '        supervisor = scheduling(0)\n'
                          '        if supervisor != dict(policy=os.SCHED_OTHER, priority=0, cpus=[0]):\n'
                          "            raise ValueError('supervisor requires SCHED_OTHER priority 0 on CPU 0')\n"
                          "        manifest_path = base / 'software.json'")
    source = replace_once(source, "exe_path = ROOT / RUNTIME if a.stack == 'junction' else elf", 'exe_path = elf')
    source = replace_once(source, "        user = pwd.getpwnam('jahnke')\n",
                          "        user = pwd.getpwnam('jahnke')\n"
                          '        if user.pw_uid <= 0 or user.pw_gid <= 0:\n'
                          "            raise ValueError('jahnke requires an unprivileged uid and gid')\n")
    start = source.index("        tree = ROOT / 'baseline'\n")
    end = source.index("        dump(folder / 'before.json'", start)
    source = source[:start] + '''\
        cpus = ','.join(str(cpu) for cpu in target['cpus'])
        chrt = ['chrt', '-r', '1'] if a.foreground_policy == 'rr' else ['chrt', '-o', '0']
        cmd = ['taskset', '-c', cpus, *chrt,
               'setpriv', '--reuid', str(user.pw_uid), '--regid', str(user.pw_gid),
               '--init-groups', '--no-new-privs', 'env', 'LD_LIBRARY_PATH=' + private_lib, *args]
''' + source[end:]
    source = replace_once(source, '        context.update(argv=cmd,',
                          '        settings = kernel_scheduler()\n'
                          '        context.update(kernel_scheduler=settings, supervisor_scheduling=supervisor,\n'
                          '                       argv=cmd,')
    source = replace_once(source, "runtime_sha256=exe_sha if a.stack == 'junction' else None)",
                          'runtime_sha256=None)')
    source = replace_once(source, '\n        if stop[0] or (folder / \'STOP\').exists():\n',
                          '\n        validate_kernel_scheduler(settings, a.foreground_policy)\n'
                          '        if stop[0] or (folder / \'STOP\').exists():\n')
    start = source.index('            while not child_exited(child):\n')
    end = source.index('    except BaseException as exc:\n', start)
    source = source[:start] + MONITOR + source[end:]
    source = replace_once(source, 'maps_observed=latest is not None, verified=verified is not None))',
                          'maps_observed=latest is not None, verified=verified is not None,\n'
                          '                                        scheduling_degraded=degraded_samples > 0,\n'
                          '                                        degraded_samples=degraded_samples))')
    compile(source, '<derived supervisor>', 'exec')
    return source.encode('utf-8')


def generate(source, destination):
    derived = derive(source.read_bytes())
    # Publish only a complete file. link() fails atomically if the name exists.
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as pending:
        try:
            pending.write(derived)
            pending.close()
            os.link(pending.name, destination)
        finally:
            Path(pending.name).unlink()


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('source', type=Path, metavar='SOURCE.py')
    p.add_argument('destination', type=Path, metavar='NEW.py')
    a = p.parse_args(argv)
    try:
        generate(a.source, a.destination)
    except (OSError, ValueError) as exc:
        p.error(str(exc))


if __name__ == '__main__':
    main()
