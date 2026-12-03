"""Derive the three stock IAS SMT supervisors from the approved UTF-8 sources."""

import hashlib
from collections.abc import Mapping


_APPROVED = {
    'start_hw.py': 'eb251211b986c6b5144300f43e642a66800864a872c40e27f579b5a31d716c05',
    'host_hw50.py': '40301d52596246d1f3a05a12ecdf9e16b792a8b7547a101bc954fcd2d40b7945',
    'guest_file_hw_1.py': '59568276a5dfed07861c4ad94f68eadec6b4c503386e8bc5b7f606105946878b',
}


def _replace(source, old, new, *, count=1):
    if source.count(old) != count:
        raise ValueError(f'expected {count} occurrences of template anchor {old!r}')
    return source.replace(old, new)


# Inline the shared checks so each generated supervisor can be staged on its
# existing entry point. The worker still uses its original pinned host helper.
_SCHEDULER = r'''
SMT_ROOT = Path('/users/jahnke/junction-dec02-stretch-329924/server')
SMT_BOOT = '55c9e9ad-ad82-4822-b0e4-807c6e312591'
STOCK_IO = SMT_ROOT / 'baseline/lib/caladan/iokerneld'
STOCK_ARGS = ('ias', 'nobw', 'noht', 'noidlefastwake', 'numanode', '-1',
              '2,3,4,18', 'nicpci', '0000:41:00.0')


def smt_require(condition, message):
    if not condition:
        raise ValueError(message)


def task_identity(stat_text, tid, *, with_cpu=True):
    # /proc stat field 2 can contain spaces and closing parentheses.
    pid, opening, tail = stat_text.partition(' (')
    command, closing, fields = tail.rpartition(') ')
    fields = fields.split()
    smt_require(opening and closing and pid == tid and len(fields) >= 37,
                f'invalid proc stat for task {tid}')
    info = dict(comm=command, state=fields[0], start_ticks=int(fields[19]))
    if with_cpu:
        info['cpu'] = int(fields[36])
    return info


def stock_scheduler(proc):
    def check_command():
        smt_require(os.readlink(proc / 'exe') == str(STOCK_IO), 'wrong live stock scheduler executable')
        expected = [str(STOCK_IO), *STOCK_ARGS]
        actual = (proc / 'cmdline').read_bytes()
        smt_require(actual == os.fsencode('\0'.join(expected) + '\0'),
                    'wrong live stock scheduler argv')
        environ = (proc / 'environ').read_bytes().split(b'\0')
        smt_require(not any(var.partition(b'=')[0] == b'CALADAN_SHARE_CONTROL' for var in environ),
                    'live stock scheduler has CALADAN_SHARE_CONTROL')
        return expected

    def tasks():
        return sorted((proc / 'task').iterdir())

    argv = check_command()
    paths = tasks()
    threads = {}
    for path in paths:
        info = task_identity((path / 'stat').read_text(), path.name)
        cpus = sorted(os.sched_getaffinity(int(path.name)))
        expected = [3] if path.name == proc.name else [2]
        smt_require(cpus == expected and info['state'] not in ('Z', 'X', 'x'),
                    f'wrong live IAS thread affinity or state: {path.name}, {cpus}, {info}')
        threads[path.name] = dict(**info, cpus=cpus)
    smt_require(proc.name in threads and len(threads) >= 2
                and threads[proc.name]['cpu'] == 3, 'missing IAS poller on 3 or helpers on 2')
    smt_require(tasks() == paths, 'IAS scheduler thread list changed during admission')
    for path in paths:
        after = task_identity((path / 'stat').read_text(), path.name)
        smt_require(after['start_ticks'] == threads[path.name]['start_ticks']
                    and after['state'] not in ('Z', 'X', 'x')
                    and (path.name != proc.name or after['cpu'] == 3)
                    and sorted(os.sched_getaffinity(int(path.name))) == threads[path.name]['cpus'],
                    f'IAS scheduler thread changed during admission: {path.name}')
    smt_require(tasks() == paths, 'IAS scheduler thread list changed during admission')
    check_command()
    smt_require(task_identity((proc / 'stat').read_text(), proc.name)['start_ticks']
                == threads[proc.name]['start_ticks'], 'IAS scheduler changed during admission')
    return dict(argv=argv, threads=threads, start_ticks=threads[proc.name]['start_ticks'],
                app_cpus=[4, 18], share_control_present=False)

'''

