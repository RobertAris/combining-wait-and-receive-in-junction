"""Render the two frozen two-CPU arms from the checked three-core sources."""

import hashlib
import re


SHARE_DIGEST = 'ab3c05a7252b182f3298d6e2278845a082d90d7359696cad4be977e1f059d4fd'
STOCK_DIGEST = '79f43446fe6906a70e5723a68f836ce202760f37627b40ec4673abd2c0f7bb45'
TEMPLATE_PINS = {
    'host_shared.py': '0782ab5c17ed3dbf6ff644a0ed284e0ff3dab84b233a25ca65f7ce27149b57db',
    'host_sharedbase.py': 'c63af5c74571264508a341b5fcec5f99a52f1db00c75ed8da2774579cfe01283',
    'guest_file_shared_1.py': 'c84ee9a6b150ce911cf8429058cc5f10573876af838d11adbe03504db29e3989',
    'start_shared.py': 'c9ecfc4eeb2c22902d6bc81cf0d7fe556c5cba321260a25e9ced5d5eb5008bde',
    'isolate_shared.py': '23b75d6ace4d53cf11b11c3468b4c52f33bd701f22f0d9d396d40cb90c253feb',
    'record_shared.py': 'f78340d4a8183ec345c462cb57a060d27567e40359e32f6d8ef0fdcc21732747',
}


# Embedded in the standalone outputs. Only the forked child opens cgroup.procs
# for writing. The caller supplies a lease from a verified scheduler sample.
CGROUP_SOURCE = '''
UNIT = 'junction-physical-dec02-extra-329924'
UNIT_GROUP = f'/system.slice/{UNIT}.service'
CGROUP_DIR = Path('/sys/fs/cgroup' + UNIT_GROUP)
CPU_SYSFS = Path('/sys/devices/system/cpu')
SERVICE_CPUS = {3, 4}


def cpu_list(value):
    cpus = set()
    for entry in value.split(','):
        if not re.fullmatch(r'[0-9]+(?:-[0-9]+)?', entry):
            raise ValueError(f'invalid CPU list: {value!r}')
        first, _, last = entry.partition('-')
        first, last = int(first), int(last or first)
        if last < first:
            raise ValueError(f'reversed CPU range: {entry}')
        cpus.update(range(first, last + 1))
    return cpus


def service_topology():
    siblings = {str(cpu): sorted(cpu_list(
        (CPU_SYSFS / f'cpu{cpu}/topology/thread_siblings_list').read_text().strip()))
        for cpu in sorted(SERVICE_CPUS)}
    if (3 not in siblings['3'] or 4 not in siblings['4']
            or set(siblings['3']).intersection(siblings['4'])):
        raise ValueError(f'CPUs 3 and 4 must be on distinct physical cores: {siblings}')
    return siblings


def require_membership(proc):
    actual = (proc / 'cgroup').read_text().splitlines()
    if actual != [f'0::{UNIT_GROUP}']:
        raise ValueError(f'{proc} requires the exact unified cgroup {UNIT_GROUP}: {actual}')


def group_id(info):
    return dict(device=info.st_dev, inode=info.st_ino)


def cgroup_evidence(proc):
    require_membership(proc)
    if CGROUP_DIR.resolve(strict=True) != CGROUP_DIR:
        raise ValueError(f'noncanonical cgroup directory: {CGROUP_DIR}')
    info = CGROUP_DIR.stat()
    effective = CGROUP_DIR / 'cpuset.cpus.effective'
    if not stat.S_ISDIR(info.st_mode) or effective.resolve(strict=True) != effective:
        raise ValueError(f'invalid effective cpuset path: {effective}')
    cpus = cpu_list(effective.read_text().strip())
    if cpus != SERVICE_CPUS:
        raise ValueError(f'{UNIT_GROUP} effective CPUs must be exactly 3 and 4: {sorted(cpus)}')
    require_membership(proc)
    if group_id(CGROUP_DIR.stat()) != group_id(info):
        raise ValueError(f'cgroup directory changed: {CGROUP_DIR}')
    return dict(path=UNIT_GROUP, effective_cpus=sorted(cpus), **group_id(info))


def scheduler_argv(path):
    return [str(path), 'ias', 'nobw', 'noht', 'noidlefastwake', 'numanode', '-1',
            IAS_CPUS, 'nicpci', '0000:41:00.0']
'''

