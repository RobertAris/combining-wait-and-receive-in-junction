#!/usr/bin/env python3
"""Independently adjudicate a closed, prospectively sealed Junction bootstrap study.

Uses the tenant-churn raw layouts under junction-focus/bootstrap-alternative.
Only stock2 transient placement differs from the parent. Its actor must save
child.runtime_samples in acquisition order, with the existing first/last
witnesses equal to its endpoints. The reducer never imports the collector.
"""
import argparse
from itertools import groupby
import json
import math
from pathlib import Path
import re
from statistics import mean, stdev
import sys
import tarfile

sys.dont_write_bytecode = True
import tenant_replay as parent
from tenant_replay import (
    BOOTS, CACHE, CPU, LAUNCH, LIMIT_NS, PULSE_NS, REMOTE, RUNTIME, SHA, SRV,
    STOP, TEMPLATE, VERSION, check, decode, hash_bytes, hash_file, identity,
    in_order, ns, read, scheduler_id,
)

STUDY = 'bootstrap-alternative'
PARENT_SHA = '95789c24a6e1f8e4f22442f89f428ce91a33018c7ae5ce05024ff456388b7654'
PARENT_SOURCES = {
    'junction/tenant_actor.py': '72e545b061a9a0e157473370a550aef3ff6f005e8b322e0276b4a609c45df913',
    'junction/tenant_study.py': '9d7b1cc0010532daf233858a265a0e842bc675cd55c9709a711755639ee2e9d8',
}
SEEDS = {'pilot': (80711,), 'held': tuple(range(80721, 80726))}
ARMS = {
    'stock4': ('hw50', 4),
    'stock2': ('hw50', 2),
    'shared4': ('shared', 4),
}
METHOD = dict(rate=4000, seconds=24, port=44141, guest_seconds=8,
              worker_output='file', be_qdelay_us=1, foreground_qdelay_us=50,
              physical_cpus=[2, 3, 4], supervisor_cpu=0,
              bootstrap_cpu_by_arm={arm: cpu for arm, (_, cpu) in ARMS.items()},
              pulse_count=6, pulse_interval_ns=PULSE_NS, slot_limit_ns=LIMIT_NS,
              schedule='sync', service_role='isolated', minimum_rps_fraction=.98,
              p99_us_max=200, minimum_pacing_fraction=.99, stressed_gain_minimum=.10,
              interval_confidence=.95, dedicated_mode='hw50')
SOURCES = {
    'junction/bootstrap-alternative.md', 'junction/bootstrap_study.py', 'junction/tenant_replay.py', 'junction/tenant-churn.md',
    'junction/study.py', 'junction/configs.py', 'junction/worker_profiles.py',
    'junction/ias_cpu_snapshot.py', 'junction/smt_operator.py', 'junction/smt_bitmap.py',
    'junction/placement_residency.py', 'junction/held_custody.py', 'junction/pacing.py',
    'ias/campaign.py', 'burst/capacity_trial.py', 'burst/remote_trial.py',
    'burst/stack_period.py', 'burst/client_group.py', 'burst/capacity_campaign.py',
    'burst/capacity_analysis.py', 'burst/compare_capacity.py', *PARENT_SOURCES,
}
LOCAL_PINS = {
    '../operations/current-placement.json', 'server-software.json', 'client-software.json',
    'ias/build-receipt.json', 'junction-focus/config-input-digests.json',
    'junction-focus/file-worker-inputs.json', 'junction-focus/share-profile.json',
}
EVIDENCE_ERRORS = (OSError, ValueError, KeyError, ArithmeticError, TypeError, IndexError,
                   AttributeError, tarfile.TarError, EOFError)


def exact_json(actual, expected):
    return json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)


def arm_of(row):
    if row['role'] == 'dedicated':
        return 'stock4'
    match = re.search(r'-(stock4|stock2|shared4)-(alone|pulse)$', row['case'])
    check(match is not None and match[2] == row['role'], 'unmatched case suffix')
    return match[1]


def expected_row(stamp, block, seed, arm, role):
    prefix = f'{stamp}-b{block}'
    ded = prefix + '-ded'
    epoch = None if role == 'dedicated' else f'{prefix}-{arm}'
    return dict(block=block, seed=seed, case=f'{epoch}-{role}' if epoch else ded,
                mode=ARMS[arm][0], role=role, epoch=epoch, ded=ded,
                alone=f'{epoch}-alone' if epoch else None)


def validate_rows(stage, stamp, rows):
    """Derive row identities, then check the protocol's counterbalance properties."""
    check(re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*', stamp) and len(stamp) <= 38,
          'invalid stage stamp')
    check(type(rows) is list and len(rows) == (7 if stage == 'pilot' else 31),
          'wrong number of plan rows')
    blocks = [(key, list(group)) for key, group in groupby(rows, key=lambda row: row['block'])]
    check(len(blocks) == len(SEEDS[stage]), 'wrong number of contiguous blocks')
    positions = []
    previous_order = previous_den_first = None
    for block, ((index, group), seed) in enumerate(zip(blocks, SEEDS[stage], strict=True), 1):
        check(type(index) is int and index == block, 'reordered or invalid block')
        dedicated = [row for row in group if row['role'] == 'dedicated']
        check(len(dedicated) == 1 and dedicated[0] in (group[0], group[-1]),
              'need one edge-positioned dedicated stock denominator')
        den_first = dedicated[0] is group[0]
        check(den_first != previous_den_first and (stage != 'pilot' or den_first),
              'dedicated acquisition position differs')
        previous_den_first = den_first

        trials = [row for row in group if row['role'] != 'dedicated']
        factors = [(arm, list(cells)) for arm, cells in groupby(trials, arm_of)]
        arms = tuple(arm for arm, _ in factors)
        expected = set(ARMS) if block <= 3 else {'stock2', 'shared4'}
        check(set(arms) == expected and len(arms) == len(expected), 'wrong arms or split epochs')
        positions.append(arms)
        order = tuple(row['role'] for row in factors[0][1])
        check(set(order) == {'alone', 'pulse'} and len(order) == 2
              and order != previous_order and (stage != 'pilot' or order == ('alone', 'pulse')),
              'wrong or unbalanced alone/pulse order')
        previous_order = order
        check(all(tuple(row['role'] for row in cells) == order for _, cells in factors),
              'arm role orders differ within the block')
        for row in group:
            arm = arm_of(row)
            expected_fields = expected_row(stamp, block, seed, arm, row['role'])
            if 'arm' in row:
                expected_fields['arm'] = None if row['role']=='dedicated' else arm
            check(exact_json(row, expected_fields), 'unmatched case identity: ' + str(row.get('case')))

    if stage == 'held':
        check(all(set(position) == set(ARMS) for position in zip(*positions[:3])),
              'each arm must occupy each acquisition position in the three-arm blocks')
        check(positions[3] == positions[4][::-1], 'two-arm acquisition order must reverse')


