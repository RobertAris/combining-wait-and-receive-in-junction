"""Private sharded echo capacity campaign. The lead owns the exclusive pair epoch."""
import argparse
from dataclasses import dataclass
import hashlib
from importlib import import_module
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid

import run_case
from stage import firmware as sharded_firmware

REPO = run_case.repo
ROOT = run_case.e / 'echo-max-private'
FROZEN = {
    'client-stage.json': run_case.e / 'sharded/client-stage.json',
    'identity-final.json': run_case.e / 'sharded/identity-final.json',
    'current-placement.json': run_case.ops / 'current-placement.json',
}
LAUNCH_AT, STOP_AT = 1796300100, 1796301000
ARMS = ('direct', 'native')
ASCENT = {4096: (384000, 432000, 480000, 520000, 560000),
          64: (192000, 240000, 288000, 345600, 384000, 432000, 480000, 520000, 560000)}
DESCENT = (345600, 288000, 240000, 192000, 160000)
ROLES = ('server', 'client')
BOOTS = dict(zip(ROLES, ('55c9e9ad-ad82-4822-b0e4-807c6e312591',
                        '02ba7db3-2e78-4005-91de-e9711f73217c')))
ORIGINAL = '/users/jahnke/junction-329924/server'
# Archived members of study-tools-final.tar.gz and runtime-portable-v2.tar.zst.
# The extension's stage-role.py checked these restored copies against the original server.
STAGED_SERVER_SHA256 = {
    'bench/observe_server.py': '83c50b735c6312d196a0f21b449dfd9906d79d904950d122cc09a81194d22cae',
    'baseline/lib/caladan/iokerneld': '79f43446fe6906a70e5723a68f836ce202760f37627b40ec4673abd2c0f7bb45',
}
CPUS = '2,3,4,5,6,7,8,9'
TIMER = 'junction-restore-dec02-extra-329924'
CONFIG = ('host_addr 10.10.1.1\nhost_netmask 255.255.255.0\nhost_gateway 10.10.1.2\n'
          'runtime_kthreads 1\nruntime_spinning_kthreads 0\nruntime_guaranteed_kthreads 1\n'
          'runtime_priority lc\nruntime_quantum_us 0\nenable_directpath qs\n')
ERRORS = (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError, tarfile.TarError)


@dataclass(frozen=True)
class Case:
    mode: str
    size: int
    rate: int
    rep: int

    @property
    def ident(self):
        return f'{self.mode}-s{self.size}-r{self.rate}-b{self.rep}'

    @property
    def port(self):
        rates = sorted(set(ASCENT[self.size] + (DESCENT if self.size == 4096 else ())))
        rung = self.rate * 4 // 5 if self.mode == 'linux' else self.rate
        lane = (*ARMS, 'linux').index(self.mode)
        return 41600 + (100 if self.size == 4096 else 0) + rates.index(rung) * 9 + lane * 3 + self.rep


def sustainable(row):
    return bool(row and row.get('valid') and row.get('timely') and row.get('sustainable'))


def adverse(row):
    return bool(row and row.get('valid') and row.get('timely') and row.get('adverse')
                and row.get('within_rate') is False and row.get('interior_shortfall_streak', 0) >= 2
                and row.get('network_clean'))


def reserve(row):
    return bool(sustainable(row) and row.get('within_rate') and row.get('network_clean'))