GUEST_PLACEMENT_SOURCE = '''
def app_affinity(pid):
    cpus = sorted(os.sched_getaffinity(pid))
    if cpus != [4]:
        raise ValueError(f'expected app CPU 4: task {pid}, affinity {cpus}')
    return cpus


def guest_placement(proc, group):
    cgroup = cgroup_evidence(proc)
    if cgroup != group:
        raise ValueError(f'guest {proc} is outside the admitted scheduler cgroup')
    return dict(cgroup=cgroup, cpus=app_affinity(int(proc.name)))


def app_sample(proc, group):
    info = task_info(proc)
    placement = guest_placement(proc, group)
    tasks = {}
    for task in sorted((proc / 'task').iterdir()):
        before = task_info(task)
        require_membership(task)
        cpus = app_affinity(int(task.name))
        after = task_info(task)
        if before != after or after['cpu'] != 4:
            raise ValueError(f'invalid guest task placement: {task}, {before}, {after}')
        tasks[task.name] = dict(cpus=cpus, **after)
    if (tasks.get(proc.name) != dict(cpus=[4], **info) or task_info(proc) != info
            or guest_placement(proc, group) != placement):
        raise ValueError(f'guest process changed during sampling: {proc}')
    return dict(**info, **placement, cpus_before=placement['cpus'], threads=tasks)


def join_guest_cgroup(admission):
    """Popen preexec callback for these single-threaded supervisors."""
    pid = os.getpid()
    proc = PROC / str(pid)
    scheduler = PROC / str(admission['pid'])
    path = ROOT / IOKERNEL
    group = admission['cgroup']

    def verify_scheduler():
        if (task_info(scheduler)['start_ticks'] != admission['start_ticks']
                or cgroup_evidence(scheduler) != group):
            raise ValueError('admitted scheduler changed before guest exec')
        candidate_identity(path, scheduler, admission['file_stamp'])

    if os.sched_getaffinity(0) != {0}:
        raise ValueError('guest preexec must inherit the CPU 0 supervisor affinity')
    verify_scheduler()
    directory = os.open(CGROUP_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if any(group[key] != value for key, value in group_id(os.fstat(directory)).items()):
            raise ValueError('scheduler cgroup directory changed before guest join')
        fd = os.open('cgroup.procs', os.O_WRONLY | os.O_NOFOLLOW, dir_fd=directory)
        try:
            value = f'{pid}\\n'.encode('ascii')
            if os.write(fd, value) != len(value):
                raise OSError('short write joining the scheduler cgroup')
        finally:
            os.close(fd)
    finally:
        os.close(directory)
    os.sched_setaffinity(0, {4})
    guest_placement(proc, group)
    verify_scheduler()
    if time.time() >= LAUNCH_AT:
        raise ValueError('outside authorized launch window before guest exec')

'''

START_LOG_SOURCE = '''
def verify_start_log(content, path, data_mac):
    assert 'running dataplan' in content and ('net_mlx5' in content or 'mlx5_pci' in content), path
    assert re.search(r'dpdk: driver: (net_mlx5|mlx5_pci) port 0 MAC: '
                     + re.escape(data_mac.lower().replace(':', ' ')), content, re.IGNORECASE), path
    if re.findall(r'sched: dataplane on ([0-9]+), control on ([0-9]+)\\b', content) != [('3', NOMINAL_CONTROL)]:
        raise ValueError(f'unexpected scheduler CPUs in {path}')
    assert 'main: core 3 running dataplane' in content, path
'''


def _sha(source):
    return hashlib.sha256(source.encode('utf-8')).hexdigest()


def _replace(source, old, new, count=1):
    if source.count(old) != count:
        raise ValueError(f'unexpected template anchor count for {old[:100]!r}')
    return source.replace(old, new)


def _between(source, first, following, replacement):
    start = source.index(first)
    end = source.index(following, start + len(first))
    return _replace(source, source[start:end], replacement)


