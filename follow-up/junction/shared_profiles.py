"""Generate shared IAS supervisors."""

import ast
import hashlib
import re
from textwrap import indent

STOCK_IO = 'baseline/lib/caladan/iokerneld'
SERVER = '/users/jahnke/junction-dec02-stretch-329924/server'
SERVER_BOOT = '55c9e9ad-ad82-4822-b0e4-807c6e312591'
HOST_SHA = 'b6f10224b4ed07795e8b077e7c009f1b46aaef3c3c9b7315b0e5759bb8c2fdc2'
SHARE_ENV = 'CALADAN_SHARE_CONTROL=1'
MODE_DELAY = {'slow50': 50, 'hw65': 65, 'hw50': 50, 'fast10': 10}
STOCK_CONFIG = '''host_addr {}
host_netmask 255.255.255.0
host_gateway 10.10.1.2
runtime_kthreads 1
runtime_spinning_kthreads 0
runtime_guaranteed_kthreads {}
runtime_priority {}
runtime_quantum_us 0
'''


def sha(source):
    return hashlib.sha256(source.encode('utf-8')).hexdigest()


def replace(source, old, new, count=1, *, spaces=0):
    if spaces:
        prefix = ' ' * spaces
        old, new = indent(old, prefix), indent(new, prefix)
    actual = source.count(old)
    if actual != count:
        raise ValueError(f'expected {count} anchors, found {actual}: {old[:100]!r}')
    return source.replace(old, new)


def prepend(source, anchor, text):
    return replace(source, anchor, text + anchor)


def block(source, start, end, replacement):
    first, last = source.find(start), source.find(end)
    if not 0 <= first < last or source.count(start) != 1 or source.count(end) != 1:
        raise ValueError(f'invalid block anchors: {start!r}, {end!r}')
    return source[:first] + replacement + source[last:]


FILE_CHECKS = r'''
def file_stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def pinned_bytes(path, digest=None, *, elf=False, live=None):
    if path.resolve(strict=True) != path:
        raise ValueError(f'unexpected staged path: {path}')
    target = live if live is not None else path
    flags = os.O_RDONLY | os.O_NONBLOCK
    if live is None:
        flags |= os.O_NOFOLLOW
    with os.fdopen(os.open(target, flags), 'rb') as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError(f'non-regular file: {target}')
        if elf:
            if stream.read(4) != b'\x7fELF':
                raise ValueError(f'invalid ELF: {target}')
            stream.seek(0)
            data = None
            actual = hashlib.file_digest(stream, 'sha256').hexdigest()
        else:
            data = stream.read(128 * 1024 + 1)
            if len(data) > 128 * 1024:
                raise ValueError(f'oversized staged input: {path}')
            actual = hashlib.sha256(data).hexdigest()
        stamp = file_stamp(before)
        if (file_stamp(os.fstat(stream.fileno())) != stamp
                or path.resolve(strict=True) != path or file_stamp(path.stat()) != stamp):
            raise ValueError(f'staged file changed: {path}')
        if digest is not None and actual != digest:
            raise ValueError(f'bad staged digest: {target}')
    return stamp if elf else data
'''

ELF_CHECK = '''

def candidate_identity(path, proc=None, stamp=None):
    live = None if proc is None else proc / 'exe'
    if live is not None and os.readlink(live) != str(path):
        raise ValueError(f'wrong scheduler ELF: {live}')
    if stamp is None:
        stamp = pinned_bytes(path, CANDIDATE_SHA, elf=True, live=live)
    if (path.resolve(strict=True) != path or file_stamp(path.stat()) != tuple(stamp)
            or (live is not None and (file_stamp(live.stat()) != tuple(stamp)
                                     or os.readlink(live) != str(path)))):
        raise ValueError(f'candidate ELF changed: {path}')
    return tuple(stamp)
'''

TASK_INFO = '''
def task_info(task, *, accounting=False):
    head, sep, fields = (task / 'stat').read_text().rpartition(') ')
    if not sep or not head.startswith(f'{task.name} ('):
        raise ValueError(f'invalid task stat: {task}')
    row = fields.split()
    if len(row) < 37 or row[0] in ('Z', 'X', 'x'):
        raise ValueError(f'invalid task state: {task}')
    info = dict(start_ticks=int(row[19]), cpu=int(row[36]))
    if accounting:
        info.update(state=row[0], ppid=int(row[1]), pgrp=int(row[2]), session=int(row[3]),
                    user_ticks=int(row[11]), system_ticks=int(row[12]))
    return info
'''