_TOPOLOGY = r'''
def cpu_set(value):
    cpus = set()
    for field in value.split(','):
        match = re.fullmatch(r'([0-9]+)(?:-([0-9]+))?', field)
        smt_require(match is not None, f'invalid Linux CPU list: {value!r}')
        first = int(match[1])
        last = int(match[2] or match[1])
        smt_require(first <= last < 8192, f'invalid Linux CPU range: {field}')
        cpus.update(range(first, last + 1))
    return cpus


def check_topology(placement, boot_id, cpu_root=Path('/sys/devices/system/cpu')):
    smt_require(boot_id == placement['boot'] == SMT_BOOT
                and Path(placement['root']) == SMT_ROOT, 'wrong SMT server or boot')
    smt_require(placement['cpus'] == [2, 3, 4] and all(type(cpu) is int for cpu in placement['cpus']),
                'wrong original server CPU allocation')
    smt_require(placement['bdf'] == STOCK_ARGS[-1], 'wrong stock scheduler PCI device')
    online = (cpu_root / 'online').read_text().strip()
    smt_require({2, 3, 4, 18} <= cpu_set(online), 'an SMT allocation CPU is offline')
    rows = {}
    physical = set()
    for pair in ((2, 18), (3, 19), (4, 20)):
        ids = set()
        for cpu in pair:
            topology = cpu_root / f'cpu{cpu}' / 'topology'
            siblings = (topology / 'thread_siblings_list').read_text().strip()
            smt_require(cpu_set(siblings) == set(pair), f'wrong sibling set for CPU {cpu}: {siblings}')
            package = int((topology / 'physical_package_id').read_text())
            core = int((topology / 'core_id').read_text())
            smt_require(package >= 0 and core >= 0, f'invalid physical core IDs for CPU {cpu}')
            ids.add((package, core))
            rows[cpu] = dict(thread_siblings_list=siblings, physical_package_id=package, core_id=core)
        smt_require(len(ids) == 1 and not ids & physical,
                    f'wrong physical core IDs for sibling pair {pair}: {ids}')
        physical.update(ids)
    return dict(boot=boot_id, original_cpus=placement['cpus'], ias_cpus=[2, 3, 4, 18],
                online=online, topology=rows)


def stock_file_digest(exe, expected):
    smt_require(exe.resolve(strict=True) == STOCK_IO, 'wrong staged stock scheduler path')
    smt_require(isinstance(expected, str) and re.fullmatch(r'[0-9a-f]{64}', expected),
                'missing staged stock scheduler SHA-256')
    with exe.open('rb') as stream:
        info = os.fstat(stream.fileno())
        actual = hashlib.file_digest(stream, 'sha256').hexdigest()
        after = os.fstat(stream.fileno())
    smt_require(actual == expected and (info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                == (after.st_size, after.st_mtime_ns, after.st_ctime_ns),
                'stock scheduler binary differs from staged pin')
    return info

'''