def _scheduler(source):
    source = _replace(source, '    main = task_info(proc)\n', '''    main = task_info(proc)
    cgroup = cgroup_evidence(proc)
    topology = service_topology()
''')
    source = _replace(source, "    if expected_argv is not None and argv != expected_argv:",
                      "    if argv != scheduler_argv(path) or (expected_argv is not None and argv != expected_argv):")
    source = _replace(source, '        tid = int(task.name)\n',
                      '        tid = int(task.name)\n        require_membership(task)\n')
    source = _replace(source,
        '''        if (cpus != [3] or policy != os.SCHED_OTHER or before != after or after['cpu'] != 3
                or os.sched_getaffinity(tid) != {3} or os.sched_getscheduler(tid) != os.SCHED_OTHER):
            raise ValueError(f'IAS task {tid} requires CPU 3 and SCHED_OTHER: {cpus}, {policy}, {after}')
''',
        '''        allowed = {3} if not STOCK_MASK or task.name == proc.name else SERVICE_CPUS
        if (not set(cpus) or not set(cpus) <= allowed or policy != os.SCHED_OTHER
                or before['start_ticks'] != after['start_ticks']
                or before['cpu'] not in allowed or after['cpu'] not in allowed
                or os.sched_getaffinity(tid) != set(cpus)
                or os.sched_getscheduler(tid) != os.SCHED_OTHER):
            raise ValueError(f'IAS task {tid} requires CPUs within {sorted(allowed)} and SCHED_OTHER: '
                             f'{cpus}, {policy}, {after}')
''')
    source = _replace(source, "    if previous is not None and (main['start_ticks'] != previous['start_ticks']",
        """    if cgroup_evidence(proc) != cgroup:
        raise ValueError('IAS cgroup drift during sampling')
    if previous is not None and (cgroup != previous['cgroup'] or topology != previous['siblings']
            or main['start_ticks'] != previous['start_ticks']""")
    return _replace(source, 'file_stamp=stamp, app_cpus=[2, 4])',
                    'file_stamp=stamp, app_cpus=[4], cgroup=cgroup, siblings=topology)')


def _host(source):
    source = _scheduler(source)
    source = _replace(source, 'def task_info(', '''class TerminalTask(ValueError):
    """A task stat reported a terminal state."""


def task_info(''')
    source = _replace(source, "    if len(row) < 37 or row[0] in ('Z', 'X', 'x'):\n"
                      "        raise ValueError(f'invalid task state: {task}')",
        """    if len(row) < 37:
        raise ValueError(f'invalid task state: {task}')
    if row[0] in ('Z', 'X', 'x'):
        raise TerminalTask(f'invalid task state: {task}')""")
    return _between(source, 'def app_affinity(', 'def read_manifest(', GUEST_PLACEMENT_SOURCE + '\n')


def _foreground(source):
    source = _replace(source, "        p.error('wrong server boot or supervisor uid')",
                      """        p.error('wrong server boot or supervisor uid')
    if os.sched_getaffinity(0) != {0}:
        p.error('the supervisor requires exactly CPU 0')""")
    source = _replace(source, "expected = [str(ROOT / IOKERNEL), 'ias', 'nobw', 'noht', 'noidlefastwake', "
                              "'numanode', '-1', '2,3,4', 'nicpci', '0000:41:00.0']",
                      'expected = scheduler_argv(ROOT / IOKERNEL)')
    source = _replace(source, '''                                     start_new_session=True)
            launched = time.monotonic()''',
        '''                                     start_new_session=True,
                                     preexec_fn=lambda: join_guest_cgroup(scheduler))
            launched = time.monotonic()
            context['guest_at_spawn'] = guest_placement(PROC / str(child.pid), scheduler['cgroup'])
            context['supervisor_cpus'] = sorted(os.sched_getaffinity(0))
            dump(folder / 'launch.json', context)''')
    mapping_retry = '''                        except (OSError, ValueError) as exc:
                            error = str(exc)
'''
    source = _replace(source, mapping_retry, '')
    source = _replace(source, '                            foreground = app_sample(proc)\n',
                      mapping_retry + '''                        else:
                            # A failed placement check invalidates this run.
                            foreground = app_sample(proc)
''')
    return _replace(source, 'app_sample(proc)', "app_sample(proc, scheduler['cgroup'])", count=2)