def read_plan(path, stage, digest, deployment, deployment_sha):
    check(hash_file(path) == digest, 'plan hash differs from prospective receipt')
    plan = read(path)
    stamp = deployment['stamps'][stage]
    check(type(plan['schema']) is int and plan['schema'] == 1 and plan['study'] == STUDY
          and plan['stage'] == stage and plan['stamp'] == stamp
          and plan['deployment_sha256'] == deployment_sha
          and ns(plan['created_ns']) == ns(deployment['created_ns']), 'plan identity differs')
    check(exact_json(plan['method'], METHOD), 'frozen method differs')
    schedules = plan['schedules']
    check(set(schedules) == {str(seed) for seeds in SEEDS.values() for seed in seeds}
          and len(set(schedules.values())) == 6
          and all(SHA.fullmatch(value) for value in schedules.values()), 'wrong schedule pins')
    validate_rows(stage, stamp, plan['rows'])
    return plan


def read_pinned(path):
    hash_file(path)
    return read(path)


def deployment_proof(directory, deployment):
    check(type(deployment['schema']) is int and deployment['schema'] == 1
          and deployment['stamps']['held'] == directory.name
          and deployment['stamps']['pilot'] != directory.name
          and (deployment['launch_cutoff'], deployment['stop_cutoff']) == (LAUNCH, STOP),
          'deployment identity or cutoffs differ')
    local = deployment['local_pins']
    check(set(local) == LOCAL_PINS, 'prior deployment receipt inventory differs')
    raw = parent.RAW
    for key, pin in local.items():
        check(SHA.fullmatch(pin) and hash_file(raw.parent / key.removeprefix('../') if key.startswith('../') else raw / key) == pin,
              'deployment receipt changed: ' + key)

    sources = deployment['sources']
    check(SOURCES <= sources.keys(), 'missing frozen source origins')
    for key, pin in sources.items():
        check(re.fullmatch(r'(?:junction|burst|ias)/[a-zA-Z0-9_.-]+', key)
              and SHA.fullmatch(pin) and hash_file(parent.ROOT / 'follow-up' / key) == pin,
              'source origin differs: ' + key)
    check(all(sources[key] == pin for key, pin in PARENT_SOURCES.items()),
          'primary actor/controller ancestry differs')

    actor = deployment['actor']
    name, sha = actor['local'], actor['sha256']
    check(re.fullmatch(r'[a-zA-Z0-9_-]+\.py', name) and SHA.fullmatch(sha)
          and name == 'bootstrap_actor.py' and hash_file(directory / name) == sha
          and actor['path'] == f'{SRV}/bootstrap-alternative-actors/{directory.name}/{name[:-3]}-{sha}.py',
          'staged actor identity differs')

    software = read_pinned(raw / 'server-software.json')
    client = read_pinned(raw / 'client-software.json')
    shared = read_pinned(raw / 'junction-focus/share-profile.json')
    check(shared['label'] == 'hw50be1' and shared['base_mode'] == 'hw50'
          and shared['base_wake'] == 'hw' and shared['qdelay'] == 50 and shared['be_delay'] == 1
          and shared['cpu_ids'] == [2, 3, 4] and shared['application_cpus'] == [2, 4]
          and SHA.fullmatch(shared['digest'])
          and shared['relative'] == f"followup/shared-control/{shared['digest']}/iokerneld",
          'unmatched shared hardware-queue profile')
    stock_exe = REMOTE + '/baseline/lib/caladan/iokerneld'
    shared_exe = REMOTE + '/' + shared['relative']
    args = ['ias', 'nobw', 'noht', 'noidlefastwake', 'numanode', '-1', '2,3,4',
            'nicpci', '0000:41:00.0']
    check(exact_json(deployment['scheduler'], {
        'hw50': dict(argv=[stock_exe, *args], sha256=software[stock_exe]),
        'shared': dict(argv=[shared_exe, *args], sha256=shared['digest']),
    }) and shared['argv'] == [shared_exe, *args], 'scheduler images or CPU budget differ')
    hw = deployment['hardware']
    check((hw['server']['boot'], hw['client']['boot']) == BOOTS, 'deployment boot differs')
    stock_pins = read_pinned(raw / 'junction-focus/config-input-digests.json')
    stock_pins.update(read_pinned(raw / 'junction-focus/file-worker-inputs.json'))
    server_pins = {CACHE: software[CACHE], RUNTIME: software[RUNTIME],
                   stock_exe: software[stock_exe], shared_exe: shared['digest'], actor['path']: sha}
    for pins, names in (
        (stock_pins, ('start_hw.py', 'host_hw50.py', 'foreground-hw50.config', 'guest_file_hw_1.py')),
        (shared['pins'], ('start_shared.py', 'host_shared.py', 'foreground-shared.config',
                          'guest_file_shared_1.py', 'record_shared.py', 'isolate_shared.py',
                          'host_sharedbase.py', 'share-software.json')),
    ):
        server_pins.update({f'{SRV}/{key}': pins[key] for key in names})
    client_pins = {key: value for key, value in client.items() if key.endswith('/mc_coordinated')}
    check(len(client_pins) == 1, 'ambiguous pinned client')
    client_binary = next(iter(client_pins))
    client_pins[str(Path(client_binary).with_name('client_group.py'))] = sources['burst/client_group.py']
    check(all(hw[host]['pins'].get(key) == pin and SHA.fullmatch(pin)
              for host, pins in (('server', server_pins), ('client', client_pins))
              for key, pin in pins.items()), 'binary or configuration provenance differs')
    topology = hw['server']['topology']
    check(all(topology[str(cpu)]['thread_siblings_list'] == f'{cpu},{cpu + 16}' for cpu in (2, 3, 4))
          and len({(topology[str(cpu)]['physical_package_id'], topology[str(cpu)]['core_id'])
                   for cpu in (2, 3, 4)}) == 3, 'expected three distinct physical cores')
    return software