PLACEMENT = TASK_INFO + r'''
def scheduler_sample(proc, path, expected_argv=None, previous=None):
    main = task_info(proc)
    stamp = candidate_identity(path, proc, None if previous is None else previous['file_stamp'])
    environ = (proc / 'environ').read_bytes().split(b'\0')
    opt_in = [entry for entry in environ if entry.startswith(b'CALADAN_SHARE_CONTROL=')]
    if opt_in != [SHARE_ENV.encode('ascii')]:
        raise ValueError('invalid scheduler opt-in')
    argv = [os.fsdecode(word) for word in (proc / 'cmdline').read_bytes().rstrip(b'\0').split(b'\0')]
    if expected_argv is not None and argv != expected_argv:
        raise ValueError('wrong IAS argv')
    tasks = proc / 'task'
    threads = {}
    for task in sorted(tasks.iterdir()):
        tid = int(task.name)
        before = task_info(task)
        cpus = sorted(os.sched_getaffinity(tid))
        policy = os.sched_getscheduler(tid)
        after = task_info(task)
        if (cpus != [3] or policy != os.SCHED_OTHER or before != after or after['cpu'] != 3
                or os.sched_getaffinity(tid) != {3} or os.sched_getscheduler(tid) != os.SCHED_OTHER):
            raise ValueError(f'IAS task {tid} requires CPU 3 and SCHED_OTHER: {cpus}, {policy}, {after}')
        threads[task.name] = dict(comm=(task / 'comm').read_text().strip(),
                                  cpus=cpus, policy='SCHED_OTHER', **after)
    starts = {tid: row['start_ticks'] for tid, row in threads.items()}
    stats = task_info(proc, accounting=True)
    if (len(starts) < 2 or starts.get(proc.name) != main['start_ticks']
            or starts != {task.name: task_info(task)['start_ticks'] for task in tasks.iterdir()}
            or any(stats[k] != main[k] for k in main) or stats['cpu'] != 3):
        raise ValueError('IAS task changed')
    if previous is not None and (main['start_ticks'] != previous['start_ticks']
            or starts != {tid: row['start_ticks'] for tid, row in previous['threads'].items()}):
        raise ValueError('IAS task identity drift')
    candidate_identity(path, proc, stamp)
    return dict(pid=int(proc.name), **stats, threads=threads, env=SHARE_ENV, argv=argv,
                file_stamp=stamp, app_cpus=[2, 4])
'''

MANIFEST = '''
def read_manifest(path):
    def unique(pairs):
        record = dict(pairs)
        if len(record) != len(pairs):
            raise ValueError(f'duplicate manifest paths: {path}')
        return record

    raw = pinned_bytes(path)
    record = json.loads(raw, object_pairs_hook=unique)
    if not isinstance(record, dict):
        raise ValueError(f'expected manifest object: {path}')
    return record, dict(path=str(path), sha256=hashlib.sha256(raw).hexdigest())


def shared_manifest(root):
    base = root / 'followup'
    stock, original = read_manifest(base / 'software.json')
    shared, overlay = read_manifest(base / 'share-software.json')
    candidate = str(root / IOKERNEL)
    if candidate in stock or shared != {**stock, candidate: CANDIDATE_SHA}:
        raise ValueError('incorrect overlay manifest')
    return shared, [overlay, original]
'''

APP_PLACEMENT = '''
def app_affinity(pid):
    cpus = sorted(os.sched_getaffinity(pid))
    if cpus not in ([2], [4]):
        raise ValueError(f'expected app CPU 2 or 4: {cpus}')
    return cpus


def app_sample(proc):
    cpus = app_affinity(int(proc.name))
    info = task_info(proc)
    after = app_affinity(int(proc.name))
    if info['cpu'] not in (2, 4):
        raise ValueError(f"unexpected IAS application last_cpu: {info['cpu']}")
    return dict(**info, cpus=after, cpus_before=cpus)
'''


def derive_host(source, constants):
    source = replace(source, f'IOKERNEL = {STOCK_IO!r}\n', constants)
    source = prepend(source, '\ndef host_phase(', FILE_CHECKS + ELF_CHECK + PLACEMENT
                     + APP_PLACEMENT + MANIFEST + '\n')
    source = replace(source, """digest = staged_digest(manifest, expected_io)
io = dict(pid=int(proc.name), **check_exe(proc, expected_io, digest, workspace=workspace))""", """\
if staged_digest(manifest, expected_io) != CANDIDATE_SHA:
    raise ValueError('wrong candidate pin')
placement = scheduler_sample(proc, expected_io)
device, inode = placement['file_stamp'][:2]
io = dict(pid=int(proc.name), path=str(expected_io), sha256=CANDIDATE_SHA,
          device=[os.major(device), os.minor(device)], inode=inode, placement=placement)""", spaces=8)
    return replace(source, """manifest_path = base / 'software.json'
manifest = json.loads(read(manifest_path))""",
                   "manifest, context['software_manifests'] = shared_manifest(ROOT)", spaces=8)


