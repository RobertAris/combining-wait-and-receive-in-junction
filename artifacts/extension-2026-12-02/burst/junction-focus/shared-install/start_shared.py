"""Run on an identified experiment host. Capture original state and restore on the same boot."""
import argparse
from datetime import datetime, timezone
import hashlib
import fcntl
import sys
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time

IOKERNEL = 'followup/shared-control/ab3c05a7252b182f3298d6e2278845a082d90d7359696cad4be977e1f059d4fd/iokerneld'
CANDIDATE_SHA = 'ab3c05a7252b182f3298d6e2278845a082d90d7359696cad4be977e1f059d4fd'
SHARE_ENV = 'CALADAN_SHARE_CONTROL=1'
ISOLATE_SHA = '23b75d6ace4d53cf11b11c3468b4c52f33bd701f22f0d9d396d40cb90c253feb'
RECORD_SHA = 'f78340d4a8183ec345c462cb57a060d27567e40359e32f6d8ef0fdcc21732747'
LOAD_HELPER = "\nimport hashlib\nimport os\nfrom pathlib import Path\nimport stat\nimport sys\n\ndef file_stamp(info):\n    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)\n\n\ndef pinned_bytes(path, digest=None, *, elf=False, live=None):\n    if path.resolve(strict=True) != path:\n        raise ValueError(f'unexpected staged path: {path}')\n    target = live if live is not None else path\n    flags = os.O_RDONLY | os.O_NONBLOCK\n    if live is None:\n        flags |= os.O_NOFOLLOW\n    with os.fdopen(os.open(target, flags), 'rb') as stream:\n        before = os.fstat(stream.fileno())\n        if not stat.S_ISREG(before.st_mode):\n            raise ValueError(f'non-regular file: {target}')\n        if elf:\n            if stream.read(4) != b'\\x7fELF':\n                raise ValueError(f'invalid ELF: {target}')\n            stream.seek(0)\n            data = None\n            actual = hashlib.file_digest(stream, 'sha256').hexdigest()\n        else:\n            data = stream.read(128 * 1024 + 1)\n            if len(data) > 128 * 1024:\n                raise ValueError(f'oversized staged input: {path}')\n            actual = hashlib.sha256(data).hexdigest()\n        stamp = file_stamp(before)\n        if (file_stamp(os.fstat(stream.fileno())) != stamp\n                or path.resolve(strict=True) != path or file_stamp(path.stat()) != stamp):\n            raise ValueError(f'staged file changed: {path}')\n        if digest is not None and actual != digest:\n            raise ValueError(f'bad staged digest: {target}')\n    return stamp if elf else data\n\npath, digest = sys.argv[1:3]\nsource = pinned_bytes(Path(path), digest)\nsys.argv = [path, *sys.argv[3:]]\nexec(compile(source, path, 'exec'), {'__name__': '__main__', '__file__': path})\n"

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


def helper_command(name, digest, *args):
    return ['/usr/bin/python3', '-I', '-c', LOAD_HELPER, str(root/'followup'/name), digest, *args]


def start_preflight(exe, cpus):
    if cpus != [2, 3, 4] or h['bdf'] != '0000:41:00.0':
        raise ValueError('unexpected CPU list or NIC')
    shared_manifest(root)
    for name, digest in [('isolate_shared.py', ISOLATE_SHA), ('record_shared.py', RECORD_SHA)]:
        pinned_bytes(root/'followup'/name, digest)
    return candidate_identity(exe)


ap = argparse.ArgumentParser()
ap.add_argument('action', choices=['arm', 'setup', 'start', 'return-address', 'undo-setup', 'clean'])
ap.add_argument('placement', type=Path)
ap.add_argument('role', choices=['server', 'client'])
ap.add_argument('--launch-token')
args = ap.parse_args()
if args.action != 'start' or args.role != 'server' or args.launch_token is None:
    raise ValueError('this existing-parameter variant only starts the owned IAS unit')