def stock2_slot(slot, index, role, anchor, receipt, records, limit):
    case = receipt['case']
    check(receipt['mode'] == 'hw50' and role in ('pulse', 'sentinel'), 'wrong stock2 slot role')
    check(type(slot['number']) is int and slot['number'] == index and slot['ok'] is True and slot['error'] is None
          and slot['timed_out'] is False, f'{case} invalid event status {index}')
    intended = ns(slot['intended_host_ns'])
    budget = ns(slot['deadline_host_ns'])
    dispatch, end = ns(slot['dispatch_host_ns']), ns(slot['finished_host_ns'])
    check(intended == (anchor if role == 'sentinel' else anchor + index * PULSE_NS)
          and budget == intended + LIMIT_NS and in_order(intended,dispatch,end,budget),
          f'{case} incorrect event slot/deadline {index}')
    check(limit[0] < intended <= end < limit[1] and (role == 'sentinel' or budget < limit[1]),
          f'{case} slot outside proved residency/GET or sentinel window {index}')
    event = dict(index=index, intended_host_ns=intended, dispatch_host_ns=dispatch,
                 deadline_host_ns=budget, finished_host_ns=end)
    start, spawned, exit_at, reaped = (ns(slot[key]) for key in (
        'start_host_ns','popen_return_host_ns','exit_host_ns','cleanup_finished_host_ns'))
    check(in_order(dispatch,start,spawned,exit_at,reaped,end)
          and type(slot['returncode']) is int and slot['returncode'] == 0
          and slot['version_line'] == VERSION.decode(), 'invalid process timeline or exit')
    child = slot['child']
    initial = child['at_spawn']
    check(child['pid'] == initial['pid'] == initial['pgrp'] == initial['session']
          and ns(child['pid']) and ns(initial['start_ticks'])
          and initial['ppid'] == receipt['supervisor']['pid'] and type(child['bootstrap_cpu']) is int
          and child['bootstrap_cpu'] == 2
          and child['unit_clean'] is True and child['other_unit_pids'] == []
          and child['exit_observation'] == 'waitid'
          and identity(initial) == identity(child['before_cleanup']), 'child custody or cleanup differs')
    observations = stock2_runtime(child, initial, receipt['unit']['cgroup'], spawned, exit_at)
    logname = f'slot-{index}.log'
    log = records[logname]
    check(slot['log'] == dict(path=logname,bytes=len(log),sha256=hash_bytes(log),complete=True),
          'raw tenant log differs from completion receipt')
    control_cpu = stock2_log(log, slot['registration'])
    return dict(event, start_host_ns=start, exit_host_ns=exit_at, cleanup_host_ns=reaped,
                child_pid=child['pid'], child_start_ticks=initial['start_ticks'],
                sampled_runtime_cpus=observations, control_log_cpu=control_cpu,
                log_sha256=hash_bytes(log), response_ms=(exit_at-intended)/1e6,
                startup_ms=(exit_at-start)/1e6, launch_lag_ms=(start-intended)/1e6)


def check_drain(folder, row, role, deployment, scheduler, pins):
    case, mode = row['case'], row['mode']
    unit = f'junction-churn-{case}-{role}.service'
    remote = f'{SRV}/bootstrap-alternative/{case}/{role}'
    command = read(parent.requirement(folder,'command.json',pins))
    expected = ['sudo','-n','systemd-run','--quiet','--wait','--collect',
                '--unit='+unit.removesuffix('.service'),'--property=RuntimeMaxSec=60s',
                '--property=KillMode=control-group','--property=TimeoutStopSec=3s',
                '/usr/bin/taskset','-c','0','/usr/bin/python3',deployment['actor']['path'],
                role,case,mode,str(scheduler['pid']),str(scheduler['start_ticks']),scheduler['sha256']]
    check(command['unit'] == unit and command['remote'] == remote
          and command['argv'] == expected and command['ssh_argv'][-len(expected):] == expected,
          'supervisor command identity differs')
    require_result = read(parent.requirement(folder,'result.json',pins))
    path = parent.requirement(folder,'evidence.tar.gz',pins)
    check(require_result['schema'] == 1 and type(require_result['exit']) is int and require_result['exit'] == 0
          and require_result['drained'] is True and require_result['issues'] == []
          and require_result['archive_sha256'] == hash_file(path), 'actor nonzero, undrained, or archive mismatch')
    witnesses = [read(parent.requirement(folder,name+'.json',pins))
                 for name in ('before','after','after-transfer')]
    for index, observation in enumerate(witnesses):
        state = observation['state']
        check(observation['boot'] == BOOTS[0] and observation['unit'] == unit
              and type(observation['systemctl_exit']) is int and observation['systemctl_exit'] == 0
              and observation['populated'] is False and observation['exists'] is (index > 0)
              and set(state) == {'LoadState','ActiveState','SubState','MainPID','ControlGroup','InvocationID'}
              and state['LoadState'] == 'not-found' and state['ActiveState'] == 'inactive'
              and state['SubState'] == 'dead' and state['MainPID'] == '0' and state['ControlGroup'] == ''
              and state['InvocationID'] in ('','0'*32)
              and (observation['events'] == [] or
                   (index>0 and 'populated 0' in observation['events']
                    and 'populated 1' not in observation['events'])), 'actor lease did not drain')
    host_times = [entry['host_ns'] for entry in witnesses]
    wall_times = [entry['wall_ns'] for entry in witnesses]
    check(in_order(*host_times) and len(set(host_times)) == 3 and in_order(*wall_times)
          and wall_times[0] < LAUNCH*PULSE_NS and wall_times[1] < STOP*PULSE_NS,
          'actor lease cross-clock order or cutoff')
    return unit, remote, host_times, path