_PLACEMENT = r'''
def read_migration_counters(tasks, rows):
    for task in tasks:
        record = rows[task.name]
        try:
            sched = (task / 'sched').read_text()
        except OSError as exc:
            record['migration_read_error'] = str(exc)
            raise
        raw = [line for line in sched.splitlines()
               if re.match(r'^[ \t]*se\.nr_migrations(?:[ \t:]|$)', line)]
        record['migration_raw'] = raw
        match = (re.fullmatch(r'[ \t]*se\.nr_migrations[ \t]*:[ \t]*([0-9]+)[ \t]*', raw[0])
                 if len(raw) == 1 else None)
        smt_require(match is not None, f'missing or malformed guest migration counter: {task.name}')
        record['migrations'] = int(match[1])


def placement_snapshot(proc, rows, *, opening, policy=False):
    """Populate evidence as it is read, including partial observations on error."""
    task_dir = proc / 'task'
    tasks = sorted(task_dir.iterdir())
    for task in tasks:
        rows[task.name] = {}

    def record_counter_identities():
        for task in tasks:
            info = task_identity((task / 'stat').read_text(), task.name, with_cpu=False)
            rows[task.name]['counter_start_ticks'] = info['start_ticks']

    # Bind each counter to the observed task, and bracket every CPU observation
    # with counter reads even when the guest has multiple Linux threads.
    if opening:
        record_counter_identities()
        read_migration_counters(tasks, rows)
    for task in tasks:
        record = rows[task.name]
        record.update(task_identity((task / 'stat').read_text(), task.name))
        record['cpus'] = sorted(os.sched_getaffinity(int(task.name)))
        if policy:
            record['policy'] = os.sched_getscheduler(int(task.name))
    if not opening:
        read_migration_counters(tasks, rows)
        record_counter_identities()
    smt_require({task.name for task in task_dir.iterdir()} == set(rows),
                'guest task list changed during CPU observation')
    for tid, record in rows.items():
        smt_require(record['counter_start_ticks'] == record['start_ticks'],
                    f'guest task identity changed during counter observation: {tid}')


def check_placement(proc, before, after, *, policy=False):
    smt_require(proc.name in before and before.keys() == after.keys(),
                'guest task list changed during CPU sample')
    cpu = before[proc.name]['cpu']
    smt_require(cpu in (4, 18), f'registered guest last CPU is outside 4 or 18: {cpu}')
    for tid in before:
        first, last = before[tid], after[tid]
        smt_require(first['start_ticks'] == last['start_ticks'], f'guest task identity changed: {tid}')
        for record in (first, last):
            smt_require(record['state'] not in ('Z', 'X', 'x') and record['cpus'] == [cpu]
                        and record['cpu'] == cpu, f'guest placement changed or is invalid: {tid}, {record}')
            if policy:
                smt_require(record['policy'] == os.SCHED_OTHER,
                            f'wrong guest scheduling policy: {tid}, {record}')
    return cpu


def stable_placement(proc, before, after, *, policy=False):
    cpu = check_placement(proc, before, after, policy=policy)
    for tid in before:
        first, last = before[tid].get('migrations'), after[tid].get('migrations')
        smt_require(first is not None and last is not None, f'missing guest migration counter: {tid}')
        smt_require(first == last, f'guest task migrated inside sample or its counter reset: {tid}')
    return cpu

'''

