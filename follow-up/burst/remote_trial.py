"""Drive the registered Memcached comparisons and retain failed attempts."""
import contextlib
import csv
import datetime
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from itertools import zip_longest
from pathlib import Path

repo = Path(__file__).resolve().parents[2]
ops = repo / 'artifacts/extension-2026-12-02/operations'
raw = ops.parent / 'burst'
LAUNCH_AT = datetime.datetime.fromisoformat('2026-12-03T07:15:00-05:00').timestamp()
STOP_AT = datetime.datetime.fromisoformat('2026-12-03T07:30:00-05:00').timestamp()
REMOTE_ERRORS = (OSError, ValueError, KeyError, subprocess.SubprocessError)
BOOTS = ('55c9e9ad-ad82-4822-b0e4-807c6e312591', '02ba7db3-2e78-4005-91de-e9711f73217c')
SCHEDULE_HEADER = ('ordinal', 'cycle', 'arm', 'position', 'conn', 'offset_ns', 'key')
RAW_HEADER = SCHEDULE_HEADER + ('intended_ns', 'release_ns', 'write_ns', 'completion_ns', 'status')


def dump(path, body):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as f:
        pending = Path(f.name)
        try:
            json.dump(body, f, indent=2)
            f.write('\n')
            f.close()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def regular(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError(f'expected a regular file: {path}')
    return os.fdopen(fd, 'rb')


with regular(ops / 'current-placement.json') as receipt:
    placement = json.load(receipt)
server = placement['server']
client = placement['client']
svcroot = server['root'] + '/followup'
clroot = client['root'] + '/followup'


def sha(path):
    with regular(path) as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def ssh(h, args):
    controls = Path('/tmp') / f'junction-controls-{os.getuid()}-329924'
    controls.mkdir(mode=0o700, exist_ok=True)
    st = controls.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError('unexpected ownership or mode on SSH control directory')
    return ['ssh', '-T', '-oBatchMode=yes', '-oConnectTimeout=8', '-oControlMaster=auto',
            '-oControlPersist=180', '-oControlPath=' + str(controls / '%C'), '-oLogLevel=ERROR',
            '-oServerAliveInterval=5', '-oServerAliveCountMax=2', h['ssh'],
            shlex.join(list(map(str, args)))]


def get(h, args, timeout=25):
    result = subprocess.run(ssh(h, args), capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise subprocess.CalledProcessError(result.returncode, result.args,
                                            output=result.stdout + result.stderr, stderr=result.stderr)
    if result.stderr:
        folder = raw / 'ssh-diagnostics'
        folder.mkdir(exist_ok=True)
        with (folder / (str(time.time_ns()) + '-' + uuid.uuid4().hex + '.txt')).open('x') as f:
            f.write(h['node'] + '\n' + result.stderr)
    return result.stdout


def check_live():
    if not (ops / 'original-physical-finished.json').exists():
        raise RuntimeError('original physical trials still own the pair')
    if time.time() >= LAUNCH_AT:
        raise RuntimeError('no new workload after 07:15 ET')
    for host, boot in zip((server, client), BOOTS):
        observed = get(host, ['cat', '/proc/sys/kernel/random/boot_id']).strip()
        if observed != boot or host['boot'] != boot:
            raise RuntimeError(f'wrong boot on {host["ssh"]}: {observed}')


def reserve_case(name):
    if not re.fullmatch('[a-z0-9][a-z0-9_-]{1,64}', name):
        raise ValueError(name)
    dest = raw / 'trials' / name
    dest.mkdir(mode=0o700, parents=True, exist_ok=False)
    return dest


def stats(port, settings=False, timeout=7):
    args = ['python3', clroot + '/mc_stats.py', server['ipv4'], str(port)]
    if settings:
        args.append('--settings')
    return json.loads(get(client, args, timeout=timeout))


def capture_role(h, remote, destination):
    with destination.open('xb') as f:
        subprocess.run(ssh(h, ['sudo', '-n', 'tar', 'czf', '-', '-C', remote, '.']),
                       stdout=f, check=True, timeout=120)


def verified_receipt(data, stack, ident, port, threads, token):
    expected = dict(stack=stack, instance=ident, port=port, threads=threads,
                    boot=server['boot'], launch_token=token)
    if any(data[key] != value for key, value in expected.items()):
        raise ValueError('server verification receipt refers to a different launch')
    if stack == 'junction' and data.get('mapping_scope') != 'junction_guest':
        raise ValueError('server verification receipt lacks Junction guest mapping evidence')
    pid = data['pid']
    if type(pid) is not int or pid <= 0:
        raise ValueError('invalid server PID in verification receipt')
    elf = data['server_elf_sha256']
    event = data['libevent_sha256']
    runtime = data['runtime_sha256'] if stack == 'junction' else elf
    if (not all(isinstance(digest, str) and re.fullmatch('[0-9a-f]{64}', digest)
                for digest in (elf, event, runtime))
            or data['exe']['sha256'] != runtime
            or data['mapped']['memcached']['sha256'] != elf
            or data['mapped']['libevent']['sha256'] != event):
        raise ValueError('invalid software identities in verification receipt')
    return pid


def wait_ready(proc, remote, stack, ident, port, threads, token):
    deadline = time.monotonic() + 25
    last_error = None

    def budget():
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError('readiness deadline elapsed')
        return min(7, left)

    while proc.poll() is None:
        try:
            receipt = json.loads(get(server, ['sudo', '-n', 'cat', remote + '/verified-server.json'],
                                     timeout=budget()))
            pid = verified_receipt(receipt, stack, ident, port, threads, token)
            observed = stats(port, timeout=budget())
            settings = stats(port, True, timeout=budget())
            budget()
            if not observed['version'] or int(settings['num_threads']) != threads or int(settings['tcpport']) != port:
                raise ValueError('server stats/settings do not match the expected service')
            if stack == 'linux' and int(observed['pid']) != pid:
                raise ValueError('external Linux stats PID does not match the verified child')
            if proc.poll() is None:
                return receipt, observed, settings
        except REMOTE_ERRORS as exc:
            last_error = exc
            if time.monotonic() >= deadline:
                raise RuntimeError(f'{ident} readiness failed: {exc}') from exc
            time.sleep(min(.25, max(0, deadline - time.monotonic())))
    raise RuntimeError(ident + ' server terminated before readiness') from last_error


stop_owned = r"""
import json, os, stat, sys
from pathlib import Path
folder, token, boot = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
if Path('/proc/sys/kernel/random/boot_id').read_text().strip() != boot:
    raise SystemExit('wrong server boot')
fd = os.open(folder / 'launch.json', os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
with os.fdopen(fd, 'rb') as f:
    if not stat.S_ISREG(os.fstat(f.fileno()).st_mode) or json.load(f)['launch_token'] != token:
        raise SystemExit('service launch does not belong to this controller')
if sys.argv[4] == 'stop':
    try:
        with (folder / 'STOP').open('x'):
            pass
    except FileExistsError:
        pass
"""


def wait_controller(proc):
    try:
        return proc.wait(timeout=18)
    except subprocess.TimeoutExpired:
        proc.terminate()
    try:
        return proc.wait(timeout=12)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            return proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            return None


@contextlib.contextmanager
def service(stack, ident, port, seconds=660, cpu=4, control_port=42, threads=1, linux_scheduler=None, junction_profile=None):
    if linux_scheduler is not None and (stack!='linux' or linux_scheduler not in ('rr','other','packed')):
        raise ValueError('unknown Linux foreground policy')
    check_live()
    if not re.fullmatch(r'[A-Za-z0-9][a-zA-Z0-9_-]{1,75}', ident):
        raise ValueError(ident)
    dest = raw / 'services' / ident
    dest.mkdir(mode=0o700, exist_ok=False, parents=True)
    remote = svcroot + '/services/' + ident
    token = uuid.uuid4().hex
    if linux_scheduler=='packed' and (cpu not in (4,5,6,7) or threads!=1):
        raise ValueError('invalid packed service placement')
    script = {None:'host_service.py','rr':'host_policy.py','other':'host_policy.py','packed':'host_packed.py'}[linux_scheduler]
    if junction_profile is not None:
        if stack!='junction' or linux_scheduler is not None or junction_profile not in ('fast10','slow10','slow20','slow50','slow65','slow80','slow90','slow100','slow120','slow150','hw50','hw65','hw80','hw90','hw100','hw120','shared','smt','twocore','stockmask','usr_stock','usr_native','usr_diagnostic'):
            raise ValueError('invalid Junction foreground policy')
        script='host_'+junction_profile+'.py'
        if junction_profile.startswith('usr_'):
            mode=junction_profile.removeprefix('usr_')
            spec=json.loads((ops.parent/'memcached-waitrecv/deployment/installed.json').read_text())
            script=spec['scripts'][mode]
            if script!=f'host_usr_{mode}_{spec["profiles"][mode][:16]}.py':raise ValueError('unexpected cache study supervisor')
    args = ['sudo', '-n', 'taskset', '-c', '0', 'python3', svcroot + '/' + script,
            stack, ident, str(port), str(seconds), '--cpu', str(cpu),
            '--control-port', str(control_port), '--threads', str(threads),
            '--launch-token', token]
    if linux_scheduler is not None:
        args += ['--foreground-policy', 'other' if linux_scheduler=='packed' else linux_scheduler]
    dump(dest / 'command.json', args)
    with (dest / 'supervisor.log').open('x') as log:
        proc = subprocess.Popen(ssh(server, args), stdout=log, stderr=subprocess.STDOUT)
        ready = False
        error = None
        try:
            receipt, observed, settings = wait_ready(proc, remote, stack, ident, port, threads, token)
            dump(dest / 'verified-server.json', receipt)
            dump(dest / 'start-stats.json', observed)
            dump(dest / 'settings.json', settings)
            ready = True
            yield dest
        except BaseException as exc:
            error = str(exc)
            raise
        finally:
            issues = {}
            end_stats_error = None
            if ready and proc.poll() is None:
                try:
                    end_stats = stats(port)
                    if stack == 'linux' and int(end_stats['pid']) != receipt['pid']:
                        raise ValueError('end stats PID changed')
                    dump(dest / 'end-stats.json', end_stats)
                except REMOTE_ERRORS as exc:
                    end_stats_error = str(exc)
            owned = False
            try:
                action = 'stop' if proc.poll() is None else 'inspect'
                get(server, ['sudo', '-n', 'python3', '-c', stop_owned,
                             remote, token, server['boot'], action], timeout=8)
                owned = True
            except REMOTE_ERRORS as exc:
                issues['custody'] = str(exc)
            rc = wait_controller(proc)
            if owned:
                try:
                    capture_role(server, remote, dest / 'host.tar.gz')
                except REMOTE_ERRORS as exc:
                    issues['capture'] = str(exc)
            dump(dest / 'controller-end.json', dict(exit=rc, end=time.time(), ready=ready,
                                                   error=error, issues=issues))
            if end_stats_error:
                (dest / 'end-stats-error.txt').write_text(end_stats_error)
            if error is None and (rc != 0 or issues):
                raise RuntimeError('service shutdown or capture failed, inspect ' + str(dest))


def schedule(path, seed, n, gap, near, spacing=50, speed=1.0):
    subprocess.run([sys.executable, str(repo / 'follow-up/burst/make_schedule.py'), str(path),
                    '--seed', str(seed), '--cycles-per-arm', str(n), '--gap-us', str(gap),
                    '--near-us', str(near), '--spacing-us', str(spacing)],
                   check=True, timeout=120)
    if speed != 1.0:
        # Compress every offset while preserving order, work and connection assignment.
        from fractions import Fraction
        scale = Fraction(str(speed))
        if scale != Fraction(5, 4):
            raise ValueError('unknown schedule scaling factor')
        lines = path.read_text().splitlines()
        out = [lines[0]]
        for line in lines[1:]:
            fields = line.split('\t')
            fields[5] = str(int(fields[5]) * scale.denominator // scale.numerator)
            out.append('\t'.join(fields))
        path.write_text('\n'.join(out) + '\n')


stage_schedule = r"""
import hashlib, os, shutil, stat, sys, tempfile, time
from pathlib import Path
target, digest, boot, launch = sys.argv[1:5]
target = Path(target)
if Path('/proc/sys/kernel/random/boot_id').read_text().strip() != boot:
    raise SystemExit('wrong upload host boot')
if time.time() >= float(launch):
    raise SystemExit('outside authorized launch window')
if target.resolve() != target:
    raise SystemExit('unexpected upload destination')
if len(sys.argv) == 6:
    dest = Path(sys.argv[5])
    if dest.resolve() != dest:
        raise SystemExit('unexpected client run destination')
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest.mkdir(mode=0o700)
    target.parent.mkdir(exist_ok=True)
with tempfile.NamedTemporaryFile(mode='w+b', dir=target.parent) as f:
    shutil.copyfileobj(sys.stdin.buffer, f)
    f.flush()
    f.seek(0)
    if hashlib.file_digest(f, 'sha256').hexdigest() != digest:
        raise SystemExit('upload digest mismatch')
    try:
        os.link(f.name, target)
    except FileExistsError:
        fd = os.open(target, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as existing:
            if (not stat.S_ISREG(os.fstat(existing.fileno()).st_mode)
                    or hashlib.file_digest(existing, 'sha256').hexdigest() != digest):
                raise SystemExit('existing immutable upload differs')
"""


def upload(host, src, dst, digest, run=None):
    args = ['timeout', '-k', '2s', '40s', 'python3', '-c', stage_schedule,
            dst, digest, host['boot'], LAUNCH_AT]
    if run is not None:
        args.append(run)
    with regular(src) as source:
        subprocess.run(ssh(host, args), stdin=source, check=True, timeout=45)


def put(h, src, dst):
    upload(h, src, dst, sha(Path(src)))


run_single = r"""
import os, sys, time
from pathlib import Path
boot, launch, stop, seconds = sys.argv[1:5]
if Path('/proc/sys/kernel/random/boot_id').read_text().strip() != boot:
    raise SystemExit('wrong client boot')
now = time.time()
if now >= float(launch) or now + int(seconds) + 2 >= float(stop):
    raise SystemExit('outside authorized client launch window')
os.execvp(sys.argv[5], sys.argv[5:])
"""


def verify_trial_rows(schedule_path, raw_path, schedule_sha, raw_sha):
    def lines(stream, digest):
        for line in stream:
            if not line.endswith(b'\n'):
                raise ValueError('unterminated record')
            digest.update(line)
            yield line.decode('ascii')

    schedule_digest, raw_digest = hashlib.sha256(), hashlib.sha256()
    with regular(schedule_path) as schedule_file, regular(raw_path) as raw_file:
        scheduled = csv.reader(lines(schedule_file, schedule_digest), delimiter='\t', strict=True)
        observed = csv.reader(lines(raw_file, raw_digest), strict=True)
        if tuple(next(scheduled, ())) != SCHEDULE_HEADER:
            raise ValueError('invalid saved schedule header')
        if tuple(next(observed, ())) != RAW_HEADER:
            raise ValueError('invalid raw CSV header')
        offset_index = SCHEDULE_HEADER.index('offset_ns')
        schedule_origin = None
        count = 0
        for ordinal, (expected, row) in enumerate(zip_longest(scheduled, observed)):
            if expected is None:
                raise ValueError(f'extra raw CSV row at ordinal {ordinal}')
            if row is None:
                raise ValueError(f'missing raw CSV row at ordinal {ordinal}')
            if (len(expected) != len(SCHEDULE_HEADER) or expected[0] != str(ordinal)
                    or len(row) != len(RAW_HEADER) or row[:len(SCHEDULE_HEADER)] != expected):
                raise ValueError(f'raw CSV row at ordinal {ordinal} does not match saved schedule')
            timestamps = row[len(SCHEDULE_HEADER):-1]
            if row[-1] != 'ok' or not all(field.isdecimal() for field in timestamps):
                raise ValueError(f'invalid successful result at ordinal {ordinal}')
            intended, release, write, completion = map(int, timestamps)
            if not 0 < intended <= release <= write <= completion:
                raise ValueError(f'invalid timestamp order at ordinal {ordinal}')
            row_origin = intended - int(expected[offset_index])
            if row_origin <= 0:
                raise ValueError(f'nonpositive schedule origin at ordinal {ordinal}')
            if schedule_origin is None:
                schedule_origin = row_origin
            elif schedule_origin != row_origin:
                raise ValueError(f'inconsistent schedule origin at ordinal {ordinal}')
            count += 1
    if not count:
        raise ValueError('saved schedule has no requests')
    if schedule_digest.hexdigest() != schedule_sha or raw_digest.hexdigest() != raw_sha:
        raise ValueError('saved schedule or raw CSV changed during validation')


def mirror_raw(cfg, dest, remote):
    path = dest / 'raw.csv'
    errors = []

    def remote_digest():
        try:
            digest = get(client, ['sha256sum', remote], timeout=12).split()[0]
            if not re.fullmatch('[0-9a-f]{64}', digest):
                raise ValueError('invalid remote digest')
            return digest
        except REMOTE_ERRORS + (IndexError,) as exc:
            errors.append(str(exc))
            return None

    before = remote_digest()
    copied = False
    with path.open('xb') as f:
        try:
            subprocess.run(ssh(client, ['cat', remote]), stdout=f, check=True, timeout=35)
            copied = True
        except REMOTE_ERRORS as exc:
            errors.append(str(exc))
    size = path.stat().st_size
    cfg['raw_bytes'] = size
    cfg['raw_missing'] = not (copied or size)
    if cfg['raw_missing']:
        path.unlink()
    else:
        cfg.update(raw=str(path.relative_to(raw)), raw_sha256=sha(path))
    after = remote_digest() if copied else None
    if before:
        cfg['remote_raw_sha256'] = before
    verified = copied and before is not None and cfg['raw_sha256'] == before == after
    if copied and not verified:
        errors.append('raw mirror digest could not be verified against both remote samples')
    if copied and not size:
        errors.append('raw output is empty')
    complete = False
    if cfg['ssh_exit'] == 0 and verified and size:
        try:
            verify_trial_rows(dest / 'schedule.tsv', path, cfg['schedule_sha256'], cfg['raw_sha256'])
        except (OSError, ValueError, csv.Error) as exc:
            errors.append(f'raw schedule validation: {exc}')
        else:
            complete = True
    cfg.update(raw_transfer_verified=verified, raw_complete=complete, raw_errors=errors)


def single(ident, stack, epoch, port, block, gap, near, n, seed, speed=1.0, cpu=8):
    check_live()
    d = reserve_case(ident)
    sched = d / 'schedule.tsv'
    rd = clroot + '/runs/' + ident
    seconds = max(15, int((3 * n * (gap + 750)) / 1e6) + 14)
    cfg = dict(stack=stack, block=block, gap_us=gap, near_us=near, cycles_per_arm=n,
               seed=seed, epoch=epoch, scale=speed, port=port, cpu=cpu, start=time.time(),
               ssh_exit=None, complete=False, raw_complete=False, raw_missing=True)
    dump(d / 'trial.json', cfg)
    launched = False
    try:
        schedule(sched, seed, n, gap, near, speed=speed)
        sd = sha(sched)
        rs = clroot + '/schedules/' + sd + '.tsv'
        args = ['timeout', '-k', '2s', str(seconds) + 's', 'taskset', '-c', str(cpu),
                clroot + '/mc_probe', server['ipv4'], str(port), rs, rd + '/raw.csv']
        cfg.update(argv=args, schedule_sha256=sd, schedule=str(sched.relative_to(raw)))
        dump(d / 'trial.json', cfg)
        upload(client, sched, rs, sd, run=rd)
        wrapped = ['python3', '-c', run_single, client['boot'], LAUNCH_AT, STOP_AT, seconds, *args]
        with (d / 'client.log').open('x') as log:
            launched = True
            r = subprocess.run(ssh(client, wrapped), stdout=log,
                               stderr=subprocess.STDOUT, timeout=seconds + 15)
        cfg['ssh_exit'] = r.returncode
    except subprocess.TimeoutExpired as exc:
        cfg.update(timed_out=True, error=str(exc))
    except REMOTE_ERRORS as exc:
        cfg['error'] = str(exc)
    finally:
        cfg.update(end=time.time(), exit=cfg['ssh_exit'] or (124 if cfg.get('timed_out') else 1))
        dump(d / 'trial.json', cfg)
    if launched:
        try:
            mirror_raw(cfg, d, rd + '/raw.csv')
        except REMOTE_ERRORS as exc:
            cfg['mirror_error'] = str(exc)
    if cfg['raw_complete']:
        cfg.update(complete=True, exit=0)
    dump(d / 'trial.json', cfg)
    return cfg