def actor_role(folder, row, role, deployment, scheduler, source, limits, pins, software, predecessor=None):
    # Parent actor-role checks with arm-specific bootstrap and slot proof.
    arm = arm_of(row)
    bootstrap = ARMS[arm][1]
    unit, remote, host_times, path = check_drain(folder,row,role,deployment,scheduler,pins)
    parent.requirement(folder, 'supervisor.log', pins)
    files = parent.archive(path, ceiling=8*1024*1024)
    check(role in ('pulse', 'sentinel') and row['role'] == 'pulse', 'wrong bootstrap actor role')
    count = 1 if role == 'sentinel' else 6
    expected = {'runtime.config','actor.json'}
    expected.update(f'slot-{n}.log' for n in range(1, count + 1))
    check(set(files) == expected, 'incomplete/unexpected actor archive members')
    receipt = decode(files['actor.json'])
    check(receipt['schema_version'] == 1 and receipt['case'] == row['case'] and receipt['mode'] == row['mode']
          and receipt['action'] == role and receipt['boot'] == BOOTS[0] and receipt['ok'] is True
          and receipt['error'] is None and receipt['signal'] is None and len(receipt['slots']) == count,
          'actor did not pass its physical run')
    phase=receipt['phase']
    addrs={item.get('local') for device in phase['ipv4'] for item in device.get('addr_info',[])}
    check(phase['ksched'] is True and phase['bdf']=='0000:41:00.0'
          and not addrs.intersection({'10.10.1.1','10.10.1.3','10.10.1.4'}),
          'guest address escaped to the host or IAS device differs')
    supervisor, lease, sched = (receipt[key] for key in ('supervisor','unit','scheduler'))
    cg = '/system.slice/'+unit
    check(in_order(host_times[0],receipt['armed_host_ns'],receipt['finished_host_ns'],host_times[1])
          and supervisor['cpu'] == 0 and supervisor['cpus'] == [0] and supervisor['policy'] == 'SCHED_OTHER'
          and lease['name'] == unit and lease['cgroup'] == cg and {0,bootstrap,*CPU[row['mode']]} <= set(lease['cpus'])
          and lease['properties']['ControlGroup'] == cg and lease['properties']['KillMode'] == 'control-group'
          and lease['properties']['SendSIGKILL'] == 'yes' and lease['properties']['Restart'] == 'no'
          and identity(lease['lineage'][0]) == identity(supervisor), 'supervisor placement/lease differs')
    unit_properties(lease, supervisor)
    expected_supervisor = ['/usr/bin/python3', deployment['actor']['path'], role,row['case'],row['mode'],
                           str(scheduler['pid']),str(scheduler['start_ticks']),scheduler['sha256']]
    check(supervisor['argv'] == expected_supervisor, 'live supervisor argv differs')
    check(scheduler_id(sched) == scheduler_id(scheduler) and sched['argv'] == scheduler['argv']
          and sched['opt_in'] == (['CALADAN_SHARE_CONTROL=1'] if row['mode']=='shared' else [])
          and sched['app_cpus'] == sorted(CPU[row['mode']]) and sched['cpu'] == 3
          and len(sched['threads']) >= 2 and str(sched['pid']) in sched['threads'], 'actor scheduler differs')
    for tid, thread in sched['threads'].items():
        core = 3 if tid == str(sched['pid']) or row['mode']=='shared' else 2
        check(thread['pid'] == int(tid) and thread['cpu'] == core and thread['cpus'] == [core]
              and thread['policy'] == 'SCHED_OTHER', 'actor scheduler thread escaped its CPU')
    programs = receipt['software']['files']
    check(set(programs) == {'runtime','memcached','scheduler'}, 'actor program witness inventory')
    for name,binary,pin in [('runtime',RUNTIME,software[RUNTIME]),('memcached',CACHE,software[CACHE]),
                            ('scheduler',scheduler['argv'][0],scheduler['sha256'])]:
        check(programs[name]['path'] == binary and programs[name]['sha256'] == pin
              and SHA.fullmatch(programs[name]['header_sha256']), 'actor binary mismatch '+name)
    check(programs['scheduler'] == sched['executable'], 'live scheduler executable witness differs')
    manifest_paths = [witness['path'] for witness in receipt['software']['manifests']]
    check(manifest_paths == [SRV+'/software.json']+([SRV+'/share-software.json'] if row['mode']=='shared' else []),
          'actor software-manifest path differs')
    cfg = remote+'/runtime.config'
    check(files['runtime.config'] == TEMPLATE and receipt['config']['path'] == cfg
          and receipt['config']['sha256'] == hash_bytes(TEMPLATE), 'unexpected actor guest config')
    guest_receipt = source['receipt']
    expected_app = ['taskset','-c',str(bootstrap),RUNTIME,cfg,'--interpreter_path='+REMOTE+'/baseline/install/bin/ld.so',
                    '--glibc_path='+REMOTE+'/baseline/install/lib/','--ld_path='+SRV+'/deps/usr/lib/x86_64-linux-gnu',
                    *[argument for argument in guest_receipt['argv'] if argument.startswith(('--uid=','--gid='))],
                    '--port=47','--',CACHE,'-V']
    check(receipt['argv'] == expected_app and receipt['env'] == guest_receipt['env'],
          'tenant bootstrap, package, uid/gid, or application option differs')
    worker = receipt['worker_input']
    text = (source['sample_line']+b'\n').decode()
    first = source['first']
    worker_folder = f'{SRV}/ias/{row["case"]}'
    check(worker['folder'] == worker_folder and worker['line'] == text
          and worker['sha256'] == hash_bytes(text.encode()) and worker['row'] == first
          and in_order(first['host_ns'],worker['observed_host_ns'],first['host_ns']+PULSE_NS),
          'first live worker anchor disagrees with raw transferred sample')
    if role == 'sentinel':
        previous = predecessor['raw']
        check(worker == previous['worker_input'] and receipt['software'] == previous['software']
              and host_times[0] > limits[0]
              and host_times[0] > predecessor['drained_ns']
              and previous['finished_host_ns'] <= guest_receipt['exit_host_ns'] < receipt['armed_host_ns']
              and receipt['preceding_actor']['path'] == f'{SRV}/bootstrap-alternative/{row["case"]}/pulse/actor.json'
              and receipt['preceding_actor']['sha256'] == predecessor['receipt_sha256']
              and receipt['worker_receipt']['path'] == worker_folder+'/receipt.json'
              and receipt['worker_receipt']['sha256'] == source['receipt_sha256'],
              'same-address sentinel did not follow the original pulse and worker')
        anchor = ns(receipt['slots'][0]['intended_host_ns'])
        check(anchor >= receipt['armed_host_ns'], 'sentinel scheduled before arming')
    else:
        check(receipt['armed_host_ns'] <= first['host_ns'] and receipt['preceding_actor'] is None
              and receipt['worker_receipt'] is None, 'actor was not armed before the worker anchor')
        anchor = first['host_ns']
    event_proof = stock2_slot if arm == 'stock2' else parent.slot_event
    events = [event_proof(slot,i,role,anchor,receipt,files,limits)
              for i,slot in enumerate(receipt['slots'],1)]
    check(all(a['finished_host_ns'] < b['intended_host_ns'] for a,b in zip(events,events[1:]))
          and events[-1]['finished_host_ns'] <= receipt['finished_host_ns'], 'events were not strictly serial')
    return dict(events=events,raw=receipt,drained_ns=host_times[1],archive_sha256=hash_file(path),
                receipt_sha256=hash_bytes(files['actor.json']))


def stock2_runtime(child, initial, group, start, end):
    samples = child['runtime_samples']
    check(type(samples) is list and samples and samples[0] == child['first_runtime']
          and samples[-1] == child['last_runtime'], 'missing ordered stock2 runtime witness')
    previous_time = start - 1
    previous_cpu = previous_affinity = 2
    observed = []
    for process in samples:
        cpu, affinity = process['cpu'], process['cpus']
        when = ns(process['observed_host_ns'])
        check(identity(process) == identity(initial) and process['cgroup'] == group
              and process['state'] not in ('Z', 'X', 'x')
              and type(cpu) is int and cpu in (2, 4)
              and any(exact_json(affinity, [core]) for core in (2, 4)), 'invalid runtime CPU/custody')
        check(start <= when <= end and previous_time < when, 'unordered or late runtime sample')
        check(cpu >= previous_cpu and affinity[0] >= previous_affinity, 'sampled 4 to 2 reversion')
        previous_time, previous_cpu, previous_affinity = when, cpu, affinity[0]
        observed.append(cpu)
    return observed