_REGISTRATION = r'''
def stock_registration(log, port, address, guaranteed, *, final=False):
    """Parse only complete, uniquely ordered startup records from this launch."""
    # Runtime records carry a CPU/level prefix, optionally preceded by a timestamp.
    timestamp = rb'[ \t]*(?:(?:\[[ \t]*[0-9]+\.[0-9]+[ \t]*\]|[0-9]+\.[0-9]+)[ \t]+)?'
    counts = (guaranteed, 1 - guaranteed)
    markers = {
        'provisioned': (rb'cfg: provisioned',
                        rb'cfg: provisioned 1 cores \(%d guaranteed, %d burstable, 0 spinning\)' % counts),
        'address': (rb'\baddr:[ \t]+[0-9]+(?:\.[0-9]+){3}',
                    rb'addr:[ \t]+' + re.escape(address.encode())),
    }
    if not guaranteed:
        markers['priority'] = (rb'cfg: task is', rb'cfg: task is best effort \(BE\)')
    markers['control'] = (rb'\bcontrol[ \t]+server\b', timestamp +
                          rb'CPU (?:04|18)\| <5> started control server on port %d' % port)
    records = {}
    lines = log.split(b'\n')
    for line in lines[:-1]:
        for key, (hint, pattern) in markers.items():
            if not re.search(hint, line, flags=re.IGNORECASE):
                continue
            # Config diagnostics retain the original suffix recognition. A
            # control success must match the entire runtime log record.
            match = re.fullmatch if key == 'control' else re.search
            smt_require(match(pattern + rb'[ \t\r]*$', line) is not None,
                        f'invalid {key} registration record: {line!r}')
            smt_require(key not in records, f'duplicate {key} registration record: {line!r}')
            smt_require(key != 'control' or len(records) == len(markers) - 1,
                        f'control server record precedes runtime registration: {line!r}')
            records[key] = line.decode('ascii')
    if final:
        smt_require(not any(re.search(hint, lines[-1], flags=re.IGNORECASE)
                            for hint, _ in markers.values()), 'unterminated registration record')
    return records

'''


def _starter(source):
    source = _replace(source, 'def read(path):', _SCHEDULER + _TOPOLOGY + '\ndef read(path):')
    source = _replace(source, '\nverify_link()\n', '''
topology = check_topology(h, boot)
log_json('smt-topology', topology)
verify_link()
''')
    source = _replace(source, "        cpus=h['cpus']", "        cpus=topology['ias_cpus']")
    source = _replace(source, "        exe=lib/'iokerneld'", '''        exe=lib/'iokerneld'
        manifest=json.loads((root/'followup/software.json').read_text())
        digest=manifest[str(STOCK_IO)]
        staged=stock_file_digest(exe,digest)''')
    source = _replace(source, "             'ias','nobw','noht','noidlefastwake','numanode','-1',','.join(map(str,cpus)),'nicpci',h['bdf']]",
                      "             *STOCK_ARGS]")
    source = _replace(source, "            assert (proc/'exe').resolve(strict=True)==exe", '''            scheduler=stock_scheduler(proc)
            live=stock_file_digest(proc/'exe',digest)
            smt_require(os.path.samestat(live,staged), 'live stock scheduler inode differs from staged inode')''')
    return _replace(source, '''            threads={t.name:dict(comm=read(t/'comm'),cpus=sorted(os.sched_getaffinity(int(t.name)))) for t in (proc/'task').iterdir()}
            receipt=dict(pid=pid,boot=boot,start_ticks=read(proc/'stat').split()[21],log=str(out),maps=maps,threads=threads,argv=cmd)''',
                    '''            receipt=dict(pid=pid,boot=boot,start_ticks=str(scheduler['start_ticks']),log=str(out),
                         maps=maps,threads=scheduler['threads'],argv=cmd,scheduler_argv=scheduler['argv'],
                         share_control_present=scheduler['share_control_present'],
                         scheduler_sha256=digest,topology=topology)''')


_FOREGROUND_SAMPLE = r'''
def foreground_sample(child, maps, registered, samples):
    proc = PROC / str(child.pid)
    data = dict(monotonic_ns=time.monotonic_ns(), pid=child.pid,
                placement_phase='registered' if registered else 'pre_registration')
    try:
        if registered:
            placement_snapshot(proc, data.setdefault('placement_before', {}), opening=True)
        data.update(process(child.pid, maps))
        if registered:
            placement_snapshot(proc, data.setdefault('placement_after', {}), opening=False)
            before, after = data['placement_before'], data['placement_after']
            cpu = stable_placement(proc, before, after)
            # The ordinary task sample is taken between the two observations.
            ordinary = {tid: dict(**task_identity(row['stat'], tid), cpus=row['cpus'])
                        for tid, row in data['threads'].items()}
            smt_require(check_placement(proc, before, ordinary) == cpu,
                        'foreground placement changed inside the ordinary task sample')
            expected_tasks = {str(child.pid)}
            smt_require(before.keys() == after.keys() == ordinary.keys() == expected_tasks,
                        f'registered foreground task set must contain only runtime PID {child.pid}')
            data['app_cpu'] = cpu
        return data
    except (OSError, ValueError) as exc:
        data['placement_error'] = str(exc)
        raise
    finally:
        samples.write(json.dumps({key: value for key, value in data.items()
                                  if key not in ('maps', 'sched')}) + '\n')
        samples.flush()


def foreground_registration(path, *, final=False):
    with regular(path) as stream:
        records = stock_registration(stream.read(), 42, IP, guaranteed=1, final=final)
    return records if 'control' in records else None

'''