def plan(size, observations):
    """Use the first observation at each rung and the first three at each endpoint."""
    requested = []

    def read(mode, rate, rep):
        case = Case(mode, size, rate, rep)
        requested.append(case)
        return observations.get(case)

    ascent = ASCENT[size]
    paths = {arm: [ascent[0]] for arm in ARMS}
    endpoints = {arm: {'lower': None, 'candidate_upper': None} for arm in ARMS}
    scouting = dict.fromkeys(ARMS, True)
    pending_scout = False
    while any(scouting.values()):
        for arm in ARMS:
            if not scouting[arm]:
                continue
            rate = paths[arm][-1]
            passed = read(arm, rate, 1)
            if passed is None:
                pending_scout = True
                scouting[arm] = False
                continue
            bound = endpoints[arm]
            if sustainable(passed):
                bound['lower'] = rate
                if (size == 4096 and rate in DESCENT) or rate == ascent[-1]:
                    scouting[arm] = False
                else:
                    paths[arm].append(ascent[ascent.index(rate) + 1])
            else:
                bound['candidate_upper'] = rate
                if size == 4096 and rate == ascent[0]:
                    paths[arm].append(DESCENT[0])
                elif size == 4096 and rate in DESCENT[:-1]:
                    paths[arm].append(DESCENT[DESCENT.index(rate) + 1])
                else:
                    scouting[arm] = False

    if not pending_scout:
        for rep, order in ((2, ARMS[::-1]), (3, ARMS)):
            for point in ('lower', 'candidate_upper'):
                for arm in order:
                    rate = endpoints[arm][point]
                    if rate is not None:
                        read(arm, rate, rep)

    def repeats(mode, rate):
        return [observations.get(Case(mode, size, rate, rep)) for rep in (1, 2, 3)] if rate else []

    for arm, bound in endpoints.items():
        lower, upper = bound['lower'], bound['candidate_upper']
        lows, highs = repeats(arm, lower), repeats(arm, upper)
        bound.update(scout_path=paths[arm], candidate_lower=lower,
                     lower=lower if lows and all(map(sustainable, lows)) else None,
                     upper=None, reference_rate=None,
                     lower_support=sum(map(sustainable, lows)), upper_support=sum(map(adverse, highs)),
                     reference_support=0)
        if upper is None:
            bound['upper_status'] = ('unresolved' if lower != ascent[-1] else
                                     'ceiling_sustained' if bound['lower'] else 'ceiling_unconfirmed')
        elif any(row is None or not row.get('valid') for row in highs):
            bound['upper_status'] = 'incomplete'
        elif not all(row.get('timely') for row in highs):
            bound['upper_status'] = 'client_pacing'
        elif not all(row.get('network_clean') for row in highs):
            bound['upper_status'] = 'network_evidence'
        elif not all(map(adverse, highs)):
            bound['upper_status'] = 'mixed_or_nonadverse'
        else:
            bound.update(reference_rate=upper * 5 // 4, upper_status='reference_pending')

    if not pending_scout and all(case in observations for case in requested):
        targets = sorted({b['reference_rate'] for b in endpoints.values() if b['reference_rate']})
        for target in targets:
            for rep in (1, 2, 3):
                read('linux', target, rep)
    for bound in endpoints.values():
        if bound['reference_rate']:
            refs = repeats('linux', bound['reference_rate'])
            bound['reference_support'] = sum(map(reserve, refs))
            if all(map(reserve, refs)):
                bound.update(upper=bound['candidate_upper'], upper_status='qualified')
            elif all(row is not None for row in refs):
                bound['upper_status'] = 'reference_failed'

    direct, native = (endpoints[arm] for arm in ARMS)
    ordinal = 'unresolved'
    if all(b['upper'] is not None and b['lower'] is not None for b in endpoints.values()):
        if direct['upper'] < native['lower']:
            ordinal = 'native_higher'
        elif native['upper'] < direct['lower']:
            ordinal = 'direct_higher'
    next_case = next((case for case in requested if case not in observations), None)
    return next_case, dict(arms=endpoints, ordinal=ordinal, planned_complete=next_case is None)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def can_start(now, seconds=96):
    # Leave time for the SSH and systemd handoff. Each remote gate rechecks its
    # own clock. The entire workload window fits before the last launch cutoff,
    # including processes that the original observer may start asynchronously.
    return now + seconds < min(LAUNCH_AT, STOP_AT)


def commands(case, hosts, dirs, pid, uid):
    """Original run_case.main argument construction, without its expired CLI gate."""
    server, client = (hosts[role] for role in ROLES)
    sr, cr = server['root'], client['root']
    params = ['--port', str(case.port), '--registered', '256', '--size', str(case.size),
              '--warmup', str(2 * case.rate), '--count', str(5 * case.rate)]
    if case.mode == 'linux':
        server_args = ['timeout', '-k', '3s', '60s', 'python3', sr + '/bench/calibration_peer.py',
                       '--bind', server['ipv4'], *params, '--active', '64', '--timeout', '30',
                       '--worker-cpus', CPUS, '--output', dirs['server'] + '/peer']
    else:
        tree = ORIGINAL + ('/native' if case.mode == 'native' else '/baseline')
        server_args = ['sudo', '-n', 'env', 'DROP_PRIV_UID=' + str(uid), 'python3',
                       sr + '/bench/observe_server.py', '--output', dirs['server'] + '/server',
                       '--network-pid', str(pid), '--network-exe', sr + '/baseline/lib/caladan/iokerneld',
                       '--timeout', '52', '--', tree + '/build/junction/junction_run',
                       sr + '/directpath-qs.config', '--interpreter_path=' + tree + '/install/bin/ld.so',
                       '--glibc_path=' + tree + '/install/lib/', '--', ORIGINAL + '/bench/echo-server',
                       '--bind', server['ipv4'], *params, '--mode', case.mode]
    client_args = ['timeout', '-k', '4s', '85s', 'python3', cr + '/sharded/client.py',
                   '--host', server['ipv4'], *params, '--active', '64', '--rate', str(case.rate),
                   '--cpus', CPUS, '--drain-seconds', '4', '--library', cr + '/sharded/libshard.so',
                   '--output', dirs['client'] + '/raw', '--bench-dir', cr + '/bench']
    return {'server': server_args, 'client': client_args}


def load(path):
    return json.loads(path.read_bytes())


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def publish(path, data):
    """Publish atomically without replacing an existing receipt."""
    with tempfile.NamedTemporaryFile(dir=path.parent) as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
        os.link(stream.name, path)


def once(path, value):
    publish(path, (json.dumps(value, indent=2, allow_nan=False) + '\n').encode())


def hashes_by_role(hosts, identity, stage):
    sr, cr = (hosts[role]['root'] for role in ROLES)
    return {
        'server': {**{ORIGINAL + '/' + name: digest for name, digest in identity['original_elfs'].items()},
                   **{sr + '/' + name: digest for name, digest in STAGED_SERVER_SHA256.items()},
                   sr + '/bench/calibration_peer.py': identity['calibration_peer'],
                   sr + '/directpath-qs.config': hashlib.sha256(CONFIG.encode()).hexdigest()},
        'client': {cr + '/sharded/' + name: stage[name]
                   for name in ('client.py', 'build_engine.py')} | {
                       cr + '/sharded/libshard.so': stage['library'],
                       **{cr + '/sharded/source/' + name: stage[name]
                          for name in ('phase_engine.c', 'phase_engine.h')},
                       **{cr + '/bench/' + name: stage[name] for name in ('fast_client.py', 'echo_client.py')}},
    }


# These probes use the management SSH path and only inspect the allocated data NIC.
HOST_PROBE = r"""
import json, os, subprocess, sys, time
from pathlib import Path
role, boot, dev, unit, pid, config = sys.argv[1:]
assert Path('/proc/sys/kernel/random/boot_id').read_text().strip() == boot
def cmd(*args):
    return subprocess.check_output(args, text=True).strip()
timer = cmd('systemctl', 'show', unit + '.timer', '-p', 'ActiveState', '-p', 'SubState', '-p', 'Triggers')
guard = cmd('systemctl', 'show', unit + '.service', '-p', 'ExecStart', '-p', 'Restart')
net = Path('/sys/class/net', dev)
def attr(name):
    return (net / name).read_text().strip()
interfaces = json.loads(cmd('ip', '-j', 'address', 'show', 'dev', dev))
if len(interfaces) != 1 or interfaces[0].get('ifname') != dev:
    sys.exit(f'{role}: missing or mismatched data interface {dev}')
addresses = [a for a in interfaces[0].get('addr_info', []) if a['family'] == 'inet']
peer = '10.10.1.1' if role == 'client' else '10.10.1.2'
route = json.loads(cmd('ip', '-j', 'route', 'get', peer)) if role == 'client' or addresses else []
busy = []
for path in Path('/proc').glob('[0-9]*/cmdline'):
    try:
        argv = path.read_bytes().rstrip(b'\0').split(b'\0')
        if any(Path(os.fsdecode(x)).name in
               ('echo-server', 'calibration_peer.py', 'observe_server.py', 'echo_client.py', 'fast_client.py')
               or x.endswith(b'/sharded/client.py') for x in argv):
            busy.append(str(path.parent))
    except (FileNotFoundError, ProcessLookupError):
        pass
scheduler = None
if pid:
    proc = Path('/proc', pid)
    scheduler = dict(pid=int(pid), exe=os.readlink(proc/'exe'),
                     start_ticks=(proc/'stat').read_text().rsplit(')', 1)[1].split()[19],
                     argv=(proc/'cmdline').read_bytes().rstrip(b'\0').decode().split('\0'))
print(json.dumps(dict(boot=boot, time=time.time(), timer=timer, guard=guard,
    cgroup_v2=Path('/sys/fs/cgroup/cgroup.controllers').is_file(),
    config=Path(config).read_text() if pid else None,
    kernel=os.uname().release, bdf=(net/'device').resolve().name, mac=attr('address'),
    mtu=int(attr('mtu')), speed=int(attr('speed')), carrier=attr('carrier'),
    addresses=[[a['local'], a['prefixlen']] for a in addresses], route=route,
    counters={p.name:int(p.read_text()) for p in (net/'statistics').iterdir()},
    busy=busy, scheduler=scheduler)))
"""

EXEC_GATE = r"""
import json, os, sys, time
from pathlib import Path
boot, remote, launch, stop, duration, *argv = sys.argv[1:]
now = time.time()
if (Path('/proc/sys/kernel/random/boot_id').read_text().strip() != boot
        or not Path(remote).is_dir() or Path(remote, '.sealed').exists()
        or now + int(duration) + 4 >= min(int(launch), int(stop))):
    sys.exit('echo workload gate closed (boot, directory, seal or time)')
with Path(remote, '.launch.json').open('x') as out:
    json.dump(dict(time=now, boot=boot, cgroup=Path('/proc/self/cgroup').read_text().strip()), out)
os.execvp(argv[0], argv)
"""

SEAL_AND_HASH = r"""
import hashlib, json, subprocess, sys
from pathlib import Path
boot, remote, unit, action = sys.argv[1:]
assert Path('/proc/sys/kernel/random/boot_id').read_text().strip() == boot
root = Path(remote)
if action == 'seal':
    marker = root / '.sealed'
    if root.is_dir() and not marker.exists():
        marker.touch(exist_ok=False)
    def active():
        listing = subprocess.check_output(['systemctl', 'list-units', '--all',
            '--plain', '--no-legend', '--no-pager', unit], text=True)
        return any(line.split()[2] not in ('inactive', 'failed')
                   for line in listing.splitlines() if line.split()[:1] == [unit])
    if active():
        subprocess.run(['systemctl', 'stop', unit], check=True)
    events = Path('/sys/fs/cgroup/system.slice', unit, 'cgroup.events')
    try:
        assert 'populated 0' in events.read_text().splitlines()
    except FileNotFoundError:
        pass
    assert not active(), unit
    print(json.dumps({'exists': root.is_dir(), 'unit_empty': True}))
else:
    assert root.is_dir() and (root/'.sealed').is_file()
    files = {}
    for path in sorted(root.rglob('*')):
        assert not path.is_symlink()
        if path.is_file():
            with path.open('rb') as stream:
                files[str(path.relative_to(root))] = hashlib.file_digest(stream, 'sha256').hexdigest()
        else:
            assert path.is_dir(), path
    print(json.dumps(files))
"""


def service_budget(mode, role):
    return 89 if role == 'client' else (64 if mode == 'linux' else 59)


def wrapped(case, role, trial):
    duration = service_budget(case.mode, role)
    context = trial['user_context'][role]
    uid = context['uid'] if role == 'client' or case.mode == 'linux' else 0
    return ['sudo', '-n', 'systemd-run', '--wait', '--pipe', '--collect', '--quiet',
            '--service-type=exec', '--unit=' + trial['unit'], '--uid=' + str(uid),
            '--slice=system.slice', '--property=WorkingDirectory=' + context['cwd'],
            '--property=KillMode=control-group',
            '--property=TimeoutStopSec=3s', '--property=SendSIGKILL=yes',
            f'--property=RuntimeMaxSec={duration}s', '/usr/bin/python3', '-c', EXEC_GATE,
            BOOTS[role], trial['remote'][role], str(LAUNCH_AT), str(STOP_AT), str(duration),
            *trial[role + '_argv']]


def expected_scheduler(host):
    return [host['root'] + '/baseline/lib/caladan/iokerneld', 'ias', 'nobw', 'noht', 'no_hw_qdel',
            'numanode', '-1', '2,3,4', 'nicpci', host['bdf']]


def probe(hosts, scheduler=None):
    records = {}
    for role in ROLES:
        h = hosts[role]
        pid = str(scheduler['pid']) if scheduler and role == 'server' else ''
        records[role] = json.loads(run_case.get(role, [
            'sudo', '-n', 'python3', '-c', HOST_PROBE, role, h['boot'],
            h['logical_interface'], TIMER, pid, h['root'] + '/directpath-qs.config']))
    return records


def check_probe(hosts, stack, scheduler, records):
    for role in ROLES:
        h, report = hosts[role], records[role]
        require(report['boot'] == h['boot'] == BOOTS[role], f'{role}: boot drift')
        require({'ActiveState=active', 'SubState=waiting', 'Triggers=' + TIMER + '.service'}
                <= set(report['timer'].splitlines()), f'{role}: restore timer inactive')
        guard_args = ('/run/junction-dec02-extra-329924/host-lifecycle.py clean '
                      '/run/junction-dec02-extra-329924/placement.json ' + role)
        require(guard_args in report['guard'] and 'Restart=on-failure' in report['guard'],
                f'{role}: restore service drift')
        require(report['cgroup_v2'], f'{role}: service cgroup containment unavailable')
        require(not report['busy'], f'{role}: concurrent echo processes {report["busy"]}')
        require((report['bdf'], report['mac'], report['speed'], report['mtu'], report['carrier'])
                == (h['bdf'], h['data_mac'], 25000, 1500, '1'), f'{role}: data link drift')
        expected_addr = [] if role == 'server' and stack == 'junction' else [[h['ipv4'], 24]]
        if stack is not None or role == 'client':
            require(report['addresses'] == expected_addr, f'{role}: data address drift')
        if expected_addr and (stack is not None or role == 'client'):
            require(len(report['route']) == 1 and report['route'][0]['dev'] == h['logical_interface']
                    and report['route'][0].get('prefsrc') == h['ipv4'],
                    f'{role}: incorrect data route')
        if role == 'server' and stack == 'junction':
            argv = expected_scheduler(h)
            require(scheduler['boot'] == h['boot'] and report['scheduler'] == {
                'pid': scheduler['pid'], 'exe': argv[0], 'argv': argv,
                'start_ticks': str(scheduler['start_ticks'])}, 'live scheduler receipt mismatch')
            require(report['config'] == CONFIG, 'original directpath config drift')


def counter_changes(before, after):
    changes = {}
    for role in ROLES:
        old, new = before[role]['counters'], after[role]['counters']
        require(old.keys() == new.keys(), f'{role}: network counters changed shape')
        changes[role] = {name: new[name] - value for name, value in old.items()}
    clean = all(delta >= 0 and not (delta and any(term in name for term in
                ('error', 'drop', 'miss', 'fifo', 'over', 'collision', 'carrier')))
                for role in ROLES for name, delta in changes[role].items())
    return clean, changes


def source_hashes():
    return {name: sha(Path(__file__).with_name(name))
            for name in ('max_throughput.py', 'run_case.py', 'read_case.py', 'verify_all.py')}


def initialize(root):
    root.parent.mkdir(mode=0o700, exist_ok=True)
    root.mkdir(mode=0o700, exist_ok=True)
    inputs = {name: path.read_bytes() for name, path in FROZEN.items()}
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in inputs.items()}
    for name, data in inputs.items():
        path = root / name
        if not path.exists():
            publish(path, data)
        require(sha(path) == hashes[name], f'frozen source drift for {name}')
    path = root / 'inputs.json'
    if not path.exists():
        once(path, {'sha256': hashes, 'sources': source_hashes(),
                    'launch_at': LAUNCH_AT, 'stop_at': STOP_AT,
                    'registered': 256, 'active': 64, 'cpus': CPUS, 'warm': 2, 'measure': 5})
    return campaign_inputs(root)


