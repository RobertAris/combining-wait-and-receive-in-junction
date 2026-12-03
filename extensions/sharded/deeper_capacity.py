"""Stage, acquire and replay the separate 16 MiB sharded echo capacity study."""

import argparse
from collections import Counter
import csv
from dataclasses import asdict, dataclass
import fcntl
import hashlib
import inspect
import io
import json
import os
import re
from pathlib import Path
import shlex
from textwrap import indent
import time
import uuid

import max_throughput as base
import refined_capacity as refined


REPO = base.REPO
HERE = Path(__file__).resolve().parent
ROOT = base.ROOT / 'deeper-4096-16mib'
CAP = 16 << 20
RATES = (400000, 416000, 432000)
REPS = (1, 2, 3)
UNIT_PREFIX = 'junction-echo-max-'  # The shared stack scanner matches this prefix.
SOURCE_PINS = {
    'benchmark/phase_engine.c': '9064a06f7f6fa5d4adad1f85402328ac7b310107a9a72b6e580201726e72d232',
    'benchmark/phase_engine.h': '7ff12ee21c96beda9f36e5e4d89571800b1012e1e35aabb8e1d85a326cebc6a1',
    'benchmark/echo_client.py': '901303edb5b3b15d030516846ab2b40ce959f1c03e3ae53162c32dfbb2855c42',
    'benchmark/fast_client.py': '89a91497e5b67f68809afeceb262ab1203f502b0e41b197d55c2a0a2d09e5617',
    'extensions/sharded/build_engine.py': '65e064288ffd565ad6dc007b802a839e48c016590857cfe08f2b244d8eda4445',
    'extensions/sharded/client.py': '658f83a2a5f2124a71309921a18e8d0c282919d973969f19997c53878e80239b',
    'extensions/sharded/read_case.py': 'c254684ba642b81466f5a4dd7a15278c39bf0027e4daf5bbe48f1e63e4a6b49f',
    'extensions/sharded/verify_all.py': '402168def3fbd9973138e8e79be68a51d87d1f76ddfafcfe8e8a63df3e7ab005',
    'extensions/sharded/max_throughput.py': '751fd144bc752feca364625dca6ef7130a586b2e2134042f145934c3cce0b509',
    'extensions/sharded/refined_capacity.py': '9f8dc48be69277f00626359c52e153538ce2cc3cf6e0c4102fea44a1ac68be30',
    'extensions/sharded/run_case.py': '0d9af48ec8ef88e876dc1e5ec8f0bf9af7a89cbe9285f65de46d1e70add38e53',
    'extensions/sharded/stage.py': 'be6d3fef346fefec97213c726a2ecb37b9866fd1bf23751600860e5d4b0b2bba',
    'extensions/sharded/port_counters.py': 'aad01f3c4d2f054f5e04815523824242d0318e9237b87d239e2451e6001bba0d',
    'extensions/sharded/deeper-queue.md': '937befb4e8a71887dd7f9a9148f5db937bc97d61ec1bbf7b2a43e39b2b8cc64e',
}
LIVE_PINS = {
    'follow-up/burst/remote_trial.py': '28d59565f20d82dbb54121a0905f0e04ce5eca72709e90b7130807dcae745307',
    'follow-up/burst/stack_period.py': 'ac1bc551d4387da19a055b9bc09052b90f262a5f47bc0cfa77fad7d45f09e8bc',
    'follow-up/junction/configs.py': 'b4ffa60b509f17a50eeef0e564427c39747ec903c94cf625d86850d955082b7a',
    'artifacts/extension-2026-12-02/operations/host-command.py':
        '9162d8b3b0b60ee6a7cf5947727b734fbda721d2b3632b4d1b6e92845e4562d0',
}
FROZEN_PINS = {
    'client-stage.json': '5e78eae3dfd7015c1f531a41a01c8656f3d4c785bc5e947271756858c0704697',
    'identity-final.json': '582531921da52f45f9ef4115198703c915edbccd667cff64202cf84925dd1247',
    'current-placement.json': 'c10d6085ba76003cbc053b91eb1a60e0175d40576756b2102965667201a2f05f',
}
# Digests of the original interpreter and runtime objects in runtime-portable-v2.
GLIBC = {
    'direct': ('846ba13438a71104c075b065e1ca11741f2e723c36ad35b329ce04a467a2df14',
               '6b64ce7bd73094888e3f6ac60a90cb3164e94df15d50de90a415beb828d1e681'),
    'native': ('f5c91b8b540d32d0993e9a439d75ff048198eea2c5d093d4b8e66a6f88b19744',
               'a48a0cdf814a87b36a0862102f7c9f38d807c129069ddd6aa4081289f0254c81'),
}
C_LIMIT = '    MAX_OUTSTANDING_BYTES = 1 << 20,'
C_DEEP = '    MAX_OUTSTANDING_BYTES = 16 << 20,'
C_CAP_COMMENT = 'its share of arrivals and 1 MiB of frames'
C_PROOF = '\nuint32_t wr_shard_outstanding_bytes(void) { return MAX_OUTSTANDING_BYTES; }\n'
LIBRARY = 'sharded/libshard.so'
SIDECAR = 'sharded/libshard.so.build.json'
REPLAY_ERRORS = (AssertionError, AttributeError, StopIteration, IndexError, TypeError, *base.ERRORS)


@dataclass(frozen=True)
class Case(base.Case):
    @property
    def port(self):
        rate = self.rate * 4 // 5 if self.mode == 'linux' else self.rate
        return 42500 + RATES.index(rate) * 9 + (*base.ARMS, 'linux').index(self.mode) * 3 + self.rep