def stock2_log(log, saved):
    check(log.endswith(b'\n'), 'truncated tenant log')
    lines = log.splitlines()
    check([line for line in lines if line.lstrip().lower().startswith(b'memcached ')] == [VERSION],
          'expected one exact Memcached version output')
    rules = {
        'provisioned': rb'cfg: provisioned 1 cores \(0 guaranteed, 1 burstable, 0 spinning\)',
        'priority': rb'cfg: task is best effort \(BE\)',
        'address': rb'addr:\s+10\.10\.1\.4',
        'spawning': rb'spawning 1 kthreads?',
        'control': rb'started control server on port 47',
    }
    # The extra marker is proved by raw bytes even when the saved marker map
    # retains the parent schema.
    check(set(saved) in (set(rules), set(rules) - {'spawning'}), 'registration marker inventory differs')
    positions = {}
    for key, pattern in rules.items():
        matches = [(i, line) for i, line in enumerate(lines)
                   if re.search(pattern + rb'[ \t]*$', line)]
        check(len(matches) == 1, 'missing/ambiguous registration marker: ' + key)
        index, line = matches[0]
        markers = re.findall(rb'\bCPU (\d+)\|', line)
        check(markers == [b'04' if key == 'control' else b'02']
              and (key not in saved or line.decode('ascii', errors='replace') == saved[key]),
              'wrong stock2 registration CPU or receipt: ' + key)
        positions[key] = index
    control = positions.pop('control')
    check(max(positions.values()) < control < lines.index(VERSION), 'stock2 registration markers out of order')
    return 4


def unit_properties(unit, supervisor):
    values = unit['properties']
    lineage = unit['lineage']
    check(set(values) == {'Id', 'LoadState', 'ActiveState', 'MainPID', 'ControlGroup', 'Type',
                          'Restart', 'KillMode', 'SendSIGKILL', 'RuntimeMaxUSec', 'TimeoutStopUSec'}
          and values['Id'] == unit['name'] and values['LoadState'] == 'loaded'
          and values['ActiveState'] in ('active', 'activating') and values['Type'] in ('simple', 'exec')
          and unit['path'] == '/sys/fs/cgroup' + unit['cgroup']
          and ns(unit['device']) and ns(unit['inode'])
          and 1 <= len(lineage) <= 8 and lineage[0] == supervisor
          and str(lineage[-1]['pid']) == values['MainPID']
          and all(child['ppid'] == ancestor['pid'] for child, ancestor in zip(lineage, lineage[1:])),
          'invalid actor unit identity or lineage')
    for field, bound in (('RuntimeMaxUSec', 60), ('TimeoutStopUSec', 3)):
        scale = {'min': 60, 's': 1, 'ms': .001, 'us': .000001, 'µs': .000001}
        parts = [re.fullmatch(r'([0-9]+(?:\.[0-9]+)?)(min|s|ms|us|µs)', item)
                 for item in values[field].split()]
        check(parts and all(parts)
              and 0 < sum(float(item[1]) * scale[item[2]] for item in parts) <= bound,
              'invalid actor unit bound: ' + field)


def held_admission(directory, manifest, plan_sha, pilot_plan, pilot_sha):
    receipt_path = directory / 'pilot-admission.json'
    pilot_path = directory / 'pilot-manifest.json'
    receipt_sha, pilot_manifest_sha = hash_file(receipt_path), hash_file(pilot_path)
    receipt, pilot = read(receipt_path), read(pilot_path)
    admitted = ns(receipt['admitted_ns'])
    pilot_replay = directory/'pilot-replay.json'
    report = read(pilot_replay)
    seal_sha = hash_file(directory/'stage-seal.json')
    check(report['passed'] is True and report['operational_gates_passed'] is True
          and report['plan_sha256'] == pilot_sha and report['manifest_sha256'] == pilot_manifest_sha
          and report['held_plan_sha256'] == plan_sha and report['seal_sha256'] == seal_sha
          and report['study'] == STUDY and report['method'] == 'bootstrap-alternative-operational-v1'
          and report['integrity_errors'] == [] and [c['row'] for c in report['cells']] == pilot_plan['rows']
          and all(c['operational_gate'] is True for c in report['cells']), 'bound pilot report does not qualify')
    check(exact_json(receipt, dict(schema=1, passed=True, pilot_plan_sha256=pilot_sha,
                                  pilot_manifest_sha256=pilot_manifest_sha, study=STUDY,
                                  method='bootstrap-alternative-operational-v1', seal_sha256=seal_sha,
                                  pilot_replay_sha256=hash_file(pilot_replay), held_plan_sha256=plan_sha, admitted_ns=admitted))
          and manifest['admission_sha256'] == receipt_sha
          and type(pilot['schema']) is int and pilot['schema'] == 1 and pilot['stage'] == 'pilot'
          and pilot['plan_sha256'] == pilot_sha and pilot['admission_sha256'] is None
          and pilot['complete'] is True and pilot['error'] is None
          and [item['case'] for item in pilot['outcomes']] == [row['case'] for row in pilot_plan['rows']]
          and all(item['complete'] is True for item in pilot['outcomes'])
          and pilot_plan['created_ns'] < ns(pilot['started_ns']) <= ns(pilot['finished_ns'])
          < admitted <= ns(manifest['started_ns']), 'missing prospective exact-schema pilot admission')
    return dict(admitted_ns=admitted, admission_sha256=receipt_sha, pilot_plan_sha256=pilot_sha,
                pilot_manifest_sha256=pilot_manifest_sha)


def cell_folders(run, row):
    raw = parent.RAW
    folders = [run / 'cells' / row['case'],
               run / 'epochs' / (row['epoch'] or row['case'])]
    if row['role'] != 'dedicated':
        folders.extend((raw / 'capacity' / row['case'], raw / 'services' / row['epoch']))
    if row['role'] != 'alone':
        folders.append(raw / 'ias/guests' / row['case'])
    return folders


def shared_mapping_path(epoch_dir, pins):
    phase = read(parent.requirement(epoch_dir, 'phase-proof.json', pins))
    name = phase['mapping']
    check(re.fullmatch(r'shared-live-mapping-[0-9]+\.json', name), 'invalid shared placement mapping name')
    return parent.RAW / 'junction-focus' / name


def manifest_proof(directory, plan, sha):
    stage = plan['stage']
    path = directory / f'{stage}-manifest.json'
    digest = hash_file(path)
    manifest = read(path)
    check(type(manifest['schema']) is int and manifest['schema'] == 1 and manifest['stage'] == stage
          and manifest['plan_sha256'] == sha and plan['created_ns'] < ns(manifest['started_ns'])
          < LAUNCH * PULSE_NS and manifest['started_ns'] <= ns(manifest['finished_ns'])
          and type(manifest['complete']) is bool and type(manifest['outcomes']) is list
          and type(manifest['files']) is dict, 'manifest identity, shape or ordering differs')
    cases = [row['case'] for row in plan['rows']]
    acquired = [item['case'] for item in manifest['outcomes']]
    errors = []
    if acquired != cases[:len(acquired)]:
        errors.append('acquisition differs from prospective case order')
    found = {}
    for expected, item in zip(cases, manifest['outcomes']):
        case = item['case']
        if case == expected and acquired.count(case) == 1 and type(item['complete']) is bool:
            found[case] = item

    raw = parent.RAW
    run = directory / stage
    folders = {folder for row in plan['rows'] for folder in cell_folders(run, row)}
    shared_epochs = {run / 'epochs' / row['epoch'] for row in plan['rows'] if row['mode'] == 'shared'}
    mappings = set()
    for epoch_dir in shared_epochs:
        try:
            mappings.add(shared_mapping_path(epoch_dir, manifest['files']))
        except EVIDENCE_ERRORS:
            # Affected cells report missing or malformed phase proof during replay.
            continue
    bad_paths = []
    pins = {}
    for key, pin in manifest['files'].items():
        child = raw / key
        try:
            check(key == str(child.relative_to(raw)) and '..' not in child.parts
                  and (child in (run / 'inventory-before.json', run / 'inventory-after.json')
                       or any(folder in child.parents for folder in folders)
                       or child in mappings)
                  and SHA.fullmatch(pin), 'unexpected evidence path or digest')
            check(hash_file(child) == pin, 'pinned evidence changed')
            pins[key] = pin
        except EVIDENCE_ERRORS as error:
            errors.append(f'{key}: {error}')
            bad_paths.append(child)
    for name in ('inventory-before.json', 'inventory-after.json'):
        try:
            idle_inventory(run, name, pins)
        except EVIDENCE_ERRORS as error:
            errors.append(str(error))
    return manifest, digest, found, pins, bad_paths, errors