def campaign_inputs(root):
    receipt = load(root / 'inputs.json')
    require(set(receipt['sha256']) == set(FROZEN), 'frozen inputs missing')
    for name, digest in receipt['sha256'].items():
        require(sha(root / name) == digest, f'archived input digest mismatch for {name}')
    for name, digest in source_hashes().items():
        require(receipt['sources'].get(name) == digest, f'{name} differs from campaign input')
    hosts = load(root / 'current-placement.json')
    require(set(hosts) == set(ROLES), 'role set differs from the assigned pair')
    for role, node, address in zip(ROLES, ('amd114', 'amd117'), ('10.10.1.1', '10.10.1.2')):
        host = hosts[role]
        require(host['ssh'].split('@')[-1] == node + '.utah.cloudlab.us'
                and host['boot'] == BOOTS[role] and host['ipv4'] == address
                and host['prefixlen'] == 24, f'incorrect assigned {role}')
    return hosts, load(root / 'identity-final.json'), load(root / 'client-stage.json')


def describe_error(exc):
    out = {'type': type(exc).__name__, 'message': str(exc)}
    for key in ('cmd', 'returncode', 'stdout', 'stderr'):
        value = getattr(exc, key, None)
        if value is not None:
            out[key] = value.decode(errors='replace') if isinstance(value, bytes) else value
    return out