def schedule():
    for rep in REPS:
        for rate in (RATES[::-1] if rep % 2 else RATES):
            yield Case('linux', 4096, rate * 5 // 4, rep)
    for rep in REPS:
        for rate in (RATES if rep % 2 else RATES[::-1]):
            for arm in (base.ARMS if rep % 2 else base.ARMS[::-1]):
                yield Case(arm, 4096, rate, rep)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode() + b'\n'


def pinned(path, want):
    data = path.read_bytes()
    base.require(digest(data) == want, f'pinned input differs: {path}')
    return data


def change(text, old, new):
    base.require(text.count(old) == 1, f'source anchor drift: {old.splitlines()[0]}')
    return text.replace(old, new, 1)


def deeper_engine(source):
    return change(change(source, C_LIMIT, C_DEEP), C_CAP_COMMENT,
                  'its share of arrivals and 16 MiB of frames')


def generator():
    """Return the derived input files and independent expected compiled receipt."""
    originals = {name: pinned(REPO / name, sha) for name, sha in SOURCE_PINS.items()}
    source = originals['benchmark/phase_engine.c'].decode()
    deeper = deeper_engine(source).encode()
    old_sha, new_sha = digest(source.encode()), digest(deeper)
    builder = change(originals['extensions/sharded/build_engine.py'].decode(), old_sha, new_sha)
    builder = change(builder, '    receipt = {', f'    source += {C_PROOF!r}\n    receipt = {{')
    client = change(originals['extensions/sharded/client.py'].decode(), old_sha, new_sha)
    echo = change(originals['benchmark/echo_client.py'].decode(),
                  'MAX_OUTSTANDING_BYTES = 1 << 20', 'MAX_OUTSTANDING_BYTES = 16 << 20')
    files = {
        'sharded/client.py': client.encode(),
        'sharded/build_engine.py': builder.encode(),
        'sharded/source/phase_engine.c': deeper,
        'sharded/source/phase_engine.h': originals['benchmark/phase_engine.h'],
        'bench/fast_client.py': originals['benchmark/fast_client.py'],
        'bench/echo_client.py': echo.encode(),
    }
    # Compute the expected build identity from the pinned original transformation.
    vanilla = {}
    exec(compile(originals['extensions/sharded/build_engine.py'], 'vanilla build_engine.py', 'exec'),
         vanilla)
    generated_c, generated_h = vanilla['_engine_sources'](REPO / 'benchmark')
    generated_c = deeper_engine(generated_c) + C_PROOF
    expected = {
        'abi': 1, 'engine': 'spin-poll', 'platform': 'linux',
        'phase_engine.c': new_sha, 'phase_engine.h': digest(files['sharded/source/phase_engine.h']),
        'build_engine.py': digest(files['sharded/build_engine.py']),
        'generated_c_sha256_before_receipt': digest(generated_c.encode()),
        'generated_h_sha256': digest(generated_h.encode()),
        'compiler_flags': ['-std=c11', '-O3', '-Wall', '-Wextra', '-Werror', '-shared', '-fPIC'],
    }
    return files, expected


def build_on_client():
    """Standalone, boot-bound stage entry point sent as source over SSH."""
    import ctypes
    import fcntl
    import hashlib
    import json
    import os
    from pathlib import Path
    import subprocess
    import sys
    import tempfile
    import time

    action, path, boot, cutoff, manifest, expected_json = sys.argv[1:]
    path, cutoff = Path(path), int(cutoff)
    files, expected = json.loads(manifest), json.loads(expected_json)
    library = path / 'sharded/libshard.so'
    sidecar = path / 'sharded/libshard.so.build.json'

    def guard(seconds=0):
        if (sys.platform != 'linux' or path.resolve() != path or not path.is_absolute()
                or Path('/proc/sys/kernel/random/boot_id').read_text().strip() != boot
                or time.time() + seconds >= cutoff):
            raise SystemExit('client build gate closed')

    def sha(file):
        if file.resolve() != file or not file.is_file():
            raise SystemExit(f'expected a regular stage file: {file}')
        with file.open('rb') as stream:
            return hashlib.file_digest(stream, 'sha256').hexdigest()

    def attest(file):
        actual = sha(file)
        lib = ctypes.CDLL(str(file))
        lib.wr_shard_build_info.restype = ctypes.c_char_p
        lib.wr_shard_outstanding_bytes.restype = ctypes.c_uint32
        receipt = json.loads(lib.wr_shard_build_info())
        cap = lib.wr_shard_outstanding_bytes()
        if receipt != expected or cap != 16 << 20 or sha(file) != actual:
            raise SystemExit('unexpected compiled sender')
        return dict(boot=boot, library=actual, compiled_cap=cap, library_build=receipt)

    guard()
    if action == 'prepare':
        for relative in files:
            parent = (path / relative).parent
            if parent.resolve() != parent:
                raise SystemExit('unexpected stage directory')
            parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        return
    if action != 'build':
        raise SystemExit('unknown stage action')
    with (path / '.build.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if {name: sha(path / name) for name in files} != files:
            raise SystemExit('staged input hash mismatch')
        if not os.path.lexists(library) and not os.path.lexists(sidecar):
            guard(70)
            with tempfile.TemporaryDirectory(prefix='.deeper-build-', dir=path) as tmp:
                work = Path(tmp)
                built = work / library.name
                subprocess.run([sys.executable, '-I', '-B', str(path / 'sharded/build_engine.py'),
                                str(path / 'sharded/source'), str(built)],
                               check=True, timeout=65, stdout=sys.stderr)
                proof = attest(built)
                record = work / sidecar.name
                record.write_text(json.dumps(proof, sort_keys=True, separators=(',', ':')) + '\n')
                guard()
                os.link(built, library)
                os.link(record, sidecar)
        recorded_sha = sha(sidecar)
        recorded = json.loads(sidecar.read_bytes())
        if (recorded.get('boot') != boot or recorded.get('library_build') != expected
                or recorded.get('compiled_cap') != 16 << 20 or recorded.get('library') != sha(library)):
            raise SystemExit('missing or mismatched actual build sidecar')
        proof = attest(library)
        witness = json.dumps(proof, sort_keys=True, separators=(',', ':')).encode() + b'\n'
        if recorded_sha != hashlib.sha256(witness).hexdigest():
            raise SystemExit('missing or mismatched actual build sidecar')
        print(json.dumps(dict(build=proof, sidecar_sha256=sha(sidecar))))


def recipe(files):
    return dict(input_sha256={name: digest(contents) for name, contents in files.items()},
                builder_entry_sha256=digest(inspect.getsource(build_on_client).encode()), limit=CAP)


def prefix(host, files):
    return host['root'] + '/followup/echo-deeper-generator/' + digest(canonical(recipe(files)))


def stage_fields(host, files, build, sidecar_sha, vanilla):
    return {
        **{Path(name).name: sha for name, sha in recipe(files)['input_sha256'].items()},
        'recipe': recipe(files), 'prefix': prefix(host, files), 'boot': host['boot'],
        'library': build['library'], 'build_sidecar_sha256': sidecar_sha,
        'build': build, 'placement': vanilla['placement'], 'firmware': vanilla['firmware'],
    }


def validate_stage(record, sidecar, host, files, expected, vanilla):
    build = base.load(sidecar)
    library = build['library']
    base.require(isinstance(library, str) and len(library) == 64
                 and all(c in '0123456789abcdef' for c in library)
                 and library != vanilla['library'], 'invalid deeper library hash')
    base.require(build == dict(boot=host['boot'], library=library, compiled_cap=CAP,
                               library_build=expected), 'compiled cap or build receipt mismatch')
    base.require(base.sha(sidecar) == digest(canonical(build))
                 and record == stage_fields(host, files, build, base.sha(sidecar), vanilla),
                 'invalid deeper stage receipt')


def load_stage(root, host, files, expected, vanilla):
    path = root / 'client-stage.json'
    record = base.load(path)
    pinned(path, digest(canonical(record)))
    validate_stage(record, root / 'generator' / SIDECAR, host, files, expected, vanilla)
    return record


def archive_input(path, contents):
    if not path.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        base.publish(path, contents)
    pinned(path, digest(contents))


def plan(files):
    return dict(queue_cap_bytes=CAP, frames_per_connection=CAP // 4096, registered=256,
                active=64, client_cpus=base.CPUS, server_workers=1, warm_seconds=2,
                measure_seconds=5, drain_seconds=4, launch_at=base.LAUNCH_AT, stop_at=base.STOP_AT,
                source_sha256={**SOURCE_PINS, **LIVE_PINS,
                               str(HERE.relative_to(REPO) / Path(__file__).name): base.sha(Path(__file__))},
                frozen_inputs=FROZEN_PINS, generator=recipe(files),
                cases=[dict(sequence=i, **asdict(case), port=case.port, id=case.ident)
                       for i, case in enumerate(schedule(), 1)])


def campaign_inputs(root, files, *, initialize=False):
    expected_plan = plan(files)
    sealed = root / 'fixed-plan.json'
    if initialize:
        if not sealed.exists():
            base.require(not root.exists() or all(p.name == '.operator.lock' for p in root.iterdir()),
                         'initialize in a new campaign directory')
        archive_input(sealed, canonical(expected_plan))
        for name, path in base.FROZEN.items():
            archive_input(root / 'original' / name, pinned(path, FROZEN_PINS[name]))
        for name, contents in files.items():
            archive_input(root / 'generator' / name, contents)
    pinned(sealed, digest(canonical(expected_plan)))
    for name, contents in files.items():
        pinned(root / 'generator' / name, digest(contents))
    records = {name: json.loads(pinned(root / 'original' / name, sha))
               for name, sha in FROZEN_PINS.items()}
    return records['current-placement.json'], records['identity-final.json'], records['client-stage.json']


def live_helpers(hosts):
    base.require(__debug__, 'original stack and replay guards require assertions')
    base.require(hosts == base.run_case.hosts, 'physical placement mismatch')
    for name, sha in LIVE_PINS.items():
        pinned(REPO / name, sha)
    configs, stack = base.phase_helpers()
    remote = stack.sys.modules['remote_trial']
    base.require(Path(remote.__file__).resolve() == REPO / 'follow-up/burst/remote_trial.py'
                 and remote.placement == hosts and remote.LAUNCH_AT == base.LAUNCH_AT
                 and remote.STOP_AT == base.STOP_AT, 'shared guard identity mismatch')
    remote.check_live()
    return configs, stack, remote


def idle(root, hosts, stack, label):
    probes, inventory = base.probe(hosts), stack.inventory()
    base.event(root, label, dict(probes=probes, inventory=inventory))
    base.check_probe(hosts, None, None, probes)
    base.require(set(inventory) == set(base.ROLES) and all(
        not item['processes'] and not item['policies'] for item in inventory.values()),
        'pair is not idle')


def stage(root, hosts, identity, vanilla, files, expected):
    base.require(base.can_start(time.time(), 120), 'stage cutoff reached')
    _, stack, remote = live_helpers(hosts)
    idle(root, hosts, stack, 'stage-inventory')
    host = hosts['client']
    target = prefix(host, files)
    args = [target, host['boot'], min(base.LAUNCH_AT, base.STOP_AT),
            canonical(recipe(files)['input_sha256']).decode(), canonical(expected).decode()]
    program = inspect.getsource(build_on_client) + '\nbuild_on_client()\n'
    remote.get(host, ['python3', '-I', '-B', '-c', program, 'prepare', *args])
    for name, sha in recipe(files)['input_sha256'].items():
        remote.upload(host, root / 'generator' / name, target + '/' + name, sha)
    built = json.loads(remote.get(host, ['timeout', '-k', '3s', '75s', 'python3', '-I', '-B',
                                          '-c', program, 'build', *args], timeout=82))
    sidecar = root / 'generator' / SIDECAR
    archive_input(sidecar, canonical(built['build']))
    record = stage_fields(host, files, built['build'], built['sidecar_sha256'], vanilla)
    validate_stage(record, sidecar, host, files, expected, vanilla)
    check_deployment(root, hosts, identity, record)
    archive_input(root / 'client-stage.json', canonical(record))
    return record


def role_hashes(hosts, identity, stage, mode):
    server = hosts['server']['root']
    all_original = base.hashes_by_role(hosts, identity, stage)['server']
    if mode == 'linux':
        server_hashes = {server + '/bench/calibration_peer.py': identity['calibration_peer']}
    else:
        arm = 'native' if mode == 'native' else 'baseline'
        tree = f'{base.ORIGINAL}/{arm}'
        loader, libc = GLIBC[mode]
        keys = [tree + '/build/junction/junction_run', base.ORIGINAL + '/bench/echo-server',
                server + '/bench/observe_server.py', server + '/baseline/lib/caladan/iokerneld',
                server + '/directpath-qs.config']
        server_hashes = {key: all_original[key] for key in keys}
        server_hashes.update({
            tree + '/install/bin/ld.so': loader,
            tree + '/install/lib/ld-linux-x86-64.so.2': loader,
            tree + '/install/lib/libc.so.6': libc,
            tree + '/install/lib/libm.so.6':
                '39a07232b76a861b734331133b79dd02386aad93fa89bdca3efee30456702753',
        })
    client_files = {
        **stage['recipe']['input_sha256'], LIBRARY: stage['library'],
        SIDECAR: stage['build_sidecar_sha256'],
    }
    return {'server': server_hashes,
            'client': {stage['prefix'] + '/' + name: sha for name, sha in client_files.items()}}


def check_deployment(root, hosts, identity, stage):
    base.require(identity['host'] == hosts['server']['boot'], 'server identity boot mismatch')
    server = {}
    for mode in (*base.ARMS, 'linux'):
        hashes = role_hashes(hosts, identity, stage, mode)
        server.update(hashes['server'])
    for role, expected in [('server', server), ('client', hashes['client'])]:
        text = base.run_case.get(role, ['sha256sum', '--', *expected])
        actual = {line[66:]: line[:64] for line in text.splitlines()}
        base.event(root, 'deployment', dict(role=role, expected=expected, actual=actual))
        base.require(actual == expected, f'{role}: physical deployment mismatch')
    firmware = base.sharded_firmware()
    topology = base.run_case.get('client', ['lscpu', '-p=CPU,CORE,SOCKET,NODE'])
    base.event(root, 'client-placement', dict(firmware=firmware, topology=topology))
    base.require(firmware == stage['firmware'] == identity['client_firmware']
                 and topology == stage['placement'], 'client firmware or topology drift')
    query = "import json,os; print(json.dumps(dict(uid=os.getuid(),cwd=os.getcwd())))"
    return {role: json.loads(base.run_case.get(role, ['python3', '-c', query]))
            for role in base.ROLES}


FILE_GATE = """
import hashlib
files = json.loads(argv.pop(0))
client_stage = argv.pop(0)
for name, expected in files.items():
    with open(name, 'rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != expected:
            sys.exit(f'deployed input hash mismatch: {name}')
if client_stage:
    bench = Path(client_stage, 'bench')
    if set(p.name for p in bench.iterdir()) != {'fast_client.py', 'echo_client.py'}:
        sys.exit('unexpected client helper or bytecode in staged bench directory')
now, mono = time.time(), time.monotonic_ns()
if Path(remote, '.sealed').exists() or now + int(duration) + 4 >= min(int(launch), int(stop)):
    sys.exit('echo workload gate closed after deployment verification')
"""
LAUNCH_GATE = change(base.EXEC_GATE, "with Path(remote, '.launch.json').open('x') as out:",
                     FILE_GATE + "with Path(remote, '.launch.json').open('x') as out:")
LAUNCH_GATE = change(LAUNCH_GATE, 'dict(time=now, boot=boot, cgroup=',
                     'dict(time=now, monotonic_ns=mono, files=files, boot=boot, cgroup=')
SEAL_GATE = change(base.SEAL_AND_HASH, 'import hashlib, json, subprocess, sys\n',
                   'import hashlib, json, subprocess, sys, time\n')
SEAL_GATE = change(SEAL_GATE, "    print(json.dumps({'exists': root.is_dir(), 'unit_empty': True}))",
                   '    empty_ns = time.monotonic_ns()\n'
                   '    print(json.dumps(dict(exists=root.is_dir(), unit_empty=True, boot=boot,\n'
                   '                          unit=unit, monotonic_ns=empty_ns)))')


def ssh_argv(host, args):
    """Reconstruct the pinned run_case SSH argv using the archived host mapping."""
    return ['ssh', '-oBatchMode=yes', '-oConnectTimeout=8', '-oServerAliveInterval=5',
            '-oServerAliveCountMax=2', host['ssh'], shlex.join(list(map(str, args)))]


def observed_placement(root, stage, started):
    records = []
    for path in root.glob('client-placement-*.json'):
        match = re.fullmatch(r'client-placement-([0-9]{19})-[0-9a-f]{8}\.json', path.name)
        base.require(match is not None, 'malformed client-placement event name')
        if int(match[1]) < int(started * 1_000_000_000):
            records.append((int(match[1]), path))
    base.require(bool(records), 'missing prelaunch client placement')
    _, path = max(records)
    base.require(base.load(path) == {'firmware':stage['firmware'],'topology':stage['placement']},
                 'observed client placement or firmware differs')
    return dict(name=path.name, sha256=base.sha(path))


def trial_record(case, sequence, hosts, identity, stage, context, scheduler, token, started, root):
    base.require(len(token) == 32 and all(c in '0123456789abcdef' for c in token), 'bad token')
    base.require((scheduler is None) == (case.mode == 'linux'), 'wrong scheduler role')
    base.require(base.can_start(started), 'trial intent outside launch cutoff')
    base.require(set(context) == set(base.ROLES) and all(
        type(entry['uid']) is int and entry['uid'] > 0 and Path(entry['cwd']).is_absolute()
        for entry in context.values()), 'invalid launch user context')
    remote = {role: host['root'] + f'/followup/echo-deeper/{case.ident}-{token}'
              for role, host in hosts.items()}
    pid = scheduler['pid'] if scheduler else None
    argv = base.commands(case, hosts, remote, pid, context['server']['uid'])
    client = argv['client']
    client[client.index('--library') + 1] = stage['prefix'] + '/' + LIBRARY
    client[client.index('--bench-dir') + 1] = stage['prefix'] + '/bench'
    client[client.index(hosts['client']['root'] + '/sharded/client.py')] = (
        stage['prefix'] + '/sharded/client.py')
    deploy = role_hashes(hosts, identity, stage, case.mode)
    trial = dict(client_placement=observed_placement(root, stage, started), **asdict(case), ident=case.ident, port=case.port, sequence=sequence,
                 token=token, unit=UNIT_PREFIX + token + '.service', started=started,
                 remote=remote, scheduler=scheduler, user_context=context,
                 warmup=2 * case.rate, count=5 * case.rate, warm_seconds=2, measure_seconds=5,
                 source_sha256=plan_from_stage(stage), stage_sha256=digest(canonical(stage)),
                 server_argv=argv['server'], client_argv=client, deployment_sha256=deploy)
    trial['launch_argv'] = {}
    trial['ssh_argv'] = {}
    for role in base.ROLES:
        cmd = base.wrapped(case, role, trial)
        cmd[cmd.index(base.EXEC_GATE)] = LAUNCH_GATE
        split = len(cmd) - len(argv[role])
        cmd[split:split] = [canonical(deploy[role]).decode(), stage['prefix'] if role == 'client' else '']
        trial['launch_argv'][role] = cmd
        trial['ssh_argv'][role] = ssh_argv(hosts[role], cmd)
    return trial


def plan_from_stage(stage):
    return {**SOURCE_PINS, **LIVE_PINS,
            str(HERE.relative_to(REPO) / Path(__file__).name): base.sha(Path(__file__)),
            'compiled_sender': stage['library']}


def check_intent(case, sequence, trial, hosts, identity, stage, root):
    expected = trial_record(case, sequence, hosts, identity, stage, trial['user_context'],
                            trial['scheduler'], trial['token'], trial['started'], root)
    base.require(trial == expected, f'{case.ident}: intent, source or argv drift')


def metadata_attestation(capture, trial, meta, stage):
    """Check the actual raw producer, reported cap and loaded build before any metrics."""
    base.require(digest(canonical(stage)) == trial['stage_sha256']
                 and base.sha(capture.parent / 'client-stage.json') == trial['stage_sha256'],
                 'raw stage receipt mismatch')
    cfg = meta['config']
    paths = {
        'bench_dir': stage['prefix'] + '/bench', 'library': stage['prefix'] + '/' + LIBRARY,
        'output': trial['remote']['client'] + '/raw',
    }
    want = dict(**paths, host='10.10.1.1', port=trial['port'], rate=trial['rate'],
                size=4096, active=64, registered=256, warmup=trial['warmup'],
                count=trial['count'], shards=8, cpus=list(range(2, 10)),
                drain_seconds=4, drain_ns=4_000_000_000, max_outstanding_bytes_per_connection=CAP)
    base.require(all(cfg[k] == v for k, v in want.items()), 'reported cap or client configuration mismatch')
    base.require(meta['hashes']['library_build'] == stage['build']['library_build']
                 and stage['build']['compiled_cap'] == CAP
                 and stage['library'] == stage['build']['library'], 'actual raw build receipt mismatch')
    if meta['complete']:
        base.require(not meta['errors'] and len(meta['workers']) == 8, 'incomplete client evidence')
        for phase in meta['phases']:
            deadline = phase['epoch_ns'] + (phase['count'] - 1) * 1_000_000_000 // trial['rate']
            base.require(phase['deadline_ns'] == deadline + want['drain_ns'],
                         'phase drain deadline drift')
            for k, shard in enumerate(phase['shards']):
                base.require(shard['file'] == f"{phase['name']}-shard-{k}.bin"
                             and 0 <= shard['engine_stats']['high_water'] <= CAP // 4096
                             and shard['engine_stats']['error_status'] == 0,
                             'invalid shard filename, ring depth or engine status')


def private_auditors():
    """Run the unchanged row/peer checks with one added metadata attestation."""
    def source(name):
        name = f'extensions/sharded/{name}.py'
        return pinned(REPO / name, SOURCE_PINS[name]).decode()

    reader = {'checker_errors': REPLAY_ERRORS, 'describe_error': base.describe_error}
    anchor = "    assert all(m['hashes'][k]==stage[v] for k,v in expected.items())\n"
    text = change(source('read_case'), anchor, anchor + '    attest(d,j,m,stage)\n')
    order = 'assert np.all((when<=rel)&(rel<=sent)&(sent<=done))'
    text = change(text, order,
                  "assert np.all((when<=rel)&(rel<=sent)&(sent<=done)&(done<phase['deadline_ns']))")
    text = change(text, 'valid=True,measured=count,',
                  'valid=True,measured=count,measure_start_ns=epoch,measure_end_ns=last,')
    # Keep measured row metrics when only the independent peer/observer check fails.
    peer, end = "    if j['mode']=='linux':\n", '    return result\n'
    server_check = peer + text.split(peer, 1)[1].split(end, 1)[0]
    text = change(text, server_check, '    try:\n' + indent(server_check, '    ') +
                  '    except checker_errors as exc:\n'
                  '        result.update(valid=False,server_evidence_error=describe_error(exc))\n')
    reader['attest'] = metadata_attestation
    exec(compile(text, str(HERE / 'read_case.py'), 'exec'), reader)
    verifier = {'read': reader['read'], 'row_dtype': reader['DT'], 'numpy': reader['np']}
    text = change(source('verify_all'), 'from read_case import read\n', '')
    exec(compile(text, str(HERE / 'verify_all.py'), 'exec'), verifier)
    return verifier


def ring_failures(copy, metadata, auditors):
    """Verify overload flags against the binary records for implicated shards."""
    rings = {}
    for phase in metadata['phases']:
        name = phase['name']
        base.require(name in ('warmup', 'measure') and name not in rings, 'invalid phase name')
        rings[name] = []
        for shard in phase['shards']:
            reported = shard['status_counts'].get('overload', 0)
            if reported or shard['engine_stats']['error_status'] == 2:
                k = shard['shard_id']
                filename = f'{name}-shard-{k}.bin'
                base.require(0 <= k < 8 and shard['file'] == filename, 'invalid overload shard path')
                data = (copy / 'client/raw' / filename).read_bytes()
                base.require(digest(data) == shard['sha256'], 'overload shard digest mismatch')
                rows = auditors['numpy'].frombuffer(data, dtype=auditors['row_dtype'])
                count = int(auditors['numpy'].count_nonzero(rows['status'] == 2))
                base.require(count == reported and count > 0 and len(rows) == phase['count'] // 8,
                             'overload witness differs from raw rows')
                rings[name].append(k)
    return rings


def audit_capture(folder, trial, stage, auditors):
    closed = base.load(folder / 'closed.json')
    name = closed['capture']
    base.require(name.startswith('capture-') and Path(name).name == name, 'invalid capture name')
    copy = folder / name
    receipt = base.load(copy / 'trial.json')
    base.require(receipt == {**trial, 'mirrors': closed['mirrors'], **{
        role + '_exit': base.load(folder / (role + '-exit.json'))
        if (folder / (role + '-exit.json')).is_file() else None for role in base.ROLES}},
        'invalid capture intent, mirror or exit receipt')
    base.require(base.sha(folder / 'client-stage.json') == digest(canonical(stage)),
                 'trial stage receipt drift')
    seals = closed['sealed']
    base.require(set(seals) == set(base.ROLES) and all(
        witness['unit_empty'] is True and type(witness['exists']) is bool
        for witness in seals.values()), 'missing positive unit seal')
    base.require(set(closed['mirrors']) == {role for role in base.ROLES if seals[role]['exists']},
                 'missing mirror for sealed role')
    for role, sha in closed['mirrors'].items():
        archive = copy / (role + '.tar.gz')
        base.require(base.sha(archive) == sha, f'{role}: archive digest mismatch')
        manifest = base.load(copy / (role + '-remote-sha256.json'))
        base.require(manifest.get('.sealed') == digest(b''), f'{role}: missing archive seal')
        # The same independent tar inventory and positive archive/local/remote comparison.
        packed = auditors['inventory'](archive)
        unpacked = {}
        for path in (copy / role).rglob('*'):
            base.require(not path.is_symlink(), f'{role}: nonregular raw path {path}')
            if path.is_file():
                unpacked[str(path.relative_to(copy / role))] = base.sha(path)
        base.require(packed == unpacked == manifest, f'{role}: remote/archive/local digest mismatch')
    return copy, receipt, closed


def physical_status(folder, hosts, trial, launches, measure=None):
    before, after = (base.load(folder / f'{name}.json') for name in ('before', 'after'))
    stack = 'linux' if trial['mode'] == 'linux' else 'junction'
    for snapshot in (before, after):
        base.check_probe(hosts, stack, trial['scheduler'], snapshot)
    server_launch = launches['server']['time']
    client_launch = launches['client']['time']
    closed = base.load(folder/'closed.json')
    bracketed = (trial['started'] <= server_launch < client_launch and
                 max(before[r]['time'] for r in base.ROLES) < server_launch and
                 client_launch < min(after[r]['time'] for r in base.ROLES) and
                 max(after[r]['time'] for r in base.ROLES) <= closed['finished'])
    base.require(bracketed, 'placement probes do not bracket the role launches')
    network_clean, changes = base.counter_changes(before, after)
    physical = refined.port_results(folder, hosts)
    if 'roles' not in physical:
        return dict(network_clean=network_clean, counter_changes=changes, physical=physical,
                    physical_clean=False)
    ports_before, ports_after = (base.load(folder / f'ports-{name}.json') for name in ('before', 'after'))
    for role, port in physical['roles'].items():
        wire = port['ethtool_deltas']
        launch, after_start = launches[role]['monotonic_ns'], ports_after[role]['start_ns']
        port['launch_bracketed'] = ports_before[role]['end_ns'] < launch < after_start
        port['positive_packets'] = port['physical_packets_complete'] and all(
            wire[f'{d}_packets_phy'] > 0 for d in ('rx', 'tx'))
        port['clean'] = port['clean'] and port['launch_bracketed'] and port['positive_packets']
        if role == 'server':
            seal_path = folder / 'server-seal.json'
            seal = base.load(seal_path) if seal_path.is_file() else {}
            empty_ns = seal.get('monotonic_ns')
            port['seal_bracketed'] = bool(
                port['identity'] and seal.get('boot') == launches[role]['boot'] == port['identity']['boot']
                and seal.get('unit') == trial['unit'] and seal.get('unit_empty') is True
                and seal.get('exists') is True and type(empty_ns) is int and launch < empty_ns < after_start)
            port['clean'] = port['clean'] and port['seal_bracketed']
        if role == 'client' and measure is not None:
            port['measure_bracketed'] = launch <= measure[0] < measure[1] < after_start
            port['clean'] = port['clean'] and port['measure_bracketed']
    physical['clean'] = all(port['clean'] for port in physical['roles'].values())
    return dict(network_clean=network_clean, counter_changes=changes,
                physical=physical, physical_clean=physical['clean'])


def load_launches(copy, hosts, trial):
    launches = {}
    for role in base.ROLES:
        launch = base.load(copy / role / '.launch.json')
        base.require(launch['boot'] == hosts[role]['boot']
                     and base.can_start(launch['time'], base.service_budget(trial['mode'], role) + 4)
                     and launch['cgroup'] == '0::/system.slice/' + trial['unit']
                     and launch['files'] == trial['deployment_sha256'][role]
                     and type(launch['monotonic_ns']) is int and launch['monotonic_ns'] > 0,
                     f'{role}: invalid launch witness')
        launches[role] = launch
    return launches


def replay_case(folder, case, sequence, hosts, identity, stage, auditors):
    row = dict(**asdict(case), id=case.ident, sequence=sequence, port=case.port, valid=False,
               status='unstarted')
    if not (folder / 'intent.json').exists():
        return row
    row['control_errors'] = {}
    try:
        row['control_errors'] = {path.name: base.load(path)
                                 for path in sorted(folder.glob('*-error-*.json'))}
        trial = base.load(folder / 'intent.json')
        check_intent(case, sequence, trial, hosts, identity, stage, folder.parent)
        row.update(started=trial['started'], remote=trial['remote'], source_sha256=trial['source_sha256'])
        if not (folder / 'closed.json').is_file():
            row['status'] = 'capture_pending'
            return row
        copy, receipt, closed = audit_capture(folder, trial, stage, auditors)
        row.update(capture=copy.name, finished=closed['finished'], mirrors=receipt['mirrors'],
                   **{role + '_exit': receipt[role + '_exit'] for role in base.ROLES})
        missing = sorted(set(base.ROLES) - receipt['mirrors'].keys())
        if missing:
            row.update(status='partial_capture', missing_mirrors=missing)
            return row
        if not (copy / 'client/raw/metadata.json').is_file():
            row['status'] = 'missing_client_metadata'
            return row
        row.update(auditors['read'](copy))
        if not row['valid']:
            meta = base.load(copy / 'client/raw/metadata.json')
            rings = ring_failures(copy, meta, auditors)
            row['ring_overflow_shards'] = rings
            if rings.get('warmup'):
                row['status'] = 'warmup_ring_overflow'
            elif rings.get('measure'):
                row['status'] = 'measured_ring_overflow'
            elif not meta['complete'] or receipt['client_exit'] != 0:
                row['status'] = 'client_failed'
            else:
                row['status'] = 'reference_failed' if case.mode == 'linux' else 'server_failed'
            return row
        launches = load_launches(copy, hosts, trial)
        row['launches'] = launches
        try:
            measure = row['measure_start_ns'], row['measure_end_ns']
            row.update(physical_status(folder, hosts, trial, launches, measure))
        except REPLAY_ERRORS as error:
            row.update(network_clean=False, physical_clean=False, network_error=base.describe_error(error))
        if not row['network_clean'] or not row['physical_clean']:
            row['status'] = 'network_evidence'
        elif not row['timely']:
            row['status'] = 'client_pacing'
        elif (base.reserve(row) if case.mode == 'linux' else base.sustainable(row)):
            row['status'] = 'sustained'
        elif case.mode != 'linux' and base.adverse(row):
            row['status'] = 'measured_adverse'
        else:
            row['status'] = 'reference_failed' if case.mode == 'linux' else 'mixed_or_nonadverse'
    except REPLAY_ERRORS as error:
        row.update(valid=False, status='evidence_failed', evidence_error=base.describe_error(error))
    return row


def endpoints(rows):
    """Apply the original thresholds separately for each path and offered rung."""
    lookup = {(r['mode'], r['rate'], r['rep']): r['status'] for r in rows}
    report = {}
    for arm in base.ARMS:
        rungs = []
        for rate in RATES:
            reserve_rate = rate * 5 // 4
            trials = [lookup.get((arm, rate, rep), 'unstarted') for rep in REPS]
            reserves = [lookup.get(('linux', reserve_rate, rep), 'unstarted') for rep in REPS]
            rungs.append(dict(rate=rate, trials=trials, sustainable=trials.count('sustained'),
                              adverse=trials.count('measured_adverse'), reserve_rate=reserve_rate,
                              reserves=reserves, reserve_support=reserves.count('sustained')))
        lower = max((r['rate'] for r in rungs if r['sustainable'] == 3), default=None)
        upper = min((r['rate'] for r in rungs if lower is not None and r['rate'] > lower
                     and r['adverse'] == r['reserve_support'] == 3), default=None)
        status = 'bracketed' if upper is not None else 'lower_bound' if lower else 'unresolved'
        report[arm] = dict(lower=lower, upper=upper, status=status, rungs=rungs)
    return report


def replay(root, files, expected):
    base.require(__debug__, 'original row validation requires assertions')
    hosts, identity, vanilla = campaign_inputs(root, files)
    stage = load_stage(root, hosts['client'], files, expected, vanilla)
    auditors = private_auditors()
    rows = [replay_case(root / case.ident, case, seq, hosts, identity, stage, auditors)
            for seq, case in enumerate(schedule(), 1)]
    result = dict(plan=plan(files), stage_sha256=digest(canonical(stage)), trials=rows,
                  status_counts=dict(Counter(row['status'] for row in rows)), arms=endpoints(rows))
    columns = ('sequence', 'id', 'mode', 'rate', 'rep', 'port', 'status', 'valid', 'complete',
               'warmup', 'measured', 'achieved', 'p99_us', 'release_p99_us', 'release_lag_p999_us',
               'timely', 'within_rate', 'interior_shortfall_streak', 'completed_by_second',
               'network_clean', 'physical_clean', 'server_exit', 'client_exit', 'capture')
    output = io.StringIO(newline='')
    writer = csv.DictWriter(output, columns, extrasaction='ignore', lineterminator='\n')
    writer.writeheader()
    for row in rows:
        writer.writerow({**row, 'warmup': 2 * row['rate'],
                         'completed_by_second': json.dumps(row.get('completed_by_second'))})
    # Immutable generations permit replay while acquisition continues and keep prior reports.
    csv_bytes = output.getvalue().encode()
    json_bytes = canonical(result)
    destination = root / 'replay' / digest(json_bytes)
    archive_input(destination / 'summary.csv', csv_bytes)
    archive_input(destination / 'summary.json', json_bytes)
    return destination


def seal_trial(folder, trial, hosts):
    witnesses = {}
    for role in base.ROLES:
        try:
            reply = json.loads(base.run_case.get(role, [
                'sudo', '-n', 'python3', '-c', SEAL_GATE, hosts[role]['boot'],
                trial['remote'][role], trial['unit'], 'seal']))
            base.require(reply['unit_empty'] is True, f'{role}: workload service remains populated')
            witnesses[role] = reply
        except REPLAY_ERRORS as error:
            base.event(folder, role + '-seal-error', base.describe_error(error))
    base.event(folder, 'seal', witnesses)
    return witnesses


def close_trial(root, folder, trial, hosts, *, same_window):
    """Stop and positively seal both units before collecting any role's files."""
    witnesses = seal_trial(folder, trial, hosts)
    base.require(set(witnesses) == set(base.ROLES), 'both unit seals are required')
    if same_window:
        # Keep the seal paired with the counter snapshot when a mirror needs retrying.
        base.once(folder / 'server-seal.json', witnesses['server'])
        try:
            base.once(folder / 'ports-after.json', refined.collect_ports(hosts))
        except REPLAY_ERRORS as error:
            base.event(folder, 'ports-after-error', base.describe_error(error))
        try:
            base.once(folder / 'after.json', base.probe(hosts, trial['scheduler']))
        except REPLAY_ERRORS as error:
            base.event(folder, 'after-error', base.describe_error(error))
    archive_input(folder / 'client-stage.json', (root / 'client-stage.json').read_bytes())
    try:
        copy, transfers = base.capture(folder, trial, witnesses)
        base.once(folder / 'closed.json', dict(capture=copy.name, mirrors=transfers,
                                               sealed=witnesses, finished=time.time()))
    except REPLAY_ERRORS as error:
        base.event(folder, 'capture-error', base.describe_error(error))
        raise


def run(root, hosts, identity, stage):
    cases = list(enumerate(schedule(), 1))
    remaining = []
    pending = []
    for seq, case in cases:
        folder = root / case.ident
        if (folder / 'intent.json').is_file():
            base.require(not remaining and not pending, 'trial ledger has a missing or pending predecessor')
            trial = base.load(folder / 'intent.json')
            check_intent(case, seq, trial, hosts, identity, stage, root)
            if not (folder / 'closed.json').is_file():
                pending.append((folder, trial))
        else:
            remaining.append((seq, case))
    base.require(len(pending) <= 1, 'multiple unsealed trials require operator review')
    if not base.can_start(time.time(), 96):
        base.event(root, 'cutoff', dict(last_launch=base.LAUNCH_AT, stop=base.STOP_AT,
                                        pending=[t['ident'] for _, t in pending]))
        return
    configs, stack, _ = live_helpers(hosts)
    for folder, trial in pending:
        # Retain existing within-trial snapshots. A later snapshot cannot replace a missing one.
        close_trial(root, folder, trial, hosts, same_window=False)
    idle(root, hosts, stack, 'run-inventory')
    if not remaining:
        stack.transition('linux')
        idle(root, hosts, stack, 'final-inventory')
        return
    context = check_deployment(root, hosts, identity, stage)

    for target in ('linux', 'junction'):
        selected = [(seq, case) for seq, case in remaining
                    if (case.mode == 'linux') == (target == 'linux')]
        if not selected or not base.can_start(time.time(), 240):
            continue
        idle(root, hosts, stack, target + '-inventory')
        if not base.can_start(time.time(), 240):
            break
        if target == 'junction':
            with configs.phase('fast10'):
                pass
        with stack.period(target):
            scheduler = (base.load(base.run_case.ops / 'current-scheduler.json')
                         if target == 'junction' else None)
            for seq, case in selected:
                if not base.can_start(time.time(), 130):
                    break
                before = base.probe(hosts, scheduler)
                base.check_probe(hosts, target, scheduler, before)
                ports = refined.collect_ports(hosts)
                started = time.time()
                if not base.can_start(started):
                    break
                token = uuid.uuid4().hex
                trial = trial_record(case, seq, hosts, identity, stage, context, scheduler, token, started, root)
                base.require(all(trial['ssh_argv'][role] == base.run_case.ssh(role, trial['launch_argv'][role])
                                 for role in base.ROLES), 'SSH command drift')
                folder = root / case.ident
                folder.mkdir(mode=0o700, exist_ok=True)
                base.once(folder / 'intent.json', trial)
                try:
                    base.once(folder / 'before.json', before)
                    base.once(folder / 'ports-before.json', ports)
                    base.run_workload(case, folder, trial)
                finally:
                    close_trial(root, folder, trial, hosts, same_window=True)
                print(case.ident, 'sealed and archived', flush=True)
        if any(not (root / case.ident / 'closed.json').is_file() for _, case in selected):
            break
    # After a failed seal, leave stack ownership to guarded recovery. Otherwise restore Linux.
    if time.time() < base.LAUNCH_AT:
        idle(root, hosts, stack, 'rollback-inventory')
        stack.transition('linux')
        idle(root, hosts, stack, 'final-inventory')
    base.event(root, 'acquisition-end', dict(last_launch=base.LAUNCH_AT, stop=base.STOP_AT,
                                           closed=sum((root / case.ident / 'closed.json').is_file()
                                                      for _, case in cases)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('action', choices=('plan', 'stage', 'run', 'replay'))
    args = parser.parse_args()
    root = args.root.resolve()
    base.require(__debug__, 'assertions are required by the frozen study')
    files, expected = generator()
    if args.action == 'plan':
        print(canonical(plan(files)).decode(), end='')
        return
    if args.action == 'replay':
        print(replay(root, files, expected))
        return

    # Only the operator invokes a live action. Serialize it against the other live action.
    base.require(not any(root == path or root.is_relative_to(path) for path in (
        base.ROOT / 'refined-4096', base.ROOT / '4096', base.ROOT / '64', base.run_case.e / 'sharded')),
        'use a separate campaign directory')
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / '.operator.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            hosts, identity, vanilla = campaign_inputs(root, files, initialize=args.action == 'stage')
            if args.action == 'stage':
                record = stage(root, hosts, identity, vanilla, files, expected)
                print(record['prefix'])
            else:
                record = load_stage(root, hosts['client'], files, expected, vanilla)
                run(root, hosts, identity, record)
        except (KeyboardInterrupt, *REPLAY_ERRORS) as error:
            base.event(root, 'campaign-error', base.describe_error(error))
            raise


if __name__ == '__main__':
    main()