def derive_service(source, mode, argv, constants):
    source = replace(source, 'def main():\n', "def main():\n    if sys.flags.optimize:\n        raise ValueError('optimized service is unsupported')\n")
    config = STOCK_CONFIG.format('10.10.1.1', 1, 'lc')
    literal = repr(config + f'runtime_qdelay_us {MODE_DELAY[mode]}\nenable_directpath qs\n')
    if (source.count(f'config_path.read_text() == {literal}\n') != 1
            or source.count(f'config_text={literal}, scheduler_argv=expected') != 1):
        raise ValueError(f'wrong config for {mode}')
    source = replace(derive_host(source, constants), f'foreground-{mode}.config',
                     'foreground-shared.config', count=2)
    words = ', '.join(repr(word) for word in argv)
    old_argv = f"        expected = ['{SERVER}/{STOCK_IO}', {words}]"
    source = replace(source, old_argv, f"        expected = [str(ROOT / IOKERNEL), {words}]")
    source = replace(source, 'assert actual == [os.fsencode(word) for word in expected]\n', """\
if actual != [os.fsencode(word) for word in expected]:
    raise ValueError('wrong foreground argv')
scheduler_proc = PROC / str(sched_pid)
scheduler = scheduler_sample(scheduler_proc, ROOT / IOKERNEL, expected,
        phase['iokernel']['placement'])
context['scheduler'] = scheduler
""", spaces=8)
    source = replace(source, 'if now >= next_ticks:\n', '''if now >= next_ticks:
    scheduler_witness = scheduler_sample(scheduler_proc, ROOT / IOKERNEL, expected, scheduler)
''', spaces=16)
    ready = """dump(folder / 'process-maps.json', latest)
ready = {**context, 'pid': child.pid, 'exe': exe, 'mapped': mapped,
"""
    source = replace(source, ready, """foreground = app_sample(proc)
scheduler_sample(scheduler_proc, ROOT / IOKERNEL, expected, scheduler)
""" + ready + "         'foreground': foreground,\n", spaces=28)
    sample = "try:\n    data = process(child.pid, '')"
    return replace(source, sample, """current = app_sample(proc) if verified is not None else None
if current is not None and current['start_ticks'] != verified['foreground']['start_ticks']:
    raise ValueError('foreground process identity drift')
""" + sample + """
    if current is not None:
        data['foreground'] = current
    data['scheduler'] = scheduler_witness""", spaces=20)