if args.launch_token is not None:assert re.fullmatch(r'[0-9a-f]{32}',args.launch_token)
hosts = json.loads(args.placement.read_text())
h = hosts[args.role]
state_dir = Path('/run/junction-dec02-extra-329924')
root = Path(h['root'])
evidence = root/'evidence'
boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
if sys.flags.optimize or not (os.geteuid() == 0 and boot == h['boot'] == '55c9e9ad-ad82-4822-b0e4-807c6e312591'):
    raise ValueError('invalid starter environment')
assert root == Path('/users/jahnke/junction-dec02-stretch-329924')/args.role
unit = 'junction-physical-dec02-extra-329924'
rollback = 'junction-restore-dec02-extra-329924'
sysctls = {'kernel.shm_rmid_forced':'1','kernel.shmmax':'18446744073692774399',
           'vm.hugetlb_shm_group':'27','vm.max_map_count':'16777216','net.core.somaxconn':'3072'}
pages = sorted(Path('/sys/devices/system/node').glob('node*/hugepages/hugepages-2048kB/nr_hugepages'))
thp = Path('/sys/kernel/mm/transparent_hugepage/enabled')
dev = h['logical_interface']
addr = h['ipv4']+'/'+str(h['prefixlen'])
driver = Path('/sys/class/net')/h['lower_interface']/'device'
mgmt = Path('/sys/class/net')/h['management_iface']/'device'

def read(path):
    return path.read_text().strip()

def run(*cmd, check=True):
    result = subprocess.run([str(x) for x in cmd],capture_output=True,text=True,check=False)
    if check and result.returncode:
        raise RuntimeError(f'{cmd} exit {result.returncode}: {result.stdout} {result.stderr}')
    return result.stdout.strip()

def exclusive_json(path, item):
    with path.open('x') as stream:
        json.dump(item,stream,indent=2)
        stream.write('\n')

def log_json(name, item):
    exclusive_json(evidence/(name+'-'+str(time.time_ns())+'.json'),item)

def module_loaded(name):
    return (Path('/sys/module')/name).is_dir()

def thp_mode():
    return re.search(r'\[(\w+)\]',read(thp)).group(1)

def verify_link():
    assert driver.resolve(strict=True).name == h['bdf']
    assert mgmt.resolve(strict=True).name == h['management_bdf'] != h['bdf']
    assert dev != h['management_iface']
    route=json.loads(run('ip','-j','-4','route','get',h['management_peer']))[0]
    assert route['dev']==h['management_iface']
    assert read(Path('/sys/class/net')/dev/'address').lower()==h['data_mac'].lower()

def host_addrs():
    interfaces=json.loads(run('ip','-j','addr','show','dev',dev))
    assert len(interfaces)==1 and interfaces[0]['ifname']==dev
    return [item for item in interfaces[0].get('addr_info',[]) if item['family']=='inet']

def original_state():
    return dict(boot=boot,sysctls={k:run('sysctl','-n',k) for k in sysctls},
                modules={k:module_loaded(k) for k in ['ksched','fake_idle','msr']},
                pages={str(k):read(k) for k in pages},
                surplus={str(k):read(k.with_name('surplus_hugepages')) for k in pages},
                page_inodes={p.name:[p.stat().st_dev,p.stat().st_ino] for p in Path('/dev/hugepages').iterdir()},
                page_backing=[p.name for p in sorted(Path('/dev/hugepages').glob('*'))],
                cpuidle=read(Path('/sys/devices/system/cpu/cpuidle/current_driver')),thp=thp_mode(),device=os.path.lexists('/dev/ksched'),
                addresses=host_addrs(),routes=json.loads(run('ip','-j','-4','route','show','dev',dev)),
                meminfo=read(Path('/proc/meminfo')),driver=driver.resolve().name)

def require_idle_workload():
    if run('pgrep','-x','junction_run',check=False):
        raise RuntimeError('wait for the live Junction guest before changing host state')
    names={'echo_client.py','fast_client.py','calibration_peer.py','observe_server.py'}
    files={os.fsencode(Path(str(root)+suffix)/'bench'/name) for suffix in ('','-profile') for name in names}
    for proc in Path('/proc').iterdir():
        if not proc.name.isdecimal():continue
        try:argv=(proc/'cmdline').read_bytes().split(b'\0')
        except (FileNotFoundError,ProcessLookupError):continue
        if files.intersection(argv):
            raise RuntimeError('wait for the experiment traffic or accounting process '+proc.name)