def sealed_files(record, pins):
    check(type(record['files']) is dict, 'missing nested receipt file inventory')
    for key, sha in record['files'].items():
        check(key in pins and pins[key] == sha, 'nested evidence inventory differs: ' + key)


def shared_placement(epoch_dir, cell, closure, scheduler, pins):
    path = shared_mapping_path(epoch_dir, pins)
    key = str(path.relative_to(parent.RAW))
    mapping = read(parent.requirement(path.parent, path.name, pins))
    check(closure['files'].get(key) == pins[key], 'shared mapping is absent from the epoch inventory')
    check(type(mapping['pid']) is int and mapping['pid'] == scheduler['pid']
          and mapping['start_ticks'] == str(scheduler['start_ticks'])
          and scheduler['boot'] == BOOTS[0]
          and re.fullmatch(r'mapping-' + str(scheduler['pid']) + r'-[0-9]+[.]json', mapping['record'])
          and type(mapping['verified_backing_files']) is int and mapping['verified_backing_files'] > 0
          and mapping['opt_in'] is True, 'shared mapping scheduler identity or opt-in differs')
    snapshot = read(parent.requirement(cell, 'ias-after.json', pins))
    expected = {str(thread['tid']): thread['start_ticks'] for thread in snapshot['threads']}
    observed = {tid: ns(thread['start_ticks']) for tid, thread in mapping['threads'].items()}
    check(observed == expected and all(
        exact_json([thread['affinity'], thread['cpu'], thread['policy']], [[3], 3, 0])
        for thread in mapping['threads'].values()
    ), 'shared mapping thread identity or CPU 3/SCHED_OTHER placement differs')
    return key


def check_cache_inputs(row, pins, deployment):
    """Scope parent parsers that follow producer-supplied paths to this epoch."""
    raw = parent.RAW
    folder = raw / 'capacity' / row['case']
    prov = read(parent.requirement(folder, 'provenance.json', pins))
    digests = read(parent.requirement(folder, 'digests.json', pins))
    check([service['epoch'] for service in prov['services']] == ['services/' + row['epoch']]
          and prov['client'] == 'client_group.py', 'cache provenance points outside its cell/epoch')
    for name, sha in digests.items():
        check(Path(name).name == name and name not in ('.', '..')
              and pins.get(str((folder / name).relative_to(raw))) == sha,
              'cache digest outside pinned cell: ' + name)
    service = raw / 'services' / row['epoch']
    files = parent.archive(parent.requirement(service, 'host.tar.gz', pins))
    launch = decode(files['launch.json'])
    config = f'{SRV}/foreground-{row["mode"]}.config'
    check(launch['argv'][1] == config
          and hash_bytes(launch['config_text'].encode()) == deployment['hardware']['server']['pins'][config],
          'foreground configuration differs from deployed bytes')