def event(folder, prefix, payload):
    once(folder / f'{prefix}-{time.time_ns()}-{uuid.uuid4().hex[:8]}.json', payload)


def check_deployment(hosts, identity, stage, out):
    require(hosts == run_case.hosts and identity['host'] == BOOTS['server'], 'frozen placement drift')
    expected = hashes_by_role(hosts, identity, stage)
    for role in ROLES:
        lines = run_case.get(role, ['sha256sum', '--', *expected[role]]).splitlines()
        actual = {line[66:]: line[:64] for line in lines}
        event(out, 'deployment', {'role': role, 'expected': expected[role], 'actual': actual})
        require(actual == expected[role], f'{role}: frozen deployed hash mismatch')
    actual_firmware = sharded_firmware()
    topology = run_case.get('client', ['lscpu', '-p=CPU,CORE,SOCKET,NODE'])
    event(out, 'client-placement', {'firmware': actual_firmware, 'topology': topology})
    require(actual_firmware == identity['client_firmware'] == stage['firmware']
            and topology == stage['placement'], 'client firmware or topology drift')
    query = "import json,os; print(json.dumps(dict(uid=os.getuid(),cwd=os.getcwd())))"
    return {role: json.loads(run_case.get(role, ['python3', '-c', query])) for role in ROLES}