def return_address():
    if args.launch_token is not None:
        # A reconciling SSH connection can reach the lock before the delayed launch.
        # The boot-scoped token remains cancelled even if the transfer marker was never created.
        (state_dir/('cancelled-start-'+args.launch_token)).touch(mode=0o600,exist_ok=True)
    marker=state_dir/'address-transfer'
    if not marker.exists():return
    if args.launch_token is not None and marker.read_text().strip()!=args.launch_token:
        return
    require_idle_workload()
    active=run('systemctl','is-active',unit,check=False)
    if active in ('active','activating','deactivating'):
        pid=None
        try:
            pid=run('systemctl','show',unit,'--property=MainPID','--value')
            if pid.isdecimal() and int(pid)>0 and Path('/proc',pid,'exe').resolve()==root/IOKERNEL:
                ticks=str(task_info(Path('/proc',pid))['start_ticks'])
                summary=run(*helper_command('record_shared.py',RECORD_SHA,boot,pid,ticks))
                log_json('final-live-mapping',json.loads(summary))
        except Exception as exc:
            print('final mapping capture failed: '+repr(exc),file=sys.stderr,flush=True)
            try:log_json('final-mapping-error',dict(pid=pid,error=repr(exc),boot=boot))
            except OSError:pass
        try:run('systemctl','stop',unit)
        except RuntimeError:
            if run('systemctl','is-active',unit,check=False) not in ('inactive','failed','unknown'):
                raise
    if run('pgrep','-x','iokerneld',check=False):
        raise RuntimeError('another scheduler owns the device')
    original=json.loads((state_dir/'original.json').read_text())
    item=next(x for x in original['addresses'] if x['local']==h['ipv4'])
    actual=[x for x in host_addrs() if x['local']==h['ipv4']]
    if not actual:
        command=['ip','-4','addr','add',addr]
        if item.get('broadcast'):command+=['broadcast',item['broadcast']]
        run(*command,'dev',dev)
    assert host_addrs()==original['addresses'],(host_addrs(),original['addresses'])
    routes=json.loads(run('ip','-j','-4','route','show','dev',dev))
    assert routes==original['routes'],(routes,original['routes'])
    (state_dir/'address-transfer').unlink()
    log_json('address-returned',host_addrs())

verify_link()
state_dir.mkdir(mode=0o700,exist_ok=True)
if args.action in ('start','return-address','clean','setup','undo-setup'):
    transition_lock=(state_dir/'transition.lock').open('a')
    fcntl.flock(transition_lock,fcntl.LOCK_EX)
expiry=datetime.fromisoformat('2026-12-03T08:00:00-05:00').timestamp()
for peer in hosts.values():
    if peer.get('expires'):
        expiry=min(expiry,datetime.fromisoformat(peer['expires'].replace('Z','+00:00')).timestamp())

if args.action=='arm':
    assert time.time()<expiry-1200
    # The timed cleanup only reads root-owned code and configuration in /run.
    for source,target in [(Path(__file__),'host-lifecycle.py'),(args.placement,'placement.json'),
                           (root/'cpu-policy.py','cpu-policy.py')]:
        run('install','-o','root','-g','root','-m','600',source,state_dir/target)
    if args.role=='server':
        for helper in ('record-scheduler.py','isolated-scheduler.py'):
            run('install','-o','root','-g','root','-m','600',root/helper,state_dir/helper)
    if args.role=='server':
        prior=root/'prior-page-inodes.json'
        assert hashlib.sha256(prior.read_bytes()).hexdigest()=='31f6b7cb0266812cb309a1222e85a33462fabaf565f7cb9a6bee2792f1fed299'
        old_inodes=json.loads(prior.read_text())
        assert original_state()['page_inodes']==old_inodes and len(old_inodes)==34
    if not (state_dir/'original.json').exists():
        before=original_state()
        exclusive_json(state_dir/'original.json',before)
        log_json('original',before)
    assert json.loads((state_dir/'original.json').read_text())['boot']==boot
    if run('systemctl','is-active',rollback+'.timer',check=False)!='active':
        seconds=int(expiry-time.time()-15*60)
        assert seconds>60
        run('systemd-run','--unit='+rollback,'--on-active='+str(seconds)+'s',
            '--timer-property=AccuracySec=5s','--property=Restart=on-failure','--property=RestartSec=15s','--property=StartLimitIntervalSec=0','/usr/bin/python3',state_dir/'host-lifecycle.py',
            'clean',state_dir/'placement.json',args.role)
    print(run('systemctl','show',rollback+'.timer','-p','ActiveState','-p','NextElapseUSecMonotonic'))