def _foreground(source):
    source = _replace(source, "IOKERNEL = 'baseline/lib/caladan/iokerneld'\n",
                      "IOKERNEL = 'baseline/lib/caladan/iokerneld'\n" + _SCHEDULER + _PLACEMENT + _REGISTRATION)
    source = _replace(source, "    if os.geteuid() != 0 or read(PROC / 'sys/kernel/random/boot_id').strip() != BOOT:\n        p.error('wrong server boot or supervisor uid')",
                      "    if os.geteuid() != 0 or read(PROC / 'sys/kernel/random/boot_id').strip() != BOOT:\n        p.error('wrong server boot or supervisor uid')\n    if os.sched_getaffinity(0) != {0}:\n        p.error('the supervisor requires exactly CPU 0')")
    source = _replace(source, 'foreground-hw50.config', 'foreground-smt.config', count=2)
    source = _replace(source, '''        exe_path = ROOT / RUNTIME if a.stack == 'junction' else elf
''', '''        exe_path = ROOT / RUNTIME if a.stack == 'junction' else elf
        smt_require(exe_path == SMT_ROOT / RUNTIME and exe_path.resolve(strict=True) == exe_path,
                    'wrong stock Junction runtime path')
''')
    source = _replace(source, "        assert a.stack == 'junction' and config_path.read_text() == ",
                      "        smt_require(a.stack == 'junction', 'the SMT foreground requires Junction')\n        expected_config = ")
    source = _replace(source, '''        assert a.cpu == 4 and a.threads == 1 and a.control_port == 42
        sched_pid = phase['iokernel']['pid']
        actual = (PROC/str(sched_pid)/'cmdline').read_bytes().rstrip(b'\\0').split(b'\\0')
        expected = ['/users/jahnke/junction-dec02-stretch-329924/server/baseline/lib/caladan/iokerneld', 'ias', 'nobw', 'noht', 'noidlefastwake', 'numanode', '-1', '2,3,4', 'nicpci', '0000:41:00.0']
        assert actual == [os.fsencode(word) for word in expected]
''', '''        smt_require(config_path.read_bytes() == expected_config.encode('ascii'),
                    'foreground-smt.config differs from approved hw50 bytes')
        smt_require(a.cpu == 4 and a.threads == 1 and a.control_port == 42,
                    'wrong foreground launch parameters')
        scheduler_proc = PROC / str(phase['iokernel']['pid'])
        smt_require(phase['iokernel']['path'] == str(STOCK_IO), 'wrong staged stock scheduler path')
        sched = stock_scheduler(scheduler_proc)
        live = check_exe(scheduler_proc, STOCK_IO, phase['iokernel']['sha256'], workspace=ROOT.resolve())
        smt_require(all(live[key] == phase['iokernel'][key] for key in live),
                    'live stock scheduler identity changed')
''')
    # Reuse the exact config text in the launch receipt.
    context = next(line for line in source.splitlines() if 'context.update(foreground_config=' in line)
    source = _replace(source, context,
                      '''        context.update(foreground_config=str(config_path), config_text=expected_config,
                       scheduler_argv=sched['argv'], scheduler=sched)''')
    source = _replace(source, 'def child_exited(child):', _FOREGROUND_SAMPLE + '\ndef child_exited(child):')
    source = _replace(source, "        with (folder / 'service.log').open('x') as log, (folder / 'task-samples.jsonl').open('x') as samples:",
                      "        log_path = folder / 'service.log'\n        with log_path.open('x') as log, (folder / 'task-samples.jsonl').open('x') as samples:")
    source = _replace(source, '''                if now >= next_ticks:
                    if verified is None:
''', '''                if now >= next_ticks:
                    registered = foreground_registration(log_path)
                    smt_require(verified is None or registered == verified['registration'],
                                'foreground registration changed during service')
                    sampled = False
                    if verified is None and registered:
''')
    source = _replace(source, '''                            try:
                                latest.update(process(child.pid, maps))
                            except OSError:
                                pass  # The full maps and executable identity remain available.
                            if (stop[0] or (folder / 'STOP').exists() or time.monotonic() >= ready_by
''', '''                        except (OSError, ValueError) as exc:
                            error = str(exc)
                        else:
                            latest.update(foreground_sample(child, maps, registered, samples))
                            sampled = True
                            if (stop[0] or (folder / 'STOP').exists() or time.monotonic() >= ready_by
''')
    source = _replace(source, '''                                     'verified_wall_ns': time.time_ns()}''',
                      '''                                     'verified_wall_ns': time.time_ns(),
                                     'registration': registered, 'app_cpu': latest['app_cpu']}''')
    source = _replace(source, '''                                    or time.time() >= STOP_AT - 5):
                                raise ValueError('service stopped or verification window elapsed')''',
                      '''                                    or time.time() >= STOP_AT - 5 or child_exited(child)):
                                raise ValueError('service stopped or verification window elapsed')''')
    source = _replace(source, '''                        except (OSError, ValueError) as exc:
                            error = str(exc)
                    try:
                        data = process(child.pid, '')
                        data.pop('maps')
                        data.pop('sched')
                        samples.write(json.dumps(data) + '\\n')
                        samples.flush()
                    except OSError:
                        pass   # A worker thread can exit during the sample.
''', '''                    if not sampled:
                        try:
                            foreground_sample(child, '', registered, samples)
                        except OSError:
                            if registered and not child_exited(child):
                                raise
''')
    source = _replace(source, '''        if child is not None:
            terminate(child)
        if verified is None''', '''        if child is not None:
            terminate(child)
            if verified is not None:
                try:
                    smt_require(foreground_registration(log_path, final=True) == verified['registration'],
                                'foreground registration changed before exit')
                except (OSError, ValueError) as exc:
                    reason = 'registration_failed'
                    error = str(exc)
        if verified is None''')
    return source