def _worker(source, logical_cpus, base):
    source = _replace(source, "all(n in (b'02',b'04') for n in names)", "all(n == b'04' for n in names)")
    source = _replace(source, r'CPU (?:02|04)\| <5> started control', r'CPU 04\| <5> started control')
    source = _replace(source, TEMPLATE_PINS['host_sharedbase.py'], _sha(base))
    source = _replace(source, "'2,3,4',", f'{logical_cpus!r},')
    source = _replace(source, "info['cpu'] in (2, 4)", "info['cpu'] == 4")
    source = _replace(source, 'def live_sample(', '''@contextmanager
def placement_observation(host, child, proc, receipt):
    try:
        yield
    except (host.TerminalTask, FileNotFoundError, ProcessLookupError):
        # Confirm the owned child's exit after an interrupted task observation.
        child_stat(host, child, proc, receipt)
        if host.child_exited(child):
            raise SampleExit('waitid')
        raise


def live_sample(''')
    source = _replace(source, '    cpus_before = host.app_affinity(child.pid)\n    admission = receipt[\'scheduler\']',
        """    admission = receipt['scheduler']
    with placement_observation(host, child, proc, receipt):
        placement_before = host.guest_placement(proc, admission['cgroup'])""")
    source = _replace(source, '    cpus = host.app_affinity(child.pid)',
        """    with placement_observation(host, child, proc, receipt):
        placement = host.app_sample(proc, admission['cgroup'])""")
    source = _replace(source, '    return dict(host_ns=monotonic(), worker=after, cpus=cpus, worker_before=before, cpus_before=cpus_before, scheduler=sched)',
        """    receipt['guest_placement'] = placement
    return dict(host_ns=monotonic(), worker=after, cpus=placement['cpus'],
                worker_before=before, cpus_before=placement_before['cpus'],
                guest_placement=placement, guest_cgroup_before=placement_before['cgroup'], scheduler=sched)""")
    source = _replace(source, 'stderr=subprocess.STDOUT, start_new_session=True)',
        """stderr=subprocess.STDOUT, start_new_session=True,
                                 preexec_fn=lambda: host.join_guest_cgroup(receipt['scheduler']))""")
    return _replace(source, "        receipt['child'].update(proc_stat(host, host.PROC / str(child.pid)))",
        """        proc = host.PROC / str(child.pid)
        receipt['child'].update(proc_stat(host, proc))
        receipt['guest_at_spawn'] = host.guest_placement(proc, receipt['scheduler']['cgroup'])
        receipt['supervisor_cpus'] = sorted(os.sched_getaffinity(0))""")