elif args.action in ('clean','undo-setup'):
    require_idle_workload()
    before=json.loads((state_dir/'original.json').read_text())
    assert before['boot']==boot
    errors=[]
    retirement={}
    def step(label, work):
        try:work()
        except Exception as exc:errors.append({'step':label,'error':repr(exc)})
    def restore_module(name):
        if before['modules'][name] or not module_loaded(name):return
        module=Path('/sys/module')/name
        if name in ('ksched','fake_idle'):
            expected=run('modinfo','-F','srcversion',root/'kernel-setup/ksched'/(name+'.ko'))
            assert expected and expected==read(module/'srcversion')
        if name=='fake_idle':
            unload=Path('/sys/fake_idle/unload')
            if read(unload)=='loaded':
                assert read(Path('/sys/devices/system/cpu/cpuidle/current_driver'))=='fake_idle'
                unload.write_text('1\n')
            assert read(unload)=='unloaded'
        assert read(module/'refcnt')=='0'
        run('rmmod',name)
    def restore_device():
        node=Path('/dev/ksched')
        if before['device'] or not node.exists():return
        assert not node.is_symlink() and not module_loaded('ksched') and node.is_char_device()
        assert (os.major(node.stat().st_rdev),os.minor(node.stat().st_rdev))==(280,0)
        node.unlink()
    def restore_pages(p):
        old_target=int(before['pages'][str(p)])-int(before['surplus'][str(p)])
        p.write_text(str(old_target)+'\n')
        assert int(read(p))-int(read(p.with_name('surplus_hugepages')))==old_target
    def sys_back(k,v):
        assert run('sysctl','-n',k) in (sysctls[k],v)
        run('sysctl','-w',k+'='+v)
    if args.role=='server':
        (state_dir/'setup-ready').unlink(missing_ok=True)
        step('address',return_address)
        if (state_dir/'setup-intent').exists():
            live=bool(run('pgrep','-x','iokerneld',check=False) or run('pgrep','-x','junction_run',check=False))
            if live:errors.append({'step':'setup','error':'scheduler or guest remains active'})
            else:
                def verify_host_backing():
                    actual={p.name:[p.stat().st_dev,p.stat().st_ino] for p in Path('/dev/hugepages').iterdir()}
                    assert actual==before['page_inodes'], (actual,before['page_inodes'])
                step('preserved host page identities',verify_host_backing)
                for name in ('ksched','fake_idle','msr'):step(name,lambda:restore_module(name))
                step('device',restore_device)
                for p in pages:step(str(p),lambda:restore_pages(p))
                step('THP',lambda:thp.write_text(before['thp']+'\n'))
                for k,v in before['sysctls'].items():step(k,lambda:sys_back(k,v))
                after=original_state()
                errors.extend({'step':key,'error':'verification mismatch'} for key in ('sysctls','modules','thp','device','cpuidle') if after[key]!=before[key])
                log_json('post-setup-cleanup',after)
    if args.action=='clean':
        step('CPU configuration',lambda:run('/usr/bin/python3',state_dir/'cpu-policy.py','verify',root,boot,*h['all_policy_cpus']))
    final=original_state()
    verified = ('addresses', 'routes', 'pages', 'surplus', 'page_backing', 'page_inodes', 'sysctls',
                'modules', 'device', 'cpuidle', 'thp', 'driver')
    errors.extend({'step':key, 'error':'verification mismatch', 'expected':before[key],
                   'observed':final[key]} for key in verified if final[key]!=before[key])
    if not errors and args.role=='server':
        (state_dir/'setup-intent').unlink(missing_ok=True)
    label='restoration' if args.action=='clean' else 'setup-rollback'
    outcome='incomplete' if errors else 'complete'
    log_json(label+'-'+outcome,dict(boot=boot,utc=datetime.now(timezone.utc).isoformat(),observed=final,errors=errors,retained=sorted(retirement.get('retained',[]))))
    if errors:raise RuntimeError(errors)
    if args.action=='clean':print(json.dumps(dict(boot=boot,restoration=outcome,retained=sorted(retirement.get('retained',[])))))