def remote_path(h, ident, token):
    return h['root'] + '/followup/echo-max/' + ident + '-' + token


def start_record(root, case, sequence, hosts, scheduler, user_context):
    token = uuid.uuid4().hex
    remote = {role: remote_path(hosts[role], case.ident, token) for role in ROLES}
    pid = scheduler['pid'] if scheduler else None
    argv = commands(case, hosts, remote, pid, user_context['server']['uid'])
    trial = dict(ident=case.ident, mode=case.mode, size=case.size, rate=case.rate, rep=case.rep,
                 sequence=sequence, token=token, unit='junction-echo-max-' + token + '.service',
                 started=time.time(), port=case.port, warmup=2 * case.rate, count=5 * case.rate,
                 warm_seconds=2, measure_seconds=5, remote=remote, scheduler=scheduler,
                 user_context=user_context,
                 server_argv=argv['server'], client_argv=argv['client'], source_sha256=source_hashes())
    trial['launch_argv'] = {role: wrapped(case, role, trial) for role in ROLES}
    trial['ssh_argv'] = {role: run_case.ssh(role, trial['launch_argv'][role]) for role in ROLES}
    folder = root / case.ident
    folder.mkdir(mode=0o700, exist_ok=True)
    once(folder / 'intent.json', trial)
    return trial


