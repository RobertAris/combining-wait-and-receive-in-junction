"""Offline reducer for the sealed 4 KiB refinement on the original host pair."""
import argparse
from collections import Counter, deque
import csv
import hashlib
import json
import math
from pathlib import Path
import re
import shlex
import struct
import tempfile

import refined_capacity as refined

base = refined.base
NS = 1_000_000_000
CPUS = list(range(2, 10))
RING_BYTES = 1 << 20
DRAIN_NS = 4 * NS
RAW_ROW = struct.Struct('<QQQII')
ROW_FIELDS = ['release_ns', 'send_ns', 'complete_ns', 'bytes_sent', 'status']
STATUSES = ['unscheduled', 'ok', 'overload', 'timeout', 'corrupt', 'eof',
            'unexpected_data', 'io_error', 'aborted', 'send_attempt_limit']
MOTION_COUNTERS = ('rx_bytes_phy', 'tx_bytes_phy', 'rx_packets_phy', 'tx_packets_phy')
GENERATOR_HASHES = {
    'library_sha256': 'library', 'producer_sha256': 'client.py',
    'fast_client_sha256': 'fast_client.py', 'echo_client_sha256': 'echo_client.py',
}
BUILD_SOURCES = ('build_engine.py', 'phase_engine.c', 'phase_engine.h')
DATA_ERRORS = (*base.ERRORS, AssertionError, AttributeError, IndexError, TypeError,
               OverflowError, ImportError, EOFError)
PLAN = 'fixed-plan.json'
INPUTS = 'inputs.json'


