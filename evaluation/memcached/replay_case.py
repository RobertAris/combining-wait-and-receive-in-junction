"""Rebuild a single physical trial from its SHA-256-verified inputs and outputs."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

from occupancy import REPO, reduce
from treatments import treatment

STUDY = (REPO / 'artifacts/memcached-load').resolve()
SERVER = '/users/jahnke/junction-331446/server'
EXPECTED_OBJECTS = {
    'cache/memcached': '183fe2ccb6db8942c70c1dba63cb5b23a398e26193837c1b4f36e742dc6a2713',
    'cache/libevent-2.1.so.7': '71c7a19af7f4784955e3a473a47225596906b7b0a43f89570168e01235c85375',
    'native/install/lib/libc.so.6': 'a48a0cdf814a87b36a0862102f7c9f38d807c129069ddd6aa4081289f0254c81',
    'native/install/lib/ld-linux-x86-64.so.2': 'f5c91b8b540d32d0993e9a439d75ff048198eea2c5d093d4b8e66a6f88b19744',
    'foreground.config': 'a15b98027602f62ea050345677afd123b32d27eb6848c90c4524ad814acdfe33',
    'baseline/lib/caladan/iokerneld': '79f43446fe6906a70e5723a68f836ce202760f37627b40ec4673abd2c0f7bb45',
}
RUNTIMES = {
    'cache/junction_run': '132cc20350c47f3a25d7d3b97379cedcbc537abcea7af261dd3b00c76fe60e3b',
    'cache/stock-junction_run': '3b9016cdf72c50c175f1a96f719b0e69f595efe9ff1e26c5c243192ca9129900',
}

def read(path):
    return json.loads(path.read_text())

def require(ok, message):
    if not ok:
        raise ValueError(message)

def extract(src, digest, dest):
    with src.open('rb') as stream:
        require(hashlib.file_digest(stream, 'sha256').hexdigest() == digest, f'archive hash mismatch {src}')
    dest.mkdir()
    subprocess.run(['tar', '-xf', src, '-C', dest], check=True)

def check_identity(folder, arm, edition='production'):
    ident = read(folder / 'live-identity.json')
    runtime,app,flags,pins=treatment(arm,edition,STUDY,local=True)
    expected={rel:h for rel,h in EXPECTED_OBJECTS.items() if rel!='cache/memcached'}
    expected.update(pins)
    for rel,digest in expected.items():
        require(ident['objects'].get(f'{SERVER}/{rel}')==digest,f'changed mapped object {rel}')
    argv = ident['argv']
    require(ident['arm'] == arm and argv[0] == f'{SERVER}/{runtime}', 'live treatment mismatch')
    expected_argv = [f'{SERVER}/{runtime}',f'{SERVER}/foreground.config',
        f'--interpreter_path={SERVER}/native/install/bin/ld.so',f'--glibc_path={SERVER}/native/install/lib/',
        f'--ld_path={SERVER}/cache','--env',*flags,'--uid=20013','--gid=5201','--port=42','--',
        f'{SERVER}/{app}','-l','10.10.1.1','-p','44251','-U','0','-t','1',
        '-m','64','-c','2048','-B','ascii','-W','-X','-A']
    require(argv == expected_argv,'changed process arguments')
    return ident

def validate_sender(study, group, plan, args, *, fast=False, allocation_path=None):
    allocation = (study / 'ops/allocation.json' if allocation_path is None else allocation_path).read_bytes()
    binding = json.loads(allocation)
    require(group['allocation_sha256'] == hashlib.sha256(allocation).hexdigest(),'allocation digest')
    require(group['boot'] == binding['client_boot_id'] and group['service'] == binding['service'], 'sender endpoint')
    require(group['binary_sha256'] == binding['client_sha256'] and group['cpus'] == list(range(4,16)), 'sender identity')
    require(not group['vm'] and not group['diagnostic'], 'sender mode')
    require(group['command'][1:3] == ['plans/' + args['plan'], 'runs/' + args['id']], 'case/plan binding')
    require(plan['arguments']['directory'] == 'plans/' + args['plan'], 'plan name')
    require(tuple(plan['arguments'][k] for k in ('shards','sockets','seconds')) == (12,1200,12), 'workload')
    for shard in group['shards']:
        cpu = shard['shard'] + 4
        require(shard['cpu'] == cpu and shard['affinity'] == [cpu] and shard['exact_elf']
                and shard['observed_binary_sha256'] == binding['client_sha256']
                and shard['reported_pid'] == shard['pid'], 'sender shard identity')
    if not fast:
        require(int(group['before']['curr_items']) == 4096 and int(group['before']['cmd_set']) == 4096, 'prefill')
        require(int(group['after']['get_misses']) == 0, 'cache miss')
    return {k: plan['arguments'][k] for k in ('rate','seed','sockets','shards','seconds')}

def retransmits(before, after):
    def tcp(path):
        lines = [x.split()[1:] for x in path.read_text().splitlines() if x.startswith('Tcp:')]
        return int(dict(zip(*lines))['RetransSegs'])
    return tcp(after) - tcp(before)

def replay(study, ident, *, cpu_only=False, service_only=False, reference=False):
    from score import score
    directory = study / ('reference' if reference else 'runs') / ident
    args = read(directory/'arguments.json')
    receipt = read(directory/'complete.json')
    require(args['id'] == ident,'case ID')
    result = dict(arguments=args, archives=receipt)
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        roles = ['client'] if service_only else ['client','server','clock']
        for role in roles:
            name = role + '.tar.zst'
            extract(directory/name, receipt[name], base/role)
        group = read(base/'client/group.json')
        if not cpu_only:
            name = args['plan'] + '.tar.zst'
            extract(study/'plans'/name, receipt[name], base/'plan')
            manifest = read(base/'plan/schedule.json')
            result['workload'] = validate_sender(study, group, manifest, args, fast=args.get('fast',False))
            result['service'] = score(base/'plan',base/'client')
            from operation_score import by_operation
            result['operations'] = by_operation(base/'plan',base/'client')
            counts = {'offered':'offered','wall_replies':'wall_replies','by_end':'validated_by_end',
                      'drain':'drain_valid','timeout':'timeout','errors':'errors'}
            for field,primary in counts.items():
                require(sum(row[field] for row in result['operations'].values())==result['service'][primary],
                        'per-operation reconciliation '+field)
            result['service_stats'] = {k: group['after'].get(k) for k in ('cmd_get','cmd_set','get_hits','get_misses','rejected_connections','evictions')}
        if not service_only:
            result['cpu'] = reduce(args, base/'server', base/'client', base/'clock')
            if (base/'server/live-identity.json').exists():
                result['live_identity'] = check_identity(base/'server', args['arm'],args.get('edition','production'))
            elif ident.startswith(('b','prof-b','slot-b','fuse-b','get-b','shape-b','ctrl-b','one-b','pc-b')):
                raise ValueError('missing live treatment identity')
        if ident.startswith('prof-b') and not service_only:
            from transport import socket_counters
            result['data_socket_counters'] = socket_counters(base/'clock',group,ident)
        counters = base / ('client' if reference else 'clock')
        if (counters/'snmp-before').is_file():
            result['client_host_retransmits'] = retransmits(counters/'snmp-before', counters/'snmp-after')
    return result

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('id')
    parser.add_argument('output',type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--cpu-only',action='store_true')
    mode.add_argument('--service-only',action='store_true')
    parser.add_argument('--reference',action='store_true')
    args = parser.parse_args()
    result = replay(STUDY, args.id, cpu_only=args.cpu_only, service_only=args.service_only or args.reference,
                    reference=args.reference)
    args.output.write_text(json.dumps(result,indent=2,allow_nan=False)+'\n')