def derive_worker(source, base):
    source = replace(source, f'HOST_SHA = {HOST_SHA!r}', f'HOST_SHA = {sha(base)!r}')
    source = block(source, "    path = folder / 'host_service.py'\n",
                   '    source = regular_bytes(path, 64 * 1024)\n',
                   "    path = folder / 'host_sharedbase.py'\n")
    source = replace(source, 'host_service.py', 'host_sharedbase.py', count=2)
    source = replace(source, "    staged, primary = manifest(base / 'software.json')",
                     """    staged, primary = host.shared_manifest(root)
    require(primary[0]['path'] == str(base / 'share-software.json'), 'missing shared manifest')""")
    source = replace(source, 'manifests=[primary, supplemental]', 'manifests=[*primary, supplemental]')
    source = block(source, '    info = proc_stat(host, proc)\n    argv = proc_argv(host, proc)\n',
                   '\n\ndef check_slot(host):', """    current = host.scheduler_sample(proc, host.ROOT / host.IOKERNEL,
                                    [str(host.ROOT / host.IOKERNEL), *IAS_ARGS],
                                    phase['iokernel']['placement'])
    return dict(**current, affinities={tid: row['cpus'] for tid, row in current['threads'].items()})
""")
    source = replace(source, 'def registration(log):', r"""def registration(log):
    names=re.findall(rb'CPU ([0-9]+)\| <5> started control server on port '+str(CONTROL_PORT).encode()+rb'\s*$', log, re.M)
    require(all(n in (b'02',b'04') for n in names),'control registration on disallowed CPU')""")
    source = replace(source, "receipt.get('registration') or registration(captured)", "registration(captured)")
    source = prepend(source, '        work = parse_work(data,', '        registration(captured)\n')
    source = replace(source, r"rb'CPU 04\|", r"rb'\bCPU (?:02|04)\|")
    source = replace(source, "info['cpu'] == 4, 'registered worker last_cpu is outside CPU 4'",
                     "info['cpu'] in (2, 4), 'wrong worker last_cpu'")
    source = replace(source, """    child_stat(host, child, proc, receipt)
    with host.regular""", """    before = child_stat(host, child, proc, receipt)
    cpus_before = host.app_affinity(child.pid)
    admission = receipt['scheduler']
    scheduler_proc = host.PROC / str(admission['pid'])
    host.scheduler_sample(scheduler_proc, host.ROOT / host.IOKERNEL, admission['argv'], admission)
    with host.regular""")
    source = replace(source, """    cpus = sorted(os.sched_getaffinity(child.pid))
    require(cpus == [4], 'registered worker affinity is outside CPU 4')
""", '')
    source = block(source, "    scheduler_proc = host.PROC / str(receipt['scheduler']['pid'])\n",
                   "    if host.child_exited(child):\n        raise SampleExit('waitid')", """    sched = host.scheduler_sample(scheduler_proc, host.ROOT / host.IOKERNEL, admission['argv'], admission)
    cpus = host.app_affinity(child.pid)
    after = child_stat(host, child, proc, receipt)
""")
    return replace(source, 'worker=after, cpus=cpus, scheduler=sched)',
                   'worker=after, cpus=cpus, worker_before=before, cpus_before=cpus_before, scheduler=sched)')


def derive_isolate(source, constants):
    source = replace(source, 'import json\n', 'import hashlib\nimport json\nimport stat\n')
    source = prepend(source, '\nserver=Path(', '\n' + constants + FILE_CHECKS + ELF_CHECK + '\n')
    return replace(source, f'and sys.argv[4]==str(server/"{STOCK_IO}")', """and sys.argv[3:5]==["3",str(server/IOKERNEL)]
if os.environ.get('CALADAN_SHARE_CONTROL') != '1':
    raise ValueError('expected shared IAS opt-in')
candidate_identity(server/IOKERNEL)""")


def derive_record(source, constants):
    source = prepend(source, 'import json\n', 'import hashlib\n')
    source = prepend(source, '\nboot, pid, ticks =', '\n' + constants + FILE_CHECKS + ELF_CHECK + TASK_INFO + '\n')
    source = replace(source, f"expected = root / '{STOCK_IO}'", 'expected = root / IOKERNEL')
    source = replace(source, "assert (proc / 'exe').resolve(strict=True) == expected",
                     'stamp = candidate_identity(expected, proc)')
    source = replace(source, "(proc / 'stat').read_text().split()[21]",
                     "str(task_info(proc)['start_ticks'])", count=2)
    source = replace(source, 'os.sched_getaffinity(int(t.name))))',
                     '''os.sched_getaffinity(int(t.name))),
                           policy=os.sched_getscheduler(int(t.name)), **task_info(t))''')
    source = replace(source, 'threads=threads)))',
                     "threads=threads, pid=int(pid), start_ticks=ticks, opt_in=record['opt_in'])))")
    return replace(source, 'record = dict(boot=boot,', r"""candidate_identity(expected, proc, stamp)
opt_in = [os.fsdecode(item) for item in (proc/'environ').read_bytes().split(b'\0')
          if item.startswith(b'CALADAN_SHARE_CONTROL=')]
record = dict(sha256=CANDIDATE_SHA, opt_in=(opt_in == [SHARE_ENV]), boot=boot,""")


LOAD_HELPER = '''
import hashlib
import os
from pathlib import Path
import stat
import sys
''' + FILE_CHECKS + '''
path, digest = sys.argv[1:3]
source = pinned_bytes(Path(path), digest)
sys.argv = [path, *sys.argv[3:]]
exec(compile(source, path, 'exec'), {'__name__': '__main__', '__file__': path})
'''