def validate_intent(case, sequence, trial, hosts):
    token = trial['token']
    require(len(token) == 32 and all(char in '0123456789abcdef' for char in token), 'invalid launch token')
    for key, expected in dict(ident=case.ident, mode=case.mode, size=case.size, rate=case.rate,
                              sequence=sequence, rep=case.rep, port=case.port, warmup=2 * case.rate,
                              count=5 * case.rate, warm_seconds=2, measure_seconds=5,
                              unit='junction-echo-max-' + token + '.service').items():
        require(trial[key] == expected, f'{case.ident}: invalid {key}')
    remote = {role: remote_path(hosts[role], case.ident, token) for role in ROLES}
    require(trial['remote'] == remote, 'incorrect remote root')
    require((trial['scheduler'] is None) == (case.mode == 'linux'), 'incorrect scheduler source')
    pid = trial['scheduler']['pid'] if trial['scheduler'] else None
    argv = commands(case, hosts, remote, pid, trial['user_context']['server']['uid'])
    require(all(trial[role + '_argv'] == argv[role] for role in ROLES), 'original argv drift')


def ready(case, folder, trial, process):
    deadline = time.monotonic() + 19
    marker = 'LISTENING ' + str(case.port)
    if case.mode != 'linux':
        command = run_case.ssh('server', ['sudo', '-n', 'grep', '-Fxq', marker,
                                         trial['remote']['server'] + '/server/server.log'])
    with (folder / 'readiness.log').open('x') as diagnostics:
        while time.monotonic() < deadline and process.poll() is None:
            if case.mode == 'linux':
                if marker in (folder / 'server-controller.log').read_text(errors='replace').splitlines():
                    return
            else:
                try:
                    status = subprocess.run(command, stdout=diagnostics, stderr=diagnostics,
                                            timeout=min(4, max(0.1, deadline - time.monotonic())))
                    if status.returncode == 0:
                        return
                except subprocess.TimeoutExpired as exc:
                    diagnostics.write(str(exc) + '\n')
            time.sleep(0.15)
    raise RuntimeError('no original listening witness before deadline')


def run_workload(case, folder, trial):
    server = None
    try:
        for role in ROLES:
            remote = trial['remote'][role]
            run_case.get(role, ['mkdir', '-p', '-m', '0700', str(Path(remote).parent)])
            run_case.get(role, ['mkdir', '-m', '0700', remote])
        require(can_start(time.time()), 'deadline reached during trial preparation')
        with (folder / 'server-controller.log').open('x') as log:
            server = subprocess.Popen(trial['ssh_argv']['server'], stdin=subprocess.DEVNULL,
                                      stdout=log, stderr=subprocess.STDOUT)
            ready(case, folder, trial, server)
            require(can_start(time.time(), 94), 'deadline reached before client launch')
            with (folder / 'client-controller.log').open('x') as output:
                result = subprocess.run(trial['ssh_argv']['client'], stdout=output,
                                        stdin=subprocess.DEVNULL, stderr=subprocess.STDOUT, timeout=100)
            once(folder / 'client-exit.json', result.returncode)
    except (KeyboardInterrupt, *ERRORS) as exc:
        event(folder, 'workload-error', describe_error(exc))
        if isinstance(exc, KeyboardInterrupt):
            raise
    finally:
        if server is not None:
            try:
                code = server.wait(timeout=66 if (folder / 'client-exit.json').exists() else 1)
                once(folder / 'server-exit.json', code)
            except subprocess.TimeoutExpired as exc:
                event(folder, 'server-wait-error', describe_error(exc))
                server.kill()
                server.wait()


def remote_receipt(role, trial, action, timeout):
    return json.loads(subprocess.check_output(run_case.ssh(role, [
        'sudo', '-n', 'python3', '-c', SEAL_AND_HASH, BOOTS[role], trial['remote'][role],
        trial['unit'], action]), stderr=subprocess.STDOUT, text=True, timeout=timeout))


def seal(folder, trial):
    witnesses = {}
    for role in ROLES:
        try:
            reply = remote_receipt(role, trial, 'seal', 20)
            require(reply['unit_empty'], f'{role}: workload service remains populated')
            witnesses[role] = reply
        except ERRORS as exc:
            event(folder, role + '-seal-error', describe_error(exc))
    event(folder, 'seal', witnesses)
    return witnesses


def check_raw(copy, role, expected):
    from verify_all import inventory

    archive = copy / (role + '.tar.gz')
    packed = inventory(archive)
    unpacked = {}
    for path in (copy / role).rglob('*'):
        require(not path.is_symlink(), f'nonregular raw path {path}')
        if path.is_file():
            unpacked[str(path.relative_to(copy / role))] = sha(path)
    require(packed == unpacked == expected, f'{role}: remote/archive/local raw digest mismatch')


def capture(folder, trial, witnesses):
    copy = folder / ('capture-' + uuid.uuid4().hex)
    copy.mkdir(mode=0o700)
    transfers = {}
    unavailable = set(ROLES) - witnesses.keys()
    for role in ROLES:
        if role in unavailable or not witnesses[role]['exists']:
            continue
        try:
            files = remote_receipt(role, trial, 'hash', 45)
            once(copy / (role + '-remote-sha256.json'), files)
            digest = run_case.mirror(role, trial['remote'][role], copy)
            check_raw(copy, role, files)
            transfers[role] = digest
        except ERRORS as exc:
            unavailable.add(role)
            event(folder, role + '-capture-error', describe_error(exc))
    require(not unavailable, 'capture still pending for ' + ', '.join(sorted(unavailable)))
    actual = {}
    for role in ROLES:
        receipt = folder / (role + '-exit.json')
        actual[role + '_exit'] = load(receipt) if receipt.exists() else None
    once(copy / 'trial.json', {**trial, **actual, 'mirrors': transfers})
    return copy, transfers