elif args.action=='return-address':
    assert args.role=='server'
    return_address()
else:
    assert args.role=='server' and time.time()<expiry-2400
    assert run('systemctl','is-active',rollback+'.timer')=='active'
    original=json.loads((state_dir/'original.json').read_text())
    assert original['boot']==boot
    assert not run('pgrep','-x','iokerneld',check=False)
    assert not run('pgrep','-x','junction_run',check=False)
    if args.action=='setup':
        assert not original['modules']['ksched'] and not original['device']
        assert not (state_dir/'setup-intent').exists()
        assert sum(5192*2048 for _ in pages)<int(re.search(r'MemAvailable:\s+(\d+)',read(Path('/proc/meminfo'))).group(1))
        (state_dir/'setup-intent').touch(exist_ok=False)
        try:
            logfile=evidence/('setup-'+str(time.time_ns())+'.log')
            with logfile.open('x') as f:
                subprocess.run(['bash',root/'kernel-setup/scripts/setup_machine.sh','nouintr'],stdout=f,stderr=subprocess.STDOUT,check=True)
            after=original_state()
            log_json('configured',after)
            assert after['sysctls']==sysctls and after['modules']['ksched'] and after['device']
            if original['cpuidle']=='none':
                assert after['modules']['fake_idle'] and after['cpuidle']=='fake_idle'
                assert read(Path('/sys/fake_idle/unload'))=='loaded'
            ksched_dev=Path('/dev/ksched')
            assert ksched_dev.is_char_device() and not ksched_dev.is_symlink()
            assert (os.major(ksched_dev.stat().st_rdev),os.minor(ksched_dev.stat().st_rdev))==(280,0)
            for module in ('ksched','fake_idle'):
                if after['modules'][module] and not original['modules'][module]:
                    source_version=run('modinfo','-F','srcversion',root/'kernel-setup/ksched'/(module+'.ko'))
                    assert source_version and source_version==read(Path('/sys/module')/module/'srcversion')
            assert after['thp']=='madvise' and all(int(v)==5192 for v in after['pages'].values())
            (state_dir/'setup-ready').touch(exist_ok=False)
        except BaseException:
            # An incomplete module/sysctl install must release its owned changes
            # now. The original CPU controls stay in force for a same-boot retry.
            transition_lock.close()  # child takes the transition lock for rollback
            result=subprocess.run(['/usr/bin/python3',state_dir/'host-lifecycle.py','undo-setup',
                                   state_dir/'placement.json','server'],capture_output=True,text=True)
            log_json('setup-failure-rollback',dict(exit=result.returncode,out=result.stdout,err=result.stderr))
            if result.returncode:raise RuntimeError('setup failed and requires rollback inspection: '+result.stderr)
            raise
    else:
        run('/usr/bin/python3',state_dir/'cpu-policy.py','verify',root,boot,*h['all_policy_cpus'])
        assert (state_dir/'setup-ready').is_file() and (root/'evidence/stage-complete').is_file()
        assert h['vlan'] is None and driver.joinpath('driver').resolve(strict=True).name=='mlx5_core'
        assert h['logical_interface']==h['lower_interface'] and h['bdf']!=h['management_bdf']
        nics=sorted(p.name for p in driver.joinpath('net').iterdir())
        assert nics==[dev],nics
        net=Path('/sys/class/net')/dev
        assert not list(net.glob('upper_*')) and not (net/'master').exists(),dev
        assert [v['local'] for v in host_addrs()]==[h['ipv4']]
        primary=original['addresses'][0]
        assert primary.get('scope')=='global' and primary.get('label',dev)==dev and not primary.get('dynamic')
        assert primary.get('valid_life_time',4294967295)==4294967295 and primary.get('preferred_life_time',4294967295)==4294967295
        assert not primary.get('noprefixroute') and 'metric' not in primary
        assert len(original['routes'])==1 and all(x.get('protocol')=='kernel' and not x.get('metric') for x in original['routes']),original['routes']
        cpus=h['cpus']
        lib=root/'baseline/lib/caladan'
        out=evidence/('scheduler-'+str(time.time_ns())+'.log')
        exe=root/IOKERNEL
        cmd=['systemd-run','--collect','--unit='+unit,'--property=RuntimeMaxSec='+str(int(expiry-time.time()-18*60)),
             '--property=KillMode=control-group','--property=TimeoutStopSec=15s','--property=LimitMEMLOCK=infinity',
             '--property=KillSignal=SIGINT','--property=StandardOutput=append:'+str(out),
             '--property=StandardError=append:'+str(out),'--setenv=LD_LIBRARY_PATH='+str(lib/'rdma-core/build/lib'),
             '--setenv='+SHARE_ENV, '/usr/bin/unshare','--mount','--propagation','private',
             *helper_command('isolate_shared.py',ISOLATE_SHA),
             '/usr/bin/taskset','-c','3',str(exe),
             'ias','nobw','noht','noidlefastwake','numanode','-1',','.join(map(str,cpus)),'nicpci',h['bdf']]
        transferred = False
        try:
            assert args.launch_token is not None
            if (state_dir/('cancelled-start-'+args.launch_token)).exists():
                raise RuntimeError('this scheduler start was cancelled during SSH reconciliation')
            if time.time() >= 1796300100: raise RuntimeError('07:15 EST last launch cutoff')
            stamp = start_preflight(exe, cpus)
            if time.time() >= 1796300100: raise RuntimeError('07:15 EST last launch cutoff')
            marker_path = state_dir/'address-transfer'
            marker = marker_path.open('x')
            try:
                with marker:
                    marker.write(args.launch_token+'\n')
            except BaseException:
                marker_path.unlink()
                raise
            transferred = True
            run('ip','-4','addr','del',addr,'dev',dev)
            assert not host_addrs()
            if time.time() >= 1796300100: raise RuntimeError('07:15 EST last launch cutoff')
            run(*cmd)
            for _ in range(160):
                if out.exists() and 'running dataplan' in read(out):break
                if run('systemctl','is-active',unit,check=False) not in ('active','activating'):break
                time.sleep(0.25)
            content=read(out)
            assert 'running dataplan' in content and ('net_mlx5' in content or 'mlx5_pci' in content),out
            assert re.search(r'dpdk: driver: (net_mlx5|mlx5_pci) port 0 MAC: '+re.escape(h['data_mac'].lower().replace(':',' ')), content,re.IGNORECASE),out
            if re.findall(r'sched: dataplane on ([0-9]+), control on ([0-9]+)\b',content)!=[('3','3')]:
                raise ValueError('unexpected scheduler CPUs')
            assert f"main: core {cpus[1]} running dataplane" in content,out
            pid=int(run('systemctl','show',unit,'--property=MainPID','--value'))
            proc=Path('/proc')/str(pid)
            expected = cmd[cmd.index(str(exe)):]
            candidate_identity(exe, proc, stamp)
            scheduler = scheduler_sample(proc, exe, expected)
            if tuple(scheduler['file_stamp']) != stamp:
                raise ValueError('candidate ELF changed')
            maps=sorted({row.split()[-1] for row in read(proc/'maps').splitlines() if any(x in row for x in ('libibverbs','libmlx5','libmana'))})
            assert all(any(str(lib/'rdma-core/build/lib'/m) in path for path in maps) for m in ('libibverbs','libmlx5','libmana'))
            ticks = str(scheduler['start_ticks'])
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
            log_json('scheduler-witness',receipt)
            print(json.dumps(receipt))
        except BaseException:
            if transferred:
                return_address()
            elif args.launch_token is not None:
                (state_dir/("cancelled-start-"+args.launch_token)).touch(mode=0o600,exist_ok=True)
            raise