def derive_starter(source, constants, isolate, record):
    startup = (f'\n{constants}ISOLATE_SHA = {sha(isolate)!r}\n'
               f'RECORD_SHA = {sha(record)!r}\nLOAD_HELPER = {LOAD_HELPER!r}\n'
               + FILE_CHECKS + ELF_CHECK + PLACEMENT + MANIFEST + '''

def helper_command(name, digest, *args):
    return ['/usr/bin/python3', '-I', '-c', LOAD_HELPER, str(root/'followup'/name), digest, *args]


def start_preflight(exe, cpus):
    if cpus != [2, 3, 4] or h['bdf'] != '0000:41:00.0':
        raise ValueError('unexpected CPU list or NIC')
    shared_manifest(root)
    for name, digest in [('isolate_shared.py', ISOLATE_SHA), ('record_shared.py', RECORD_SHA)]:
        pinned_bytes(root/'followup'/name, digest)
    return candidate_identity(exe)
''')
    source = prepend(source, 'import subprocess\n', 'import stat\n')
    source = prepend(source, '\nap = argparse.ArgumentParser()', startup + '\n')
    source = replace(source, "assert os.geteuid() == 0 and boot == h['boot']",
                     f"if sys.flags.optimize or not (os.geteuid() == 0 and boot == h['boot'] == {SERVER_BOOT!r}):\n"
                     "    raise ValueError('invalid starter environment')")
    source = replace(source, f"==root/'{STOCK_IO}':", '==root/IOKERNEL:')
    source = replace(source, """ticks=read(Path('/proc',pid,'stat')).split()[21]
summary=run('/usr/bin/python3',state_dir/'record-scheduler.py',boot,pid,ticks)""",
                     """ticks=str(task_info(Path('/proc',pid))['start_ticks'])
summary=run(*helper_command('record_shared.py',RECORD_SHA,boot,pid,ticks))""", spaces=16)
    source = replace(source, "        exe=lib/'iokerneld'", '        exe=root/IOKERNEL')
    source = replace(source, """             '/usr/bin/unshare','--mount','--propagation','private','/usr/bin/python3',str(state_dir/'isolated-scheduler.py'),
             '/usr/bin/taskset','-c',','.join(map(str,cpus[:2])),str(exe),""", """             '--setenv='+SHARE_ENV, '/usr/bin/unshare','--mount','--propagation','private',
             *helper_command('isolate_shared.py',ISOLATE_SHA),
             '/usr/bin/taskset','-c','3',str(exe),""")
    source = prepend(source, '        try:\n            assert args.launch_token is not None',
                     '        transferred = False\n')
    transfer = "with (state_dir/'address-transfer').open('x') as marker:marker.write(args.launch_token+'\\n')\n"
    delete = "run('ip','-4','addr','del',addr,'dev',dev)"
    source = replace(source, transfer + delete, """stamp = start_preflight(exe, cpus)
if time.time() >= 1796300100: raise RuntimeError('07:15 EST last launch cutoff')
marker_path = state_dir/'address-transfer'
marker = marker_path.open('x')
try:
    with marker:
        marker.write(args.launch_token+'\\n')
except BaseException:
    marker_path.unlink()
    raise
transferred = True
""" + delete, spaces=12)
    source = replace(source, 'assert f"sched: dataplane on {cpus[1]}, control on {cpus[0]}" in content,out',
                     "if re.findall(r'sched: dataplane on ([0-9]+), control on ([0-9]+)\\b',content)!=[('3','3')]:\n                raise ValueError('unexpected scheduler CPUs')")
    source = replace(source, "assert (proc/'exe').resolve(strict=True)==exe\n", """\
expected = cmd[cmd.index(str(exe)):]
candidate_identity(exe, proc, stamp)
scheduler = scheduler_sample(proc, exe, expected)
if tuple(scheduler['file_stamp']) != stamp:
    raise ValueError('candidate ELF changed')
""", spaces=12)
    source = replace(source, """\
threads={t.name:dict(comm=read(t/'comm'),cpus=sorted(os.sched_getaffinity(int(t.name)))) for t in (proc/'task').iterdir()}
receipt=dict(pid=pid,boot=boot,start_ticks=read(proc/'stat').split()[21],log=str(out),maps=maps,threads=threads,argv=cmd)
""", """ticks = str(scheduler['start_ticks'])
mapping = json.loads(run(*helper_command('record_shared.py',RECORD_SHA,boot,pid,ticks)))
scheduler = scheduler_sample(proc, exe, expected, scheduler)
threads = {tid: dict(name=row['comm'], affinity=row['cpus'], policy=os.SCHED_OTHER,
                     start_ticks=row['start_ticks'], cpu=row['cpu'])
           for tid, row in scheduler['threads'].items()}
if (mapping.get('pid') != pid or mapping.get('start_ticks') != ticks
        or mapping.get('opt_in') is not True or mapping.get('threads') != threads):
    raise ValueError('startup mapping mismatch')
receipt=dict(pid=pid,boot=boot,start_ticks=ticks,log=str(out),maps=maps,
             threads=scheduler['threads'],argv=cmd,scheduler=scheduler,mapping=mapping)
""", spaces=12)
    return replace(source, 'except BaseException:\n    return_address()\n    raise\n',
                   'except BaseException:\n    if transferred:\n        return_address()\n    elif args.launch_token is not None:\n        (state_dir/("cancelled-start-"+args.launch_token)).touch(mode=0o600,exist_ok=True)\n    raise\n', spaces=8)