def _worker(source):
    source = _replace(source, "IAS_ARGS = ['ias', 'nobw', 'noht', 'noidlefastwake', 'numanode', '-1', '2,3,4',\n            'nicpci', '0000:41:00.0']\n",
                      _SCHEDULER + _PLACEMENT + _REGISTRATION)
    start = source.index('    argv = proc_argv(host, proc)\n', source.index('def scheduler('))
    end = source.index('\n\ndef check_slot(', start)
    source = _replace(source, source[start:end], '''    smt_require(phase['iokernel']['path'] == str(STOCK_IO), 'wrong staged stock scheduler path')
    live = stock_scheduler(proc)
    require(live['start_ticks'] == info['start_ticks'], 'IAS scheduler changed during admission')
    executable = host.check_exe(proc, STOCK_IO, phase['iokernel']['sha256'], workspace=host.ROOT)
    require(all(executable[key] == phase['iokernel'][key] for key in executable),
            'live stock scheduler identity changed')
    affinities = {tid: thread['cpus'] for tid, thread in live['threads'].items()}
    return dict(info, **live, affinities=affinities)
'''.rstrip())
    start = source.index('def registration(log):')
    end = source.index('\n\ndef private_output(', start)
    source = _replace(source, source[start:end], '''def registration(log, *, final=False):
    return stock_registration(log, CONTROL_PORT, GUEST_IP, guaranteed=0, final=final)
'''.rstrip())
    source = _replace(source, "    require(info['cpu'] == 4, 'registered worker last_cpu is outside CPU 4')\n", '')
    source = _replace(source, 'def live_sample(host, child, proc, receipt, registered, user):', '''def worker_placement_snapshot(host, child, proc, rows, *, opening):
    try:
        placement_snapshot(proc, rows, opening=opening, policy=True)
    except (FileNotFoundError, ProcessLookupError):
        if host.child_exited(child):
            raise SampleExit('waitid')
        raise
    if proc.name in rows and rows[proc.name]['state'] in ('Z', 'X', 'x'):
        raise SampleExit('proc_stat')


def live_sample(host, child, proc, receipt, registered, user, placement):''')
    source = _replace(source, '''    child_stat(host, child, proc, receipt)
    with host.regular''', '''    first = placement.setdefault('placement_before', {})
    worker_placement_snapshot(host, child, proc, first, opening=True)
    before = child_stat(host, child, proc, receipt)
    placement['worker_before'] = before
    initial_cpu = check_placement(proc, first, first, policy=True)
    require(before['cpu'] == initial_cpu and before['start_ticks'] == first[proc.name]['start_ticks'],
            'worker identity or CPU changed at start of sample')
    with host.regular''')
    source = _replace(source, "    cpus = sorted(os.sched_getaffinity(child.pid))\n    require(cpus == [4], 'registered worker affinity is outside CPU 4')\n", '')
    source = _replace(source, '''    after = child_stat(host, child, proc, receipt)
    require(os.sched_getaffinity(child.pid) == {4}, 'registered worker affinity is outside CPU 4')''', '''    after = child_stat(host, child, proc, receipt)
    placement['worker_after'] = after
    last = placement.setdefault('placement_after', {})
    worker_placement_snapshot(host, child, proc, last, opening=False)
    cpu = stable_placement(proc, first, last, policy=True)
    require(initial_cpu == cpu == after['cpu'],
            'worker identity or CPU changed inside sample')''')
    source = _replace(source, 'return dict(host_ns=monotonic(), worker=after, cpus=cpus, scheduler=sched)',
                      'return dict(host_ns=monotonic(), worker=after, cpus=[cpu], scheduler=sched)')
    source = _replace(source, 'def monitor(host, child, evidence, user, reader, captured, samples, receipt, caught_signal):',
                      'def monitor(host, child, evidence, user, reader, captured, samples, placement_log, receipt, caught_signal):')
    source = _replace(source, "    path = evidence / 'guest.log'\n", "    path = evidence / 'guest.log'\n    registered = {}\n    parsed_size = 0\n")
    source = _replace(source, '''    def observe_empty(exc):''', '''    def observe_empty(exc, placement):''')
    source = _replace(source, '''                child_stat(host, child, proc, receipt)
            except SampleExit as terminal:''', '''                info = child_stat(host, child, proc, receipt)
                placement.setdefault('empty_proc_observations', []).append(info)
                require(info['cpu'] in (4, 18), 'registered worker last CPU is outside 4 or 18')
            except SampleExit as terminal:''')
    source = _replace(source, '''        registered = receipt.get('registration') or registration(captured)
        if len(registered) == 4:
            try:
                try:
                    sample = live_sample(host, child, proc, receipt, registered, user)
                except EmptyProcRead as exc:
                    return observe_empty(exc)''', '''        if len(captured) != parsed_size:
            try:
                registered = registration(captured)
            except ValueError as exc:
                receipt['last_sample_error'] = receipt['error'] = str(exc)
                return 'live_verification_failed'
            parsed_size = len(captured)
        if len(registered) == 4:
            publish_ready = False
            placement = dict(host_ns=monotonic(), verified=False)
            try:
                try:
                    sample = live_sample(host, child, proc, receipt, registered, user, placement)
                except EmptyProcRead as exc:
                    placement['error'] = str(exc)
                    return observe_empty(exc, placement)''')
    source = _replace(source, '''            except SamplePending as exc:
                receipt['last_sample_error'] = str(exc)
            except SampleExit as exc:
                observation = str(exc)
                break
            except (ValueError, OSError) as exc:
                receipt['last_sample_error'] = receipt['error'] = str(exc)
''', '''            except SamplePending as exc:
                placement['error'] = receipt['last_sample_error'] = str(exc)
            except SampleExit as exc:
                placement['error'] = observation = str(exc)
                break
            except (ValueError, OSError) as exc:
                placement['error'] = receipt['last_sample_error'] = receipt['error'] = str(exc)
''')
    source = _replace(source, "                    host.dump(evidence / 'state.json', {**receipt, 'state': 'verified_ready'})\n        now = monotonic()",
                      '''                    publish_ready = True
                placement.update(verified=True, cpus=sample['cpus'])
            finally:
                placement_log.write(json.dumps(placement) + '\\n')
                placement_log.flush()
            if publish_ready:
                host.dump(evidence / 'state.json', {**receipt, 'state': 'verified_ready'})
        now = monotonic()''')
    source = _replace(source, 'def supervise(host, folder, user, writer, reader, samples, receipt, caught_signal, evidence):',
                      'def supervise(host, folder, user, writer, reader, samples, placement_log, receipt, caught_signal, evidence):')
    source = _replace(source, '''        receipt['reason'] = monitor(host, child, evidence, user, reader, captured, samples,
                                    receipt, caught_signal)''', '''        receipt['reason'] = monitor(host, child, evidence, user, reader, captured, samples,
                                    placement_log, receipt, caught_signal)''')
    source = _replace(source, '''            else:
                collect(evidence, final, receipt)
''', '''            else:
                try:
                    archived = registration(final, final=True)
                    require('registration' not in receipt or archived == receipt['registration'],
                            'worker registration changed before exit')
                except ValueError as exc:
                    receipt['registration_error'] = str(exc)
                    receipt.setdefault('error', str(exc))
                collect(evidence, final, receipt)
''')
    return _replace(source, '''                with (evidence / 'samples.jsonl').open('x', encoding='ascii') as samples:
                    supervise(host, folder, user, writer, reader, samples, receipt,
                              caught_signal, evidence)''', '''                with ((evidence / 'samples.jsonl').open('x', encoding='ascii') as samples,
                      (evidence / 'placement-samples.jsonl').open('x', encoding='ascii') as placement_log):
                    supervise(host, folder, user, writer, reader, samples, placement_log,
                              receipt, caught_signal, evidence)''')


def render(templates, pins):
    """Return filename-to-source strings from exact filename-to-bytes or text inputs."""
    if not isinstance(templates, Mapping) or set(templates) != set(_APPROVED):
        raise ValueError('expected exactly the three approved stock templates')
    if not isinstance(pins, Mapping) or dict(pins) != _APPROVED:
        raise ValueError('expected the approved stock template SHA-256 pins')
    sources = {}
    for name, digest in _APPROVED.items():
        data = templates[name]
        if isinstance(data, str):
            data = data.encode('utf-8')
        if not isinstance(data, bytes) or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f'unapproved template bytes: {name}')
        sources[name] = data.decode('utf-8')
    return {
        'start_smt.py': _starter(sources['start_hw.py']),
        'host_smt.py': _foreground(sources['host_hw50.py']),
        'guest_file_smt_1.py': _worker(sources['guest_file_hw_1.py']),
    }