def timestamp(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def uint(value):
    return type(value) is int and 0 <= value < 2**64


def event_time(path):
    match = re.fullmatch(r'[a-z-]+-([0-9]{19})-[a-f0-9]{8}\.json', path.name)
    base.require(match is not None, f'invalid event filename {path.name}')
    return int(match[1])


def campaign(root, design=refined):
    hosts, identity, stage = base.campaign_inputs(root)
    inputs = base.load(root / INPUTS)
    base.require(inputs['sha256'] == {name: base.sha(path) for name, path in base.FROZEN.items()},
                 'campaign input hashes differ from original staged artifacts')
    plan = base.load(root / PLAN)
    contract = json.loads(json.dumps(design.contract()))
    base.require(plan['contract'] == contract, 'sealed refinement contract mismatch')
    sealed = plan['sealed_ns']
    base.require(uint(sealed) and 0 < sealed < base.LAUNCH_AT * NS, 'invalid plan seal timestamp')
    expected = dict(sources=base.source_hashes(), launch_at=base.LAUNCH_AT,
                    stop_at=base.STOP_AT, registered=256, active=64, cpus=base.CPUS,
                    warm=2, measure=5)
    base.require(all(inputs[k] == v for k, v in expected.items()), 'original campaign input drift')
    base.require(identity['host'] == base.BOOTS['server']
                 and identity['client_firmware'] == stage['firmware'],
                 'frozen identity or client firmware mismatch')
    role_hashes = base.hashes_by_role(hosts, identity, stage)
    base.require(all(re.fullmatch(r'[0-9a-f]{64}', digest)
                     for hashes in role_hashes.values() for digest in hashes.values()),
                 'invalid frozen role digest')
    events = sorted((event_time(p), p) for pattern in ('deployment-*.json', 'client-placement-*.json')
                    for p in root.glob(pattern))
    return hosts, stage, role_hashes, events, sealed, {
        'sealed_ns': sealed, 'plan_sha256': base.sha(root / PLAN),
        'inputs_sha256': base.sha(root / INPUTS), 'inputs': inputs, 'contract': contract,
    }


def deployment(events, sealed, started, role_hashes, stage):
    """Match the latest deployment and placement receipts preceding the intent."""
    roles = {}
    placement = None
    for tick, path in events:
        if tick / NS > started:
            break
        base.require(tick > sealed, 'deployment predates the sealed refinement plan')
        if path.name.startswith('client-placement-'):
            placement = tick, path
        else:
            report = base.load(path)
            role = report['role']
            base.require(role in base.ROLES, 'unexpected deployment role')
            roles[role] = tick, path, report
    if placement is None or set(roles) != set(base.ROLES):
        raise FileNotFoundError('deployment or client placement receipt unavailable')
    for role, (tick, _, report) in roles.items():
        base.require(tick < placement[0] and report['expected'] == report['actual'] == role_hashes[role],
                     f'{role}: deployed role hashes differ from frozen inputs')
    report = base.load(placement[1])
    base.require(report['firmware'] == stage['firmware'] and report['topology'] == stage['placement'],
                 'deployed client topology or firmware differs from frozen inputs')
    topology = [list(map(int, line.split(','))) for line in report['topology'].splitlines()
                if line and not line.startswith('#')]
    pinned = [entry[1:3] for entry in topology if entry[0] in CPUS]
    base.require(len(pinned) == len({tuple(core) for core in pinned}) == 8,
                 'sender CPUs do not map to eight distinct physical cores')
    return {**{role: roles[role][1].name for role in base.ROLES}, 'placement': placement[1].name}


def launch_arguments(case, trial, hosts):
    base.require(trial['source_sha256'] == base.source_hashes(), 'intent source hashes differ')
    base.require(set(trial['user_context']) == set(base.ROLES), 'invalid launch user contexts')
    for role in base.ROLES:
        context = trial['user_context'][role]
        base.require(type(context['uid']) is int and context['uid'] > 0
                     and Path(context['cwd']).is_absolute(), f'{role}: invalid launch user context')
    wrapped = {role: base.wrapped(case, role, trial) for role in base.ROLES}
    base.require(trial['launch_argv'] == wrapped, 'systemd launch argv differs')
    # Use the archived management address. Construct argv without calling SSH.
    ssh = {role: ['ssh', '-oBatchMode=yes', '-oConnectTimeout=8', '-oServerAliveInterval=5',
                  '-oServerAliveCountMax=2', hosts[role]['ssh'], shlex.join(wrapped[role])]
           for role in base.ROLES}
    base.require(trial['ssh_argv'] == ssh, 'SSH launch argv differs')


def launch_witnesses(case, folder, copy, trial, closed, cell):
    base.require(set(closed['mirrors']) == set(base.ROLES), 'missing role capture')
    base.require(set(closed['sealed']) == set(base.ROLES) and
                 all(closed['sealed'][role] == {'exists': True, 'unit_empty': True} for role in base.ROLES),
                 'role capture lacks positive seal')
    for role in base.ROLES:
        launch = base.load(copy / role / '.launch.json')
        at = launch['time']
        duration = base.service_budget(case.mode, role)
        base.require(timestamp(at) and trial['started'] <= at < closed['finished']
                     and base.can_start(at, duration + 4) and launch['boot'] == base.BOOTS[role]
                     and launch['cgroup'] == '0::/system.slice/' + trial['unit'],
                     f'{role}: invalid remote launch witness')
        before, after = (base.load(folder / name)[role]['time'] for name in ('before.json', 'after.json'))
        base.require(timestamp(before) and timestamp(after) and
                     before < at < after <= closed['finished'],
                     f'{role}: placement observation does not bracket launch')
        cell[role + '_launch_s'] = at
        cell[role + '_probe_before_s'] = before
        cell[role + '_probe_after_s'] = after
    server, client = (cell[role + '_launch_s'] for role in base.ROLES)
    base.require(max(cell[role + '_probe_before_s'] for role in base.ROLES)
                 < server < client < min(cell[role + '_probe_after_s'] for role in base.ROLES),
                 'role launch order or placement observation mismatch')
    exits = base.load(copy / 'trial.json')
    for role in base.ROLES:
        code = base.load(folder / (role + '-exit.json'))
        base.require(type(code) is int and type(exits[role + '_exit']) is int
                     and code == exits[role + '_exit'], f'{role}: exit receipt mismatch')
        cell[role + '_exit'] = code


def physical_ports(folder, hosts, cell):
    """Preserve the observer's named deltas and its uncertainty in interval length."""
    observed = refined.port_results(folder, hosts)
    if 'roles' not in observed:
        cell['port_reason'] = observed['reason']
        return False
    before, after = (base.load(folder / f'ports-{phase}.json') for phase in ('before', 'after'))
    ports = {}
    for role in base.ROLES:
        result = observed['roles'][role]
        windows = {phase: {key: snapshot[role].get(key) for key in ('start_ns', 'end_ns')}
                   for phase, snapshot in (('before', before), ('after', after))}
        measured = result['ethtool_deltas']
        positive = all(type(measured[k]) is int and measured[k] > 0 for k in MOTION_COUNTERS)
        clean = result['clean'] and result['loss_counters_complete'] and positive
        fractions = {}
        if result['valid']:
            interval = result['interval']
            link_bps = result['identity']['speed_mbps'] * 1_000_000
            for direction in ('rx', 'tx'):
                octet_bits_ns = measured[direction + '_bytes_phy'] * 8 * NS
                fraction = result[direction + '_link_fraction']
                fractions[direction] = {
                    'link_fraction_min': octet_bits_ns / (link_bps * interval['max_ns']),
                    'link_fraction_midpoint': fraction,
                    'link_fraction_max': octet_bits_ns / (link_bps * interval['min_ns']),
                    'headroom_fraction_midpoint': 1 - fraction,
                }
        ports[role] = {**result, 'brackets': windows, 'decision_clean': clean,
                       'positive_physical_bytes_and_packets': positive, 'utilization': fractions}
    cell['ports'] = ports
    return all(result['decision_clean'] for result in ports.values())


def client_metadata(copy, trial, stage):
    raw = copy / 'client/raw'
    meta = base.load(raw / 'metadata.json')
    argv = trial['client_argv']
    config = dict(host=argv[argv.index('--host') + 1], port=trial['port'], size=trial['size'],
                  registered=256, active=64, rate=trial['rate'], warmup=trial['warmup'],
                  count=trial['count'], cpus=CPUS, shards=8, drain_seconds=4, drain_ns=DRAIN_NS,
                  max_outstanding_bytes_per_connection=RING_BYTES,
                  max_send_attempts_per_request=trial['size'] + 256)
    for k in ('library', 'output', 'bench_dir'):
        config[k] = argv[argv.index('--' + k.replace('_', '-')) + 1]
    base.require(meta['schema_version'] == 1 and meta['generator'] == 'sharded-spin-poll'
                 and meta['environment']['platform'] == 'linux'
                 and meta['environment']['socketpair_fixture'] is False
                 and all(meta['config'][k] == v for k, v in config.items()),
                 'generator configuration or ring cap mismatch')
    hashes = meta['hashes']
    build = hashes['library_build']
    base.require(all(hashes[k] == stage[name] for k, name in GENERATOR_HASHES.items())
                 and all(build[k] == stage[k] for k in BUILD_SOURCES)
                 and (build['abi'], build['engine'], build['platform']) == (1, 'spin-poll', 'linux'),
                 'generator binary or source hashes differ')
    layout = dict(format=RAW_ROW.format, row_bytes=RAW_ROW.size, fields=ROW_FIELDS,
                  status_codes=STATUSES, clock='CLOCK_MONOTONIC',
                  phase_index='first_phase_index + phase_index_stride * local_row_index',
                  global_id='first_global_id + phase_index', connection='phase_index % active',
                  intended_ns='epoch_ns + floor(phase_index * 1000000000 / rate)')
    base.require(all(meta['raw_rows'][k] == v for k, v in layout.items()), 'raw row layout drift')
    base.require(len(meta['workers']) == 8, 'invalid worker count')
    threads = set()
    for k, worker in enumerate(meta['workers']):
        pin = {'affinity': [CPUS[k]], 'cpu': CPUS[k]}
        tid = worker['native_thread_id']
        base.require(uint(tid) and tid > 0 and tid not in threads
                     and worker['shard_id'] == k and worker['requested_cpu'] == CPUS[k]
                     and worker['connection_indices'] == list(range(k, 64, 8))
                     and worker['startup_placement'] == pin and worker['startup_error'] is None,
                     f'shard {k}: invalid worker topology or startup')
        threads.add(tid)
    base.require(len(meta['phases']) == 2, 'expected exactly two client phases')
    for phase, name, first, count in zip(meta['phases'], ('warmup', 'measure'), (0, trial['warmup']),
                                         (trial['warmup'], trial['count']), strict=True):
        base.require((phase['name'], phase['first_global_id'], phase['count']) == (name, first, count)
                     and len(phase['shards']) == 8 and count % 8 == 0, 'invalid phase geometry')
        for k, shard in enumerate(phase['shards']):
            base.require(shard['file'] == f'{name}-shard-{k}.bin'
                         and shard['row_count'] == count // 8
                         and shard['bytes'] == count // 8 * RAW_ROW.size
                         and (shard['shard_id'], shard['first_phase_index'], shard['phase_index_stride'])
                         == (k, k, 8), f'{name} shard {k}: invalid row geometry')
    return meta


def phase_timing(phase, rate, port=None):
    epoch = phase['epoch_ns']
    last = epoch + (phase['count'] - 1) * NS // rate
    deadline = last + DRAIN_NS
    done = phase['all_workers_done_ns']
    name = phase['name']
    base.require(all(uint(t) for t in (epoch, done)) and 0 < epoch <= done <= deadline + 2 * NS
                 and phase['last_intended_ns'] == last and phase['deadline_ns'] == deadline
                 and phase['grid_end_exclusive_ns'] == epoch + phase['count'] * NS // rate,
                 f'{name}: invalid phase clock or integer grid')
    for k, shard in enumerate(phase['shards']):
        pin = {'affinity': [CPUS[k]], 'cpu': CPUS[k]}
        entry, returned = shard['native_entry_ns'], shard['native_return_ns']
        stats = shard['engine_stats']
        elapsed = stats['elapsed_ns']
        base.require(all(uint(t) for t in (entry, returned, elapsed)) and elapsed > 0
                     and 0 < entry <= epoch + elapsed <= returned <= done
                     and stats['start_ns'] == epoch and shard['error'] is None
                     and shard['placement_before'] == shard['placement_after'] == pin
                     and shard['malformed_ok_rows'] == 0, f'{name} shard {k}: phase execution drift')
        if port:
            bracket(port, entry, done, 'client')
    return done


def bracket(port, start, end, role):
    if port and port['interval']:
        windows = port['brackets']
        base.require(uint(start) and uint(end)
                     and windows['before']['end_ns'] <= start <= end <= windows['after']['start_ns'],
                     f'{role}: physical counter brackets do not contain workload witness')


def raw_bytes(raw, shard):
    data = (raw / shard['file']).read_bytes()
    base.require(len(data) == shard['bytes'] and hashlib.sha256(data).hexdigest() == shard['sha256'],
                 f"{shard['file']}: raw row size or digest mismatch")
    return data


def warm_overflow_rows(data, phase, shard, trial):
    """Verify every admitted row and reconstruct occupancy at each rejected release."""
    cap = RING_BYTES // trial['size']
    stats = shard['engine_stats']
    local_connection = stats['error_connection']
    k = shard['shard_id']
    base.require(type(local_connection) is int and 0 <= local_connection < 8
                 and shard['global_error_connection'] == k + 8 * local_connection
                 and shard['result'] == 1 and stats['error_status'] == 2
                 and stats['system_errno'] == 0 and stats['high_water'] == cap,
                 f'warmup shard {k}: engine did not report the frozen ring cap')
    epoch = phase['epoch_ns']
    deadline = phase['deadline_ns']
    engine_end = epoch + stats['elapsed_ns']
    pending = [deque() for _ in range(8)]
    previous_send = [0] * 8
    first_overload = None
    counts = Counter()
    previous_release = epoch
    for i, (released, sent, completed, octets, status) in enumerate(RAW_ROW.iter_unpack(data)):
        intended = epoch + (k + 8 * i) * NS // trial['rate']
        connection = i % 8
        queue = pending[connection]
        while queue and queue[0] <= released:
            queue.popleft()
        base.require(max(previous_release, intended, shard['native_entry_ns']) <= released < deadline and released <= engine_end,
                     f'warmup shard {k}: invalid release on the prescribed grid')
        previous_release = released
        if status == 1 and (max(released, previous_send[connection]) <= sent <= completed < deadline
                            and completed <= engine_end
                            and octets == trial['size'] and len(queue) < cap
                            and (not queue or queue[-1] <= completed)):
            queue.append(completed)
            previous_send[connection] = sent
            counts['ok'] += 1
        elif status == 2 and sent == completed == octets == 0 and len(queue) == cap:
            if first_overload is None:
                first_overload = dict(connection=connection, phase_index=k + 8 * i,
                                      intended_ns=intended, released_ns=released)
            counts['overload'] += 1
        else:
            raise ValueError(f'warmup shard {k}: row {i} has unexpected status, timing or occupancy')
    base.require(first_overload is not None and first_overload['connection'] == local_connection
                 and counts == shard['status_counts'],
                 f'warmup shard {k}: binary overload rows disagree with engine receipt')
    return dict(shard=k, global_connection=shard['global_error_connection'],
                high_water_frames=cap, validated_rows=counts['ok'], overload_rows=counts['overload'],
                first_overload=first_overload)


def warm_overflow(copy, trial, meta, client_port):
    raw = copy / 'client/raw'
    warm, measure = meta['phases']
    base.require(meta['complete'] is False and meta['control_complete'] is False,
                 'missing explicit client warmup failure')
    phase_timing(warm, trial['rate'], client_port)
    base.require(all(measure[k] is None for k in
                     ('epoch_ns', 'last_intended_ns', 'grid_end_exclusive_ns', 'deadline_ns',
                      'all_workers_done_ns')), 'client entered measurement')
    evidence = []
    for shard, unstarted in zip(warm['shards'], measure['shards'], strict=True):
        evidence.append(warm_overflow_rows(raw_bytes(raw, shard), warm, shard, trial))
        base.require(all(unstarted[k] is None for k in
                         ('result', 'error', 'native_entry_ns', 'native_return_ns',
                          'placement_before', 'placement_after', 'global_error_connection'))
                     and unstarted['engine_stats'] == dict(start_ns=0, elapsed_ns=0, thread_cpu_ns=0,
                         high_water=0, error_connection=-1, error_status=0, system_errno=0)
                     and unstarted['status_counts'] == {'unscheduled': unstarted['row_count']}
                     and unstarted['malformed_ok_rows'] == 0, 'client measurement was not left unstarted')
        data = raw_bytes(raw, unstarted)
        base.require(data.count(b'\0') == len(data), 'unexpected measured client rows')
    expected = [f"warmup shard {s['shard']}: overload, connection {s['global_connection']}, errno 0"
                for s in evidence]
    base.require(meta['errors'] == expected, 'client reported additional or unmatched failures')
    return evidence


def junction_server(copy, trial, server_port, overload=None, *, server_bdf=None):
    host = base.load(copy / 'server/server/host.json')
    argv = trial['server_argv']
    child = argv[argv.index('--') + 1:]
    base.require(host['command'] == child and host['network_pid'] == trial['scheduler']['pid']
                 and host['network_exe'] == argv[argv.index('--network-exe') + 1]
                 and host['timeout_seconds'] == 52 and host['log_complete'] is True,
                 'server observer command or collection mismatch')
    listening = f"LISTENING {trial['port']}"
    markers = [listening] if overload is not None else [listening, 'MEASURE_START', 'MEASURE_END']
    base.require([m['line'] for m in host['markers']] == markers, 'wrong server protocol markers')
    for marker in host['markers']:
        bracket(server_port, marker['pipe_read_before_ns'], marker['pipe_read_after_ns'], 'server')
    lines = (copy / 'server/server/server.log').read_text().splitlines()
    protocol = [line for line in lines if line.startswith(('LISTENING', 'MEASURE_START', 'MEASURE_END'))]
    base.require(protocol == markers, 'server log and observer markers disagree')
    if overload is None:
        base.require(host['complete'] is True and host['returncode'] == 0 and host['errors'] == [],
                     'server observation is incomplete')
        return
    preamble = lines[:lines.index(listening)]
    def messages(prefix):
        return [line.split(prefix, 1)[1] for line in preamble if prefix in line]
    scheduler_argv = trial['scheduler']['argv']
    bdf = scheduler_argv[scheduler_argv.index('nicpci') + 1]
    base.require(messages('cfg: storage ') == ['disabled, directpath enabled, transparent hugepages disabled']
                 and bdf == server_bdf
                 and messages('directpath: using pci address from iokernel: ') == [server_bdf]
                 and messages('directpath_init: selected ') == ['queue steering mode'],
                 'missing or contradictory directpath startup evidence before LISTENING')
    warm_count = sum(s['validated_rows'] for s in overload)
    tail = lines[lines.index(listening) + 1:]
    base.require(host['complete'] is False and host['returncode'] == 1 and host['errors'] == [
        'missing protocol markers: MEASURE_START, MEASURE_END', 'runtime exited with return code 1'
    ] and 0 < warm_count < trial['warmup'] and len(tail) == 3
        and (eof := re.fullmatch(r'connection ([0-9]+) ended before the request target: '
                                 r'EOF \(0 bytes of a partial frame\)', tail[0]))
        and int(eof[1]) < 256
        and tail[1] == f"run failed after {warm_count}/{trial['warmup']} warm-up and 0/{trial['count']} measured echoes"
        and re.fullmatch(r'\[\s*[0-9.]+\] CPU [0-9]+\| <5> proc: pid 1 exiting with code 1', tail[2]),
        'server warmup failure differs from expected EOF after client overflow')


def completed_row_clocks(raw, shard):
    import numpy as np
    data = raw_bytes(raw, shard)
    count = shard['row_count']
    release = np.ndarray(count, dtype='<u8', buffer=data, strides=(RAW_ROW.size,))
    completed = np.ndarray(count, dtype='<u8', buffer=data, offset=16, strides=(RAW_ROW.size,))
    stats = shard['engine_stats']
    base.require(np.all(release >= shard['native_entry_ns']) and
                 np.all(completed <= stats['start_ns'] + stats['elapsed_ns']),
                 'completed raw rows outside native engine interval')


def complete_measurement(copy, trial, meta, ports):
    base.require(meta['complete'] is True and meta['control_complete'] is True and meta['errors'] == [],
                 'client control protocol incomplete')
    warm, measure = meta['phases']
    done = phase_timing(warm, trial['rate'], ports.get('client'))
    phase_timing(measure, trial['rate'], ports.get('client'))
    base.require(done <= measure['epoch_ns'], 'client phases overlap')
    for phase in (warm, measure):
        for shard in phase['shards']:
            stats = shard['engine_stats']
            base.require(shard['result'] == 0 and stats['error_status'] == 0
                         and stats['error_connection'] == -1 and stats['system_errno'] == 0
                         and shard['global_error_connection'] is None
                         and 0 < stats['high_water'] <= RING_BYTES // trial['size']
                         and shard['status_counts'] == {'ok': shard['row_count']},
                         'completed phase has non-success engine states')
            completed_row_clocks(copy/'client/raw', shard)
    if trial['mode'] == 'linux':
        peer = base.load(copy / 'server/peer/summary.json')
        base.require(peer['wall_clock'] == 'monotonic_ns' and peer['config']['timeout'] == 30,
                     'Linux peer clock or timeout drift')
        for worker in peer['workers']:
            bracket(ports.get('server'), worker['wall_start_ns'], worker['wall_end_ns'], 'server')
    else:
        junction_server(copy, trial, ports.get('server'))


METRICS = ('measured', 'achieved', 'elapsed_ns', 'within_rate', 'timely', 'p99_us', 'release_p99_us',
           'shift_us', 'allowance_us', 'release_lag_p999_us', 'interior_shortfall_streak',
           'completed_by_second', 'after', 'guest_cpu_us', 'runtime_cpu_us', 'iokernel_cpu_us')


def relative_error(exc, root):
    message = str(exc).replace(str(root) + '/', '').replace(str(root), '.')
    if not message:
        message = 'original replay assertion failed'
    return f'{type(exc).__name__}: {message}'


def new_cell(case, sequence):
    return dict(id=case.ident, path=case.ident, sequence=sequence, mode=case.mode, size=case.size,
                rate=case.rate, candidate_rate=case.rate * 4 // 5 if case.mode == 'linux' else case.rate,
                rep=case.rep, port=case.port, status='missing', issues=[], ports={},
                port_clean=False, network_clean=False, validated_measurement=False,
                sustained=False, d24_adverse=False, warm_ring_overflow=False, reserve=False)


def inspect_cell(case, folder, trial, closed, cell, evidence):
    hosts, stage, role_hashes, events, sealed, _ = evidence
    base.validate_intent(case, cell['sequence'], trial, hosts)
    launch_arguments(case, trial, hosts)
    cell['deployment'] = deployment(events, sealed, trial['started'], role_hashes, stage)
    if closed is None:
        raise FileNotFoundError('trial has no closed capture receipt')
    name = closed['capture']
    base.require(re.fullmatch(r'capture-[0-9a-f]{32}', name) is not None, 'invalid capture path')
    copy = folder / name
    cell['capture'] = f'{case.ident}/{name}'
    launch_witnesses(case, folder, copy, trial, closed, cell)
    # Pin paths used by the original reader before it follows metadata filenames.
    meta = client_metadata(copy, trial, stage)
    row = base.replay_trial(folder, trial, hosts)
    cell.update({k: row[k] for k in METRICS if k in row})
    cell['mirrors'] = row['mirrors']
    cell['network_clean'] = row.get('network_clean') is True
    cell['network_counter_deltas'] = row.get('counter_changes')
    if row['control_errors']:
        names = ', '.join(row['control_errors'])
        missing = row['control_errors'].get('read_case', {})
        if list(row['control_errors']) == ['read_case'] and missing.get('type') == 'FileNotFoundError':
            raise FileNotFoundError(missing['message'])
        raise ValueError(f'original replay reported control or trace errors ({names})')
    base.require('placement_error' not in row and 'launch_error' not in row,
                 'original replay rejected placement or launch evidence')
    cell['client_phase_clocks'] = {
        phase['name']: {key: phase[key] for key in ('epoch_ns', 'last_intended_ns',
                                                   'deadline_ns', 'all_workers_done_ns')}
        for phase in meta['phases']
    }
    ports = cell['ports']
    if row['valid']:
        complete_measurement(copy, trial, meta, ports)
        cell['validated_measurement'] = True
        clean = cell['port_clean'] and cell['network_clean']
        cell['sustained'] = clean and base.sustainable(row)
        cell['d24_adverse'] = clean and case.mode != 'linux' and base.adverse(row)
        cell['reserve'] = clean and case.mode == 'linux' and base.reserve(row)
        outcomes = ('reserve',) if case.mode == 'linux' else ('sustained', 'd24_adverse')
        cell['status'] = next((name for name in outcomes if cell[name]), 'nonqualifying')
        if not clean:
            cell['issues'].append('physical or original network evidence is unavailable or unclean')
        if not row.get('timely'):
            cell['issues'].append('D14 timing-origin bound failed')
        return
    cell['status'] = 'failed'
    cell['issues'].append('original replay found no valid complete measurement')
    if case.mode == 'linux':
        return
    base.require((cell['server_exit'], cell['client_exit']) == (1, 1),
                 'warmup overload requires matching normal failure exits')
    overload = warm_overflow(copy, trial, meta, ports.get('client'))
    junction_server(copy, trial, ports.get('server'), overload, server_bdf=hosts['server']['bdf'])
    cell['ring_evidence'] = overload
    if cell['port_clean'] and cell['network_clean']:
        cell['warm_ring_overflow'] = True
        cell['status'] = 'warm_ring_overflow'
    else:
        cell['issues'].append('verified warmup overload lacks clean physical or original network evidence')


def timeline(root, cases, cells, sealed):
    """All attempt intents must form a prefix with unique tokens and disjoint lifetimes."""
    known = {case.ident for case in cases}
    unexpected = sorted({p.parent.name for name in ('intent.json', 'closed.json')
                         for p in root.glob('*/' + name)} - known)
    errors = [f'unplanned attempt: {name}' for name in unexpected]
    records = {}
    previous = sealed / NS if sealed else 0
    prefix_ended = False
    tokens = set()
    for case, cell in zip(cases, cells, strict=True):
        folder = root / case.ident
        intent_path, closed_path = (folder / name for name in ('intent.json', 'closed.json'))
        if not intent_path.exists():
            if closed_path.exists():
                cell['status'] = 'failed'
                errors.append(f'{case.ident}: closure without an intent')
            prefix_ended = True
            continue
        cell['status'] = 'incomplete'
        try:
            if prefix_ended:
                errors.append(f'{case.ident}: attempt follows a missing or open scheduled cell')
            trial = base.load(intent_path)
            start, token = trial['started'], trial['token']
            base.require(timestamp(start) and previous < start and base.can_start(start),
                         'intent is out of sequence, overlapping, or outside its launch window')
            base.require(type(trial['sequence']) is int and trial['sequence'] == cell['sequence'],
                         'intent sequence differs from the frozen order')
            base.require(re.fullmatch(r'[0-9a-f]{32}', token) and token not in tokens,
                         'invalid or reused trial token')
            tokens.add(token)
            cell['started_s'] = start
            closed = None
            if closed_path.exists():
                closed = base.load(closed_path)
                finished = closed['finished']
                base.require(timestamp(finished) and start < finished, 'invalid closure timestamp')
                cell['finished_s'] = finished
                previous = finished
            else:
                prefix_ended = True
            records[case.ident] = trial, closed
        except DATA_ERRORS as exc:
            cell['status'] = 'failed'
            issue = relative_error(exc, root)
            cell['issues'].append(issue)
            errors.append(f'{case.ident}: {issue}')
    return records, errors


def observation_extent(cells):
    walls = [cell[key] for cell in cells for key in ('started_s', 'server_launch_s', 'client_launch_s',
             'finished_s') if key in cell]
    result = {'wall_min_s': min(walls, default=None), 'wall_max_s': max(walls, default=None),
              'physical': {}}
    for role in base.ROLES:
        ports = [cell['ports'][role] for cell in cells if role in cell['ports']]
        windows = [port['brackets'] for port in ports if port['interval']]
        result['physical'][role] = {
            'monotonic_min_ns': min((w['before']['start_ns'] for w in windows), default=None),
            'monotonic_max_ns': max((w['after']['end_ns'] for w in windows), default=None),
            'min_possible_interval_ns': min((p['interval']['min_ns'] for p in ports if p['interval']),
                                            default=None),
            'max_possible_interval_ns': max((p['interval']['max_ns'] for p in ports if p['interval']),
                                            default=None),
            'utilization': {},
        }
        for direction in ('rx', 'tx'):
            samples = [p['utilization'][direction] for p in ports if direction in p['utilization']]
            if samples:
                result['physical'][role]['utilization'][direction] = {
                    'min_midpoint_link_fraction': min(s['link_fraction_midpoint'] for s in samples),
                    'max_midpoint_link_fraction': max(s['link_fraction_midpoint'] for s in samples),
                    'min_midpoint_headroom_fraction': min(s['headroom_fraction_midpoint'] for s in samples),
                }
    return result


def decide(cells, trusted, rates):
    """Apply the repeat gates independently for direct and native on the frozen grid."""
    reports = {}
    for mode in base.ARMS:
        grid = []
        for rate in rates:
            repetitions = sorted((c for c in cells if c['mode'] == mode and c['rate'] == rate),
                                 key=lambda c: c['rep'])
            controls = sorted((c for c in cells if c['mode'] == 'linux' and c['rate'] == 5 * rate // 4),
                              key=lambda c: c['rep'])
            reference = len(controls) == 3 and all(c['reserve'] for c in controls)
            triplet = len(repetitions) == 3
            lower = triplet and all(c['sustained'] for c in repetitions)
            strict = triplet and all(c['d24_adverse'] for c in repetitions)
            policy = triplet and all(c['d24_adverse'] or c['warm_ring_overflow'] for c in repetitions)
            grid.append(dict(
                rate=rate, linux_rate=5 * rate // 4,
                trials=[{'id': c['id'], 'status': c['status']} for c in repetitions],
                linux_trials=[{'id': c['id'], 'status': c['status']} for c in controls],
                sustained_repeats=sum(c['sustained'] for c in repetitions),
                adverse_repeats=sum(c['d24_adverse'] for c in repetitions),
                warm_overflow_repeats=sum(c['warm_ring_overflow'] for c in repetitions),
                clean_reference_repeats=sum(c['reserve'] for c in controls),
                sustained_triplet=lower, clean_reference_triplet=reference,
                strict_upper_candidate=strict and reference,
                operational_upper_candidate=policy and reference,
                observations=observation_extent(repetitions),
                linux_observations=observation_extent(controls),
            ))
        lower = max((r['rate'] for r in grid if trusted and r['sustained_triplet']), default=None)
        ref_lower = max((r['rate'] for r in grid if trusted and r['sustained_triplet']
                         and r['clean_reference_triplet']), default=None)

        def interval(left, gate):
            upper = next((r['rate'] for r in grid if trusted and left is not None
                          and r['rate'] > left and r[gate]), None)
            intermediate = [r['rate'] for r in grid if left is not None and r['rate'] > left
                            and (upper is None or r['rate'] < upper)]
            return dict(lower=left, upper=upper, intermediate_rates=intermediate)

        reports[mode] = dict(
            lower=lower, reference_clean_lower=ref_lower,
            strict_interval=interval(lower, 'strict_upper_candidate'),
            operational_interval=interval(lower, 'operational_upper_candidate'),
            reference_clean_strict_interval=interval(ref_lower, 'strict_upper_candidate'),
            reference_clean_operational_interval=interval(ref_lower, 'operational_upper_candidate'),
            grid=grid,
        )
    return reports


def reduce_campaign(root, design=refined):
    root = root.resolve()
    cases = list(design.schedule())
    cells = [new_cell(case, seq) for seq, case in enumerate(cases, 1)]
    campaign_error = None
    provenance = None
    sealed = None
    try:
        evidence = campaign(root, design)
        sealed, provenance = evidence[-2:]
    except DATA_ERRORS as exc:
        campaign_error = relative_error(exc, root)
    records, order_errors = timeline(root, cases, cells, sealed)
    last_port_end = {}
    for case, cell in zip(cases, cells, strict=True):
        if case.ident not in records or campaign_error:
            continue
        trial, closed = records[case.ident]
        folder = root / case.ident
        try:
            cell['port_clean'] = physical_ports(folder, evidence[0], cell)
            for role, port in cell['ports'].items():
                if port['interval']:
                    windows = port['brackets']
                    if windows['before']['start_ns'] <= last_port_end.get(role, 0):
                        order_errors.append(f'{case.ident}: overlapping {role} physical port windows')
                    last_port_end[role] = windows['after']['end_ns']
        except DATA_ERRORS as exc:
            cell['issues'].append('physical counters: ' + relative_error(exc, root))
        try:
            inspect_cell(case, folder, trial, closed, cell, evidence)
        except FileNotFoundError as exc:
            cell['status'] = 'incomplete'
            cell['issues'].append(relative_error(exc, root))
        except DATA_ERRORS as exc:
            cell['status'] = 'failed'
            cell['issues'].append(relative_error(exc, root))
    trusted = campaign_error is None and not order_errors
    decision = dict(
        schema_version=1, campaign_verified=trusted, campaign_error=campaign_error,
        order_errors=order_errors, provenance=provenance,
        rate_unit='requests per second', ring_cap_bytes_per_active_connection=RING_BYTES,
        observations=observation_extent(cells), cell_counts=dict(Counter(c['status'] for c in cells)),
        complete_schedule=all(c.get('finished_s') is not None for c in cells),
        strict_upper_rule='Three complete, timely D24 adverse runs at one higher rate and three clean 125% Linux reserves.',
        operational_upper_rule='Three D24 adverse or binary-verified all-shard warmup ring failures at one higher rate and three clean 125% Linux reserves under this queue policy.',
        utilization_basis='Physical octet deltas over host-local ethtool bracket intervals, divided by the per-direction negotiated rate. Includes setup, teardown and other port traffic.',
        modes=decide(cells, trusted, design.RATES),
    )
    if design is not refined:
        decision.pop('operational_upper_rule')
        for report in decision['modes'].values():
            report.pop('operational_interval')
            report.pop('reference_clean_operational_interval')
            for rung in report['grid']:
                rung.pop('operational_upper_candidate')
    return cells, decision


CSV_COLUMNS = ('id', 'path', 'sequence', 'mode', 'size', 'rate', 'candidate_rate', 'rep', 'port',
               'status', 'issues', 'started_s', 'finished_s', 'server_launch_s', 'client_launch_s',
               'server_probe_before_s', 'client_probe_before_s', 'server_probe_after_s',
               'client_probe_after_s', 'server_exit', 'client_exit', 'capture', 'mirrors', 'deployment',
               'validated_measurement', 'client_phase_clocks', *METRICS, 'network_clean', 'network_counter_deltas',
               'port_clean', 'port_reason', 'ports', 'sustained', 'd24_adverse', 'warm_ring_overflow',
               'ring_evidence', 'reserve')


def write_reports(cells, decision, output_dir):
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output_dir) as temporary:
        staged = Path(temporary)
        write_csv(cells, staged / 'cells.csv')
        (staged / 'decision.json').write_text(
            json.dumps(decision, sort_keys=True, indent=2, allow_nan=False) + '\n', encoding='utf-8')
        for name in ('cells.csv', 'decision.json'):
            (staged / name).replace(output_dir / name)


def write_csv(cells, path):
    with path.open('w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, CSV_COLUMNS, lineterminator='\n')
        writer.writeheader()
        for cell in cells:
            writer.writerow({k: json.dumps(v, sort_keys=True, allow_nan=False)
                             if isinstance(v, (bool, dict, list)) else v for k, v in cell.items()})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('campaign_root', type=Path)
    parser.add_argument('output_dir', type=Path)
    parser.add_argument('--fixed-64', action='store_true', help='replay the prespecified 64-byte grid')
    args = parser.parse_args()
    import fixed64_capacity
    design = fixed64_capacity if args.fixed_64 else refined
    if not __debug__:
        parser.error('the original archived replay requires Python assertions')
    cells, decision = reduce_campaign(args.campaign_root, design)
    write_reports(cells, decision, args.output_dir)
    return 0 if decision['campaign_verified'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