def replay_cell(row, run, plan, manifest, acquired, pins, deployment, software, prims, bad_paths):
    entry = dict(row=row, arm=arm_of(row), gate=False, operational_gate=False, errors=[])
    if acquired is None:
        entry.update(error='missing or unmatched acquisition cell', errors=['missing or unmatched acquisition cell'])
        return entry
    case = row['case']
    folder = run / 'cells' / case
    epoch_dir = run / 'epochs' / (row['epoch'] or case)
    errors = entry['errors']

    def capture(label, verify, *args, **kwargs):
        try:
            return verify(*args, **kwargs)
        except EVIDENCE_ERRORS as error:
            errors.append(f'{label}: {type(error).__name__}: {error}')
            return None

    def evidence():
        result_path = parent.requirement(folder, 'result.json', pins)
        check(acquired['path'] == str(result_path.relative_to(parent.RAW))
              and acquired['sha256'] == hash_file(result_path), 'cell result identity differs')
        result = read(result_path)
        intent = read(parent.requirement(folder, 'intent.json', pins))
        check(type(result['schema']) is int and result['schema'] == 1 and exact_json(result['row'], row)
              and exact_json({key: intent[key] for key in row}, row)
              and intent['plan_sha256'] == manifest['plan_sha256']
              and ns(result['intent_ns']) == ns(intent['started_ns'])
              and in_order(manifest['started_ns'], intent['started_ns'], result['finished_ns'],
                           manifest['finished_ns']), 'cell intent/order/provenance differs')
        sealed_files(result, pins)
        entry.update(started_ns=result['intent_ns'], finished_ns=result['finished_ns'],
                     acquisition_complete=acquired['complete'])
        error = result['error']
        check(error is None or type(error) is str, 'invalid acquisition error field')
        entry['acquisition_error'] = error
        if error is not None:
            errors.append('recorded acquisition failure: ' + error)

    capture('cell', evidence)
    if acquired['complete'] is not True:
        errors.append('collector recorded incomplete cell')
    folders = cell_folders(run, row)
    if any(folder in path.parents for path in bad_paths for folder in folders):
        errors.append('manifest integrity failure in this cell or epoch')

    def epoch_evidence():
        epoch = row['epoch']
        closure = read(parent.requirement(epoch_dir, 'result.json', pins))
        check(type(closure['schema']) is int and closure['schema'] == 1
              and closure['mode'] == row['mode'] and closure['epoch'] == epoch
              and manifest['started_ns'] <= ns(closure['finished_ns']) <= manifest['finished_ns'],
              'epoch receipt identity or timing differs')
        sealed_files(closure, pins)
        for name in ('inventory-before.json', 'inventory-after.json'):
            idle_inventory(epoch_dir, name, pins)
        return closure

    closure = capture('epoch', epoch_evidence)
    scheduler = capture('scheduler', parent.scheduler_proof, folder, row, deployment, pins)
    cache = guest = None
    if scheduler is not None:
        entry['scheduler'] = scheduler
        if row['mode'] == 'shared' and closure is not None:
            mapping = capture('shared placement', shared_placement, epoch_dir, folder, closure, scheduler, pins)
            if mapping is not None:
                entry['shared_mapping'] = mapping
        if row['role'] != 'dedicated':
            def cache_evidence():
                check_cache_inputs(row, pins, deployment)
                outcome = parent.cache_record(row, scheduler, plan, pins, software, prims)
                client_sha = outcome['public']['client']['client_sha256']
                check(client_sha in {sha for path, sha in deployment['hardware']['client']['pins'].items()
                                     if path.endswith('/mc_coordinated')}, 'cache client binary changed')
                return outcome

            cache = capture('cache', cache_evidence)
            if cache is not None:
                entry['cache'] = cache['public']
        if row['role'] != 'alone':
            guest = capture('worker', parent.worker_source, row, scheduler, pins, prims)
            if guest is not None:
                entry['worker'] = guest['public']
    if row['role'] == 'pulse' and cache is not None and guest is not None:
        def overlap_evidence():
            work, window = guest['public'], cache['public']['window_ns']
            first, last = work['first_verified_ns'], work['last_verified_ns']
            check(window[0] < work['host_start_ns'] <= first < last <= work['host_end_ns'] < window[1],
                  'worker outside conservative GET window')
            entry['overlap_foreground'] = parent.foreground_samples(
                cache['samples'], cache['pid'], row['mode'], [first, last])
            return first, last

        def protected_evidence():
            for name in ('0.tsv', '0.csv'):
                parent.requirement(parent.RAW / 'capacity' / row['alone'], name, pins)
            return parent.protected(row, cache, guest, prims)

        limits = capture('overlap', overlap_evidence)
        if limits is not None:
            protected = capture('protected service', protected_evidence)
            if protected is not None:
                entry['protected'] = protected
            pulse = capture('pulse', actor_role, folder / 'pulse', row, 'pulse', deployment,
                            scheduler, guest, limits, pins, software)
            if pulse is not None:
                entry['pulse'] = {key: value for key, value in pulse.items() if key != 'raw'}
                sentinel = capture('sentinel', actor_role, folder / 'sentinel', row, 'sentinel',
                                   deployment, scheduler, guest,
                                   [cache['public']['outer_window_ns'][1], cache['span'][1]],
                                   pins, software, predecessor=pulse)
                if sentinel is not None:
                    entry['sentinel'] = {key: value for key, value in sentinel.items() if key != 'raw'}
                    slots = pulse['events'] + sentinel['events']
                    if len({(slot['child_pid'], slot['child_start_ticks']) for slot in slots}) != len(slots):
                        errors.append('repeated child identity across pulse and sentinel')

    if errors:
        entry['error'] = errors[0]
        if row['role'] == 'pulse':
            diagnostics = capture('role diagnostics', parent.role_failures, folder, row, pins)
            if diagnostics is not None:
                entry['role_failures'] = diagnostics
    else:
        entry['operational_gate'] = True
    full = entry.get('cache', {}).get('gate') if row['role'] != 'dedicated' else None
    overlap = entry.get('protected', {}).get('gate') if row['role'] == 'pulse' else None
    entry.update(full_slo_gate=full, protected_slo_gate=overlap)
    entry['gate'] = entry['operational_gate'] and (row['role'] == 'dedicated' or full is True) and (
        row['role'] != 'pulse' or overlap is True)
    return entry


def span(values):
    values = [value for value in values if value is not None]
    return [min(values), max(values)] if values else None


def rate(cell):
    value = cell.get('worker', {}).get('mib_per_s')
    return value if type(value) in (int, float) and math.isfinite(value) and value > 0 else None


def arm_report(alone, pulse):
    protected = pulse.get('protected', {})
    windows = {
        'alone_full': alone.get('cache', {}).get('metrics', {}),
        'pulse_full': pulse.get('cache', {}).get('metrics', {}),
        'alone_protected': protected.get('alone', {}),
        'pulse_protected': protected.get('co_run', {}),
    }
    return dict(epoch=alone['row']['epoch'], alone_case=alone['row']['case'], pulse_case=pulse['row']['case'],
                operational=all(cell.get('operational_gate') is True for cell in (alone, pulse)),
                qualifies=rate(pulse) is not None and all(cell.get('gate') is True for cell in (alone, pulse)),
                cache_windows=windows, cache_gates=dict(alone_full=alone.get('full_slo_gate'),
                                                        pulse_full=pulse.get('full_slo_gate'),
                                                        protected=pulse.get('protected_slo_gate')),
                first_p99_us_range=span(record.get('first_p99_us') for record in windows.values()),
                all_p99_us_range=span(record.get('all_p99_us') for record in windows.values()),
                pulse_mib_per_s=rate(pulse),
                slot_response_ms=[slot['response_ms'] for slot in pulse.get('pulse', {}).get('events', [])])


def contrast(blocks, baseline, candidate, expected_count):
    per_block = []
    for block in blocks:
        arms = block['arms']
        if baseline not in arms or candidate not in arms:
            continue
        denominator = block['dedicated_mib_per_s']
        qualifies = bool(denominator and block['dedicated_qualifies']
                         and arms[baseline]['qualifies'] and arms[candidate]['qualifies'])
        base_rate, candidate_rate = (arms[arm]['pulse_mib_per_s'] for arm in (baseline, candidate))
        per_block.append(dict(block=block['block'], seed=block['seed'], qualifies=qualifies,
                              dedicated_mib_per_s=denominator, baseline_mib_per_s=base_rate,
                              candidate_mib_per_s=candidate_rate,
                              normalized_delta=(candidate_rate - base_rate) / denominator if qualifies else None))
    values = [block['normalized_delta'] for block in per_block if block['qualifies']]
    result = dict(baseline=baseline, candidate=candidate, per_block=per_block,
                  expected_blocks=expected_count, qualifying_blocks=len(values),
                  all_qualify=len(per_block) == len(values) == expected_count)
    if result['all_qualify']:
        result.update(mean_normalized_delta=mean(values), sample_sd=stdev(values), range=span(values),
                      paired_pct95=parent.ci(values))
    return result


def report_effect(cells):
    blocks = []
    for block, group in groupby(cells, key=lambda cell: cell['row']['block']):
        group = list(group)
        dedicated = next(cell for cell in group if cell['row']['role'] == 'dedicated')
        co_runs = {(cell['arm'], cell['row']['role']): cell for cell in group if cell is not dedicated}
        arms = {arm: arm_report(cell, co_runs[arm, 'pulse'])
                for (arm, role), cell in co_runs.items() if role == 'alone'}
        blocks.append(dict(block=block, seed=dedicated['row']['seed'], arms=arms,
                           acquired_order=[cell['row']['case'] for cell in group if 'started_ns' in cell],
                           dedicated_case=dedicated['row']['case'], dedicated_mib_per_s=rate(dedicated),
                           dedicated_qualifies=dedicated.get('gate') is True))
    practical = contrast(blocks, 'stock2', 'shared4', 5)
    practical['threshold'] = .10
    practical['promote'] = (practical['all_qualify']
                            and practical['mean_normalized_delta'] >= practical['threshold']
                            and practical['paired_pct95'][0] > 0)
    return dict(blocks=blocks, practical=practical, placement=contrast(blocks, 'stock4', 'stock2', 3))