def _starter(source, isolate, recorder):
    source = _scheduler(source)
    for role, helper in [('isolate', isolate), ('record', recorder)]:
        source = _replace(source, TEMPLATE_PINS[f'{role}_shared.py'], _sha(helper))
    source = _replace(source, "unit = 'junction-physical-dec02-extra-329924'", 'unit = UNIT')
    source = _replace(source, "assert root == Path('/users/jahnke/junction-dec02-stretch-329924')/args.role",
        """assert root == Path('/users/jahnke/junction-dec02-stretch-329924')/args.role
os.sched_setaffinity(0, {0})
if os.sched_getaffinity(0) != {0}:
    raise ValueError('the starter requires exactly CPU 0')""")
    source = _replace(source, "    shared_manifest(root)\n    for name, digest in",
        """    service_topology()
    if (run('systemctl','show',unit,'--property=LoadState','--value',check=False) != 'not-found'
            or CGROUP_DIR.exists() or CGROUP_DIR.is_symlink()):
        raise ValueError('the scheduler service name is already in use')
    shared_manifest(root)
    for name, digest in""")
    source = _replace(source, "    if active in ('active','activating','deactivating'):\n        pid=None",
        """    if active in ('active','activating','deactivating'):
        if run('systemctl','show',unit,'--property=Description','--value') != launch_description:
            raise RuntimeError('refusing to stop a scheduler unit without this launch token')
        pid=None""")
    source = _replace(source,
        "            print('final mapping capture failed: '+repr(exc),file=sys.stderr,flush=True)\n", '')
    source = _replace(source, "unit = UNIT\n", "unit = UNIT\nlaunch_description = f'Junction {PROFILE} {args.launch_token}'\n")
    source = _replace(source, "        cmd=['systemd-run','--collect','--unit='+unit,'--property=RuntimeMaxSec='+str(int(expiry-time.time()-18*60)),",
        """        cmd=['systemd-run','--collect','--unit='+unit,'--slice=system.slice',
             '--description='+launch_description,'--property=AllowedCPUs=3-4',
             '--property=RuntimeMaxSec='+str(int(expiry-time.time()-18*60)),""")
    source = _replace(source, """             '/usr/bin/taskset','-c','3',str(exe),
             'ias','nobw','noht','noidlefastwake','numanode','-1',','.join(map(str,cpus)),'nicpci',h['bdf']]""",
        "             '/usr/bin/taskset','-c','3',*scheduler_argv(exe)]")
    source = _between(source, "            assert 'running dataplan' in content",
        "            pid=int(run('systemctl','show',unit,'--property=MainPID','--value'))",
        "            verify_start_log(content, out, h['data_mac'])\n")
    source = _replace(source,
        """            if (mapping.get('pid') != pid or mapping.get('start_ticks') != ticks
                    or mapping.get('opt_in') is not True or mapping.get('threads') != threads):""",
        """            recorded_threads = mapping.get('threads', {})
            # A stock helper can move within its allowed affinity between the two snapshots.
            if STOCK_MASK:
                recorded_threads = {tid: {k: v for k, v in row.items() if k != 'cpu'}
                                    for tid, row in recorded_threads.items()}
                for row in threads.values():
                    del row['cpu']
            if (mapping.get('pid') != pid or mapping.get('start_ticks') != ticks
                    or mapping.get('opt_in') is not True or recorded_threads != threads
                    or mapping.get('cgroup') != scheduler['cgroup']
                    or mapping.get('siblings') != scheduler['siblings']):""")
    source = _replace(source, "        except BaseException:\n            if transferred:\n                return_address()",
        """        except BaseException as exc:
            if transferred:
                return_address()
                try:
                    print(f'{PROFILE} scheduler startup failed ({out}): {exc}', file=sys.stderr, flush=True)
                    sys.stderr.buffer.write(out.read_bytes())
                    sys.stderr.buffer.flush()
                except (OSError, ValueError):
                    # Keep the original failure and the on-disk log if reporting fails.
                    pass""")
    return _replace(source, 'def start_preflight(', START_LOG_SOURCE + '\n\ndef start_preflight(')


def _isolate(source):
    source = _replace(source, 'import json\n', 'import json\nimport re\n')
    source = _replace(source, 'candidate_identity(server/IOKERNEL)\n',
        '''candidate_identity(server/IOKERNEL)
if sys.argv[5:] != scheduler_argv(server / IOKERNEL)[1:]:
    raise ValueError('unexpected isolated IAS argv')
proc = Path('/proc') / str(os.getpid())
cgroup = cgroup_evidence(proc)
siblings = service_topology()
''')
    source = _replace(source, 'private_device=mount.stat().st_dev,host_backing=original_ids,visible_paths=sorted(visible),command=sys.argv[1:])',
        '''private_device=mount.stat().st_dev,host_backing=original_ids,visible_paths=sorted(visible),command=sys.argv[1:],
          cgroup=cgroup,siblings=siblings)''')
    return _replace(source, 'os.execv(sys.argv[1],sys.argv[1:])',
        '''if cgroup_evidence(proc) != cgroup or service_topology() != siblings:
    raise ValueError('scheduler cgroup or CPU topology changed before exec')
os.execv(sys.argv[1],sys.argv[1:])''')


def _recorder(source, scheduler_source):
    source = _replace(source, 'boot, pid, ticks = sys.argv[1:]', scheduler_source + '\nboot, pid, ticks = sys.argv[1:]')
    source = _between(source, 'threads = {}\nfor t in', "assert str(task_info(proc)['start_ticks']) == ticks\ncandidate_identity",
        """placement = scheduler_sample(proc, expected)
threads = {tid: dict(name=row['comm'], affinity=row['cpus'], policy=os.SCHED_OTHER,
                     start_ticks=row['start_ticks'], cpu=row['cpu'])
           for tid, row in placement['threads'].items()}
""")
    source = _replace(source, 'before=original[\'page_backing\'], owned=owned, maps=maps, threads=threads,',
        """before=original['page_backing'], owned=owned, maps=maps, threads=threads,
              cgroup=placement['cgroup'], siblings=placement['siblings'],""")
    return _replace(source, "opt_in=record['opt_in'])))",
                    "opt_in=record['opt_in'], cgroup=record['cgroup'], siblings=record['siblings'])))")