def close(folder, trial, hosts, stage, inspect_after):
    """Seal first, preserve the earliest attempt, and retry only its collection."""
    witnesses = seal(folder, trial)
    if inspect_after and set(witnesses) == set(ROLES):
        stack = 'linux' if trial['mode'] == 'linux' else 'junction'
        try:
            after = probe(hosts, trial['scheduler'])
            once(folder / 'after.json', after)
            check_probe(hosts, stack, trial['scheduler'], after)
        except ERRORS as exc:
            event(folder, 'after-error', describe_error(exc))
    try:
        stage_path = folder / 'client-stage.json'
        if not stage_path.exists():
            os.link(stage, stage_path)
        require(sha(stage_path) == sha(stage), 'trial client stage mismatch')
        copy, transfers = capture(folder, trial, witnesses)
        once(folder / 'closed.json', {'capture': copy.name, 'mirrors': transfers, 'sealed': witnesses,
                                      'finished': time.time()})
    except ERRORS as exc:
        event(folder, 'capture-error', describe_error(exc))
        raise


def replay_trial(folder, trial, hosts):
    from read_case import read

    row = {k: trial[k] for k in ('mode', 'rate', 'size', 'rep', 'sequence', 'remote', 'source_sha256')}
    row.update(id=trial['ident'], valid=False, started=trial['started'],
               control_errors={path.name: load(path) for path in sorted(folder.glob('*-error-*.json'))})
    closed = load(folder / 'closed.json')
    name = closed['capture']
    require(Path(name).name == name and name.startswith('capture-'), 'invalid capture receipt')
    copy = folder / name
    receipt = load(copy / 'trial.json')
    require(all(receipt[name] == value for name, value in trial.items()), 'intent/capture drift')
    require(sha(folder / 'client-stage.json') == sha(folder.parent / 'client-stage.json'), 'frozen generator drift')
    mirrors = closed['mirrors']
    seals = closed['sealed']
    require(set(seals) == set(ROLES) and all(w.get('unit_empty') is True and
            type(w.get('exists')) is bool for w in seals.values()), 'missing positive unit seal')
    require(receipt['mirrors'] == mirrors and set(mirrors) == {
        role for role in ROLES if closed['sealed'][role]['exists']}, 'incomplete transfer receipt')
    for role, digest in mirrors.items():
        require(sha(copy / (role + '.tar.gz')) == digest, f'{role}: archive digest mismatch')
        manifest = load(copy / (role + '-remote-sha256.json'))
        require(manifest.get('.sealed') == hashlib.sha256(b'').hexdigest(), f'{role}: missing seal marker')
        check_raw(copy, role, manifest)
    row.update(capture=str(copy), mirrors=mirrors, finished=closed['finished'],
               **{role + '_exit': receipt[role + '_exit'] for role in ROLES})
    try:
        row.update(read(copy))
    except (AssertionError, StopIteration, IndexError, TypeError, *ERRORS) as exc:
        row['control_errors']['read_case'] = describe_error(exc)
    try:
        before, after = (load(folder / name) for name in ('before.json', 'after.json'))
        stack = 'linux' if trial['mode'] == 'linux' else 'junction'
        for snapshot in (before, after):
            check_probe(hosts, stack, trial['scheduler'], snapshot)
        row['network_clean'], row['counter_changes'] = counter_changes(before, after)
    except ERRORS as exc:
        row.update(valid=False, network_clean=False, placement_error=describe_error(exc))
    if row['valid']:
        try:
            row['launches'] = {}
            for role in ROLES:
                launch = load(copy / role / '.launch.json')
                duration = service_budget(trial['mode'], role)
                require(launch['boot'] == BOOTS[role] and can_start(launch['time'], duration + 4)
                        and launch['cgroup'] == '0::/system.slice/' + trial['unit'],
                        f'{role}: invalid remote launch witness')
                row['launches'][role] = launch
        except ERRORS as exc:
            row.update(valid=False, launch_error=describe_error(exc))
    return row


def replay(root, size, hosts):
    observations = {}
    while True:
        case, _ = plan(size, observations)
        if case is None:
            break
        folder = root / case.ident
        intent = folder / 'intent.json'
        if not intent.exists():
            break
        trial = load(intent)
        validate_intent(case, len(observations) + 1, trial, hosts)
        if not (folder / 'closed.json').exists():
            break
        observations[case] = replay_trial(folder, trial, hosts)
    allowed = {case.ident for case in observations}
    if case:
        allowed.add(case.ident)
    unexpected = {file.parent.name for file in root.glob('*/intent.json')} - allowed
    require(not unexpected, 'out-of-order or unexpected attempts: ' + ', '.join(sorted(unexpected)))
    return observations