def adjudicate_order(cells):
    errors = parent.order_check(cells)
    epochs = {}
    scheduler_epochs = {}
    for cell in cells:
        if 'scheduler' not in cell:
            continue
        row = cell['row']
        epoch = row['epoch'] or row['case']
        scheduler = scheduler_id(cell['scheduler'])
        if epochs.setdefault(epoch, scheduler) != scheduler:
            errors.append('scheduler changed within paired epoch ' + epoch)
        mode = row['mode']
        previous_mode, previous_epoch = scheduler_epochs.setdefault(scheduler, (mode, epoch))
        if previous_epoch != epoch and (previous_mode, mode) != ('hw50', 'hw50'):
            errors.append('non-stock scheduler reused across acquisition epochs at ' + epoch)
    # An unproved order cannot establish matched blocks.
    if errors:
        for cell in cells:
            cell['gate'] = cell['operational_gate'] = False
    return errors


def idle_inventory(folder, name, pins):
    inventory = read(parent.requirement(folder, name, pins))
    expected = {host: dict(processes=[], policies=[]) for host in ('server', 'client')}
    check(inventory == expected, 'occupied inventory: ' + str(folder / name))


def replay(directory, stage, sha, *, held_plan_sha=None):
    check(directory.parent == parent.RAW / 'junction-focus' / STUDY and directory.resolve() == directory,
          'expected a canonical closed bootstrap-alternative directory')
    check(hash_file(Path(parent.__file__).resolve()) == PARENT_SHA, 'parent reducer source changed')
    deployment_path = directory / 'deployment.json'
    deployment_sha = hash_file(deployment_path)
    deployment = read(deployment_path)
    plan = read_plan(directory / f'{stage}-plan.json', stage, sha, deployment, deployment_sha)
    other_stage = 'held' if stage == 'pilot' else 'pilot'
    other_path = directory / f'{other_stage}-plan.json'
    other_sha = held_plan_sha if stage == 'pilot' else hash_file(other_path)
    check(other_sha is not None and SHA.fullmatch(other_sha), 'need external held-plan SHA for pilot replay')
    other = read_plan(other_path, other_stage, other_sha, deployment, deployment_sha)
    check(plan['schedules'] == other['schedules'], 'pilot and held schedule inventories differ')
    software = deployment_proof(directory, deployment)
    manifest, digest, found, pins, bad_paths, errors = manifest_proof(directory, plan, sha)
    seal_path = directory/'stage-seal.json'
    seal_sha = hash_file(seal_path)
    seal = read(seal_path)
    held_pin, pilot_pin = (other_sha, sha) if stage=='pilot' else (sha, other_sha)
    check(exact_json(seal, dict(schema=1,study=STUDY,deployment_sha256=deployment_sha,
              pilot_plan_sha256=pilot_pin,held_plan_sha256=held_pin,sealed_ns=ns(seal['sealed_ns'])))
          and manifest['seal_sha256']==seal_sha and manifest['held_plan_sha256']==held_pin
          and manifest['study']==STUDY and in_order(plan['created_ns'], seal['sealed_ns'], manifest['started_ns']),
          'both prospectively sealed plans must match the acquisition')
    result = dict(schema=1, study=STUDY, stage=stage, stamp=plan['stamp'], plan_sha256=sha,
                  method='bootstrap-alternative-operational-v1', seal_sha256=seal_sha,
                  held_plan_sha256=other_sha if stage == 'pilot' else sha,
                  deployment_sha256=deployment_sha, manifest_sha256=digest,
                  reducer_sha256=hash_file(Path(__file__).resolve()), parent_reducer_sha256=PARENT_SHA,
                  manifest_error=manifest['error'], integrity_errors=errors, cells=[],
                  unmatched_outcomes=[item for item in manifest['outcomes'] if item['case'] not in found])
    if stage == 'held':
        try:
            result['admission'] = held_admission(directory, manifest, sha, other, other_sha)
        except EVIDENCE_ERRORS as error:
            errors.append(f'admission: {type(error).__name__}: {error}')
    elif manifest['admission_sha256'] is not None:
        errors.append('pilot carries an admission witness')
    prims = parent.primitives()
    parent.caps_from_schedule(prims, plan, directory)
    for row in plan['rows']:
        result['cells'].append(replay_cell(row, directory / stage, plan, manifest, found.get(row['case']),
                                           pins, deployment, software, prims, bad_paths))
    errors.extend(adjudicate_order(result['cells']))
    closed = (not errors and manifest['error'] is None and manifest['complete'] is True
              and len(found) == len(plan['rows']) and all(item['complete'] for item in found.values()))
    result['acquisition_closed'] = closed
    result['operational_gates_passed'] = closed and all(cell['operational_gate'] for cell in result['cells'])
    result['slo_gates_passed'] = closed and all(cell['gate'] for cell in result['cells'])
    result['passed'] = result['operational_gates_passed']
    if stage == 'held':
        effect = report_effect(result['cells'])
        result['effect'] = effect
        result['passed'] = closed and effect['practical']['all_qualify']
        effect['practical']['promote'] = result['passed'] and effect['practical']['promote']
        result['deployment_claim'] = effect['practical']['promote']
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('stage', choices=tuple(SEEDS))
    parser.add_argument('--plan-sha256', required=True)
    parser.add_argument('--held-plan-sha256', help='required external held plan hash for pilot replay')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    if not SHA.fullmatch(args.plan_sha256):
        parser.error('expected exact plan SHA-256')
    if args.stage == 'pilot' and not (args.held_plan_sha256 and SHA.fullmatch(args.held_plan_sha256)):
        parser.error('pilot replay requires --held-plan-sha256')
    if args.stage == 'held' and args.held_plan_sha256 is not None:
        parser.error('held replay uses --plan-sha256 for the held plan')
    output = args.output.parent.resolve() / args.output.name
    if (output.exists() or output.is_symlink() or output.is_relative_to(parent.RAW)
            or output.is_relative_to(args.directory.resolve())):
        parser.error('--output must be a new path outside the input tree')
    try:
        result = replay(args.directory.absolute(), args.stage, args.plan_sha256,
                        held_plan_sha=args.held_plan_sha256)
        serialized = json.dumps(result, sort_keys=True, indent=2, allow_nan=False)
    except EVIDENCE_ERRORS as error:
        result = dict(schema=1, study=STUDY, stage=args.stage, plan_sha256=args.plan_sha256,
                      passed=False, error=f'{type(error).__name__}: {error}')
        serialized = json.dumps(result, sort_keys=True, indent=2)
    with output.open('x') as stream:
        stream.write(serialized + '\n')
    print(json.dumps(dict(passed=result['passed'], deployment_claim=result.get('deployment_claim'),
                          output=str(output), output_sha256=hash_file(output)), sort_keys=True))
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