def render(mode, digest, templates, spec):
    """Return six standalone Python sources for an approved arm, with hash links."""
    if mode not in ('twocore', 'stockmask'):
        raise ValueError(f'unknown profile: {mode!r}')
    if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise ValueError('expected a full lowercase SHA-256 digest')
    if mode == 'stockmask' and digest != STOCK_DIGEST:
        raise ValueError('stockmask requires the pinned stock executable')
    if mode == 'twocore' and digest in (STOCK_DIGEST, SHARE_DIGEST):
        raise ValueError('twocore requires a new executable digest')
    if spec.get('digest') != SHARE_DIGEST or set(templates) != set(TEMPLATE_PINS):
        raise ValueError('expected the original share profile and exactly its six Python templates')
    pins = spec.get('pins')
    if not isinstance(pins, dict):
        raise ValueError('expected original template pins in the share profile')
    for name, pin in TEMPLATE_PINS.items():
        template = templates[name]
        if pins.get(name) != pin or not isinstance(template, str) or _sha(template) != pin:
            raise ValueError(f'wrong frozen template SHA-256: {name}')

    names = {
        'host_shared.py': f'host_{mode}.py',
        'host_sharedbase.py': f'host_{mode}base.py',
        'guest_file_shared_1.py': f'guest_file_{mode}_1.py',
        'start_shared.py': f'start_{mode}.py',
        'isolate_shared.py': f'isolate_{mode}.py',
        'record_shared.py': f'record_{mode}.py',
    }
    stock = mode == 'stockmask'
    logical_cpus = '2,3,4' if stock else '3,4'
    nominal_control = '2' if stock else '3'
    sources = {}
    for name, template in templates.items():
        source = template.replace(SHARE_DIGEST, digest)
        for old, new in names.items():
            source = source.replace(old, new)
        source = source.replace('share-software.json', f'{mode}-software.json')
        source = source.replace('foreground-shared.config', f'foreground-{mode}.config')
        if name != 'guest_file_shared_1.py':
            constants = f'\nIAS_CPUS = {logical_cpus!r}\n'
            if name != 'isolate_shared.py':
                constants += f'STOCK_MASK = {stock!r}\n'
            if name == 'start_shared.py':
                constants += f'PROFILE = {mode!r}\nNOMINAL_CONTROL = {nominal_control!r}\n'
            source = _replace(source, "SHARE_ENV = 'CALADAN_SHARE_CONTROL=1'\n",
                              "SHARE_ENV = 'CALADAN_SHARE_CONTROL=1'\n" + constants + CGROUP_SOURCE)
        sources[name] = source

    foreground = _foreground(_host(sources['host_shared.py']))
    base = _host(sources['host_sharedbase.py'])
    # The compressor loads the support module by hash. Direct invocation of the
    # support script follows the same checked foreground path.
    main = '\ndef main():\n'
    base = base[:base.index(main)] + foreground[foreground.index(main):]
    base = _replace(base, '"""Bound one Memcached service and verify the host phase and live mappings."""',
                    '"""Pinned host helpers for the compressor and the checked foreground entry point."""')
    isolate = _isolate(sources['isolate_shared.py'])
    scheduler = foreground[foreground.index('def scheduler_sample('):foreground.index('def app_affinity(')]
    recorder = _recorder(sources['record_shared.py'], scheduler)
    rendered = {
        names['host_shared.py']: foreground,
        names['host_sharedbase.py']: base,
        names['guest_file_shared_1.py']: _worker(sources['guest_file_shared_1.py'], logical_cpus, base),
        names['start_shared.py']: _starter(sources['start_shared.py'], isolate, recorder),
        names['isolate_shared.py']: isolate,
        names['record_shared.py']: recorder,
    }
    for name, source in rendered.items():
        compile(source, name, 'exec')
    return rendered