def next_and_report(root, size, observations):
    case, report = plan(size, observations)
    report.update(size=size, root=str(root), attempts=list(observations.values()),
                  next=case.ident if case else None, pending=None,
                  campaign_errors={path.name: load(path) for path in sorted(root.glob('campaign-error-*.json'))})
    if root.joinpath('inputs.json').exists():
        report['inputs'] = load(root / 'inputs.json')
    if case and (root / case.ident / 'intent.json').exists():
        folder = root / case.ident
        report['pending'] = {
            'intent': load(folder / 'intent.json'),
            'captures': sorted(str(path) for path in folder.glob('capture-*') if path.is_dir()),
            'errors': {path.name: load(path) for path in sorted(folder.glob('*-error-*.json'))},
        }
    return case, report


def timed_report(report):
    if not report['planned_complete']:
        report['stop_reason'] = 'insufficient_launch_window'
    return report


def phase_helpers():
    for subdir in ('burst', 'junction'):
        sys.path.insert(0, str(REPO / 'follow-up' / subdir))
    configs, stack = import_module('configs'), import_module('stack_period')
    require(Path(configs.__file__).resolve() == REPO / 'follow-up/junction/configs.py'
            and Path(stack.__file__).resolve() == REPO / 'follow-up/burst/stack_period.py',
            'unexpected stack phase helper')
    return configs, stack


def execute_phase(root, size, observations, stack, hosts, user_context, scheduler):
    while True:
        case, _ = plan(size, observations)
        if (case is None or (case.mode == 'linux') != (stack == 'linux')
                or not can_start(time.time())):
            return
        before = probe(hosts, scheduler)
        try:
            check_probe(hosts, stack, scheduler, before)
        except ERRORS:
            event(root, 'preflight-failed', before)
            raise
        if not can_start(time.time()):
            return
        trial = start_record(root, case, len(observations) + 1, hosts, scheduler, user_context)
        folder = root / case.ident
        once(folder / 'before.json', before)
        try:
            run_workload(case, folder, trial)
        finally:
            close(folder, trial, hosts, root / 'client-stage.json', inspect_after=True)
        row = replay_trial(folder, trial, hosts)
        observations[case] = row
        print(case.ident, 'valid', row['valid'], 'delivered', row.get('achieved'),
              'p99_us', row.get('p99_us'), file=sys.stderr, flush=True)


def run(root, size):
    if not root.joinpath('inputs.json').exists() and not can_start(time.time()):
        return timed_report(next_and_report(root, size, {})[1])
    hosts, identity, stage = initialize(root)
    observations = replay(root, size, hosts)
    case, report = next_and_report(root, size, observations)
    try:
        require(hosts == run_case.hosts, 'live SSH mapping differs from campaign mapping')
        if report['pending']:
            folder = root / case.ident
            trial = report['pending']['intent']
            close(folder, trial, hosts, root / 'client-stage.json', inspect_after=False)
            observations[case] = replay_trial(folder, trial, hosts)
            case, report = next_and_report(root, size, observations)
        if case is None or not can_start(time.time(), 240 if case.mode != 'linux' else 96):
            return timed_report(report)

        configs, stack = phase_helpers()
        initial = probe(hosts)
        event(root, 'preflight', initial)
        check_probe(hosts, None, None, initial)
        user_context = check_deployment(hosts, identity, stage, root)
        if case.mode != 'linux' and can_start(time.time(), 240):
            # Select stock on an empty pair. Its error cleanup must never enclose
            # a workload whose unit seal could be lost on either host.
            with configs.phase('fast10'):
                scheduler = load(run_case.ops / 'current-scheduler.json')
            with stack.period('junction'):
                execute_phase(root, size, observations, 'junction', hosts, user_context, scheduler)
            # Exceptions leave the pending intent and stack intact. On resume,
            # close() positively seals both units before another stack transition.
            current = probe(hosts)
            event(root, 'rollback-preflight', current)
            check_probe(hosts, None, None, current)
            stack.transition('linux')
        case, report = next_and_report(root, size, observations)
        if case and case.mode == 'linux' and can_start(time.time()):
            with stack.period('linux'):
                execute_phase(root, size, observations, 'linux', hosts, user_context, None)
        return timed_report(next_and_report(root, size, observations)[1])
    except (AssertionError, ImportError, KeyboardInterrupt, *ERRORS) as exc:
        event(root, 'campaign-error', describe_error(exc))
        raise


def analyze(root, size):
    if not root.exists():
        return next_and_report(root, size, {})[1]
    hosts, _, _ = campaign_inputs(root)
    return next_and_report(root, size, replay(root, size, hosts))[1]


def main():
    require(__debug__, 'original raw replay requires Python assertions')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('run', 'analyze'))
    parser.add_argument('--size', type=int, choices=tuple(ASCENT), required=True)
    args = parser.parse_args()
    root = ROOT / str(args.size)
    action = run if args.action == 'run' else analyze
    print(json.dumps(action(root, args.size), indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