def assignment(tree, name):
    targets = [n for n in ast.walk(tree) if isinstance(n, ast.Name)
               and n.id == name and isinstance(n.ctx, ast.Store)]
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(targets) == 1 and node.targets == targets:
            return node.value
    raise ValueError(f'expected one {name} assignment')


def scheduler_argv(tree, starter, mode):
    args = assignment(tree, 'IAS_ARGS')
    if not isinstance(args, ast.List) or not all(
            isinstance(item, ast.Constant) and isinstance(item.value, str) for item in args.elts):
        raise ValueError('invalid IAS_ARGS')
    argv = [item.value for item in args.elts]
    flags = (['no_hw_qdel'] if mode in ('slow50','fast10') else [])
    if mode != 'fast10':
        flags.append('noidlefastwake')
    if argv != ['ias', 'nobw', 'noht', *flags, 'numanode', '-1', '2,3,4', 'nicpci', '0000:41:00.0']:
        raise ValueError(f'unexpected worker IAS flags for {mode}')
    starter_args = ','.join(repr(word) for word in argv[:argv.index('2,3,4')])
    starter_args += ",','.join(map(str,cpus)),'nicpci',h['bdf']]"
    if starter.count(starter_args) != 1:
        raise ValueError(f'starter IAS flags disagree with worker for {mode}')
    return argv


def config_rows(config):
    return [line.split() for line in config.splitlines() if line.strip()]


def validate_worker_config(tree, be_delay):
    match assignment(tree, 'CONFIG'):
        case ast.JoinedStr(values=[ast.Constant(value='host_addr '),
                ast.FormattedValue(value=ast.Name(id='GUEST_IP'), conversion=-1, format_spec=None),
                ast.Constant(value=tail)]):
            rows = config_rows('host_addr {GUEST_IP}' + tail)
        case _:
            raise ValueError('unsupported worker CONFIG declaration')
    delay = 'runtime_qdelay_us'
    if [row for row in rows if row[0] != delay] != config_rows(
            STOCK_CONFIG.format('{GUEST_IP}', 0, 'be') + 'enable_directpath qs\n'):
        raise ValueError('worker config mismatch')
    delays = [row[1:] for row in rows if row[0] == delay]
    if (delays or [['10']]) != [[str(be_delay)]]:
        raise ValueError('worker delay mismatch')


def render(mode, digest, sources, *, be_delay=10):
    if type(mode) is not str or mode not in MODE_DELAY:
        raise ValueError(f'unknown mode: {mode!r}')
    if not isinstance(digest, str) or re.fullmatch(r'[0-9a-f]{64}', digest) is None:
        raise ValueError('invalid candidate SHA-256')
    if type(be_delay) is not int or be_delay not in (1, 10):
        raise ValueError('BE delay must be 1 or 10')
    if set(sources) != {'host', 'service', 'worker', 'starter', 'isolate', 'record'}:
        raise ValueError('invalid template set')
    if sha(sources['host']) != HOST_SHA:
        raise ValueError('stock host digest mismatch')
    tree = ast.parse(sources['worker'])
    validate_worker_config(tree, be_delay)
    argv = scheduler_argv(tree, sources['starter'], mode)
    constants = (f"IOKERNEL = 'followup/shared-control/{digest}/iokerneld'\n"
                 f'CANDIDATE_SHA = {digest!r}\nSHARE_ENV = {SHARE_ENV!r}\n')
    base = derive_host(sources['host'], constants)
    isolate = derive_isolate(sources['isolate'], constants)
    record = derive_record(sources['record'], constants)
    return {
        'host_sharedbase.py': base,
        'host_shared.py': derive_service(sources['service'], mode, argv, constants),
        f'guest_file_shared_{be_delay}.py': derive_worker(sources['worker'], base),
        'start_shared.py': derive_starter(sources['starter'], constants, isolate, record),
        'isolate_shared.py': isolate,
        'record_shared.py': record,
    }
