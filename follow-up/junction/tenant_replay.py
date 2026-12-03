#!/usr/bin/env python3
"""Offline independent adjudication of the frozen Junction churn acquisition."""
import argparse
from collections import Counter
import csv
import datetime
import hashlib
import io
from itertools import product
import json
import math
import os
from pathlib import Path
import re
from statistics import mean, median
import sys
import tarfile

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
RAW = ROOT / 'artifacts/extension-2026-12-02/burst'
BOOTS = ('55c9e9ad-ad82-4822-b0e4-807c6e312591', '02ba7db3-2e78-4005-91de-e9711f73217c')
REMOTE = '/users/jahnke/junction-dec02-stretch-329924/server'
SRV = REMOTE + '/followup'
RUNTIME = REMOTE + '/baseline/build/junction/junction_run'
CACHE = SRV + '/service-bin/usr/bin/memcached'
PULSE_NS = 1_000_000_000
LIMIT_NS = 750_000_000
LAUNCH = int(datetime.datetime.fromisoformat('2026-12-03T07:15:00-05:00').timestamp())
STOP = LAUNCH + 15 * 60
CPU = {'hw50': {4}, 'shared': {2, 4}}
MODE = tuple(CPU)
SHA = re.compile('[a-f0-9]{64}')
VERSION = b'memcached 1.6.24'
TEMPLATE = b'''host_addr 10.10.1.4
host_netmask 255.255.255.0
host_gateway 10.10.1.2
runtime_kthreads 1
runtime_spinning_kthreads 0
runtime_guaranteed_kthreads 0
runtime_priority be
runtime_qdelay_us 1
runtime_quantum_us 0
enable_directpath qs
'''
MIN_RPS = 3920
N = 96_000
KINDS = {'dedicated': (), 'alone': (), 'quiet': ('quiet',), 'pulse': ('pulse', 'sentinel')}


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def exact_pairs(pairs):
    result = dict(pairs)
    check(len(pairs) == len(result), 'duplicate JSON member')
    return result


def decode(value):
    def reject(token):
        raise ValueError('nonfinite JSON token ' + token)
    return json.loads(value, object_pairs_hook=exact_pairs, parse_constant=reject)


def read(path):
    return decode(path.read_bytes())


def hash_file(path):
    check(path.is_file() and path.resolve() == path, 'missing/nonregular evidence ' + str(path))
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def hash_bytes(value):
    return hashlib.sha256(value).hexdigest()


def ns(value):
    check(type(value) is int and value > 0, 'invalid monotonic/wall timestamp')
    return value


def identity(process):
    return tuple(process[key] for key in ('pid', 'start_ticks', 'ppid', 'pgrp', 'session'))


def scheduler_id(record):
    return ns(record['pid']), ns(record['start_ticks'])


def in_order(*times):
    return all(ns(a) <= ns(b) for a, b in zip(times, times[1:]))


def phase_matches(phase, scheduler):
    actual = phase['iokernel']
    check(phase['boot'] == BOOTS[0] and actual['pid'] == scheduler['pid']
          and actual['sha256'] == scheduler['sha256'], 'service/worker scheduler process or boot differs')


def archive(path, *, ceiling=20*1024*1024):
    contents = {}
    total = 0
    with tarfile.open(path, 'r:gz') as stream:
        for member in stream:
            name = member.name.removeprefix('./')
            if name in ('', '.') and member.isdir():
                continue
            check(bool(re.fullmatch(r'[A-Za-z0-9_.-]+', name))
                  and name not in ('.', '..') and name not in contents and member.isfile(),
                  'invalid/duplicate archive member ' + member.name)
            total += member.size
            check(total <= ceiling, 'archive decoded byte bound exceeded')
            contents[name] = stream.extractfile(member).read()
    return contents


def load_lines(value):
    check(value.endswith(b'\n'), 'unterminated JSONL witness')
    return [decode(line) for line in value.splitlines()]


def plans(stage, stamp):
    prefix = 'jf-chp-' if stage == 'pilot' else 'jf-cha-'
    check(re.fullmatch(re.escape(prefix) + r'[a-z0-9]+(?:-[a-z0-9]+)*', stamp)
          and len(stamp) <= 38, 'unexpected stage stamp')
    seeds = [80611] if stage == 'pilot' else range(80621, 80626)
    rows = []
    for ordinal, seed in enumerate(seeds, 1):
        block = f'{stamp}-b{ordinal}'
        dedicated = block + '-ded'
        den = dict(block=ordinal, seed=seed, case=dedicated, mode='hw50', role='dedicated',
                   alone=None, epoch=None, ded=dedicated)
        if ordinal % 2:
            rows.append(den)
        for mode in (MODE if ordinal % 2 else MODE[::-1]):
            epoch = block + '-' + mode
            alone = epoch + '-alone'
            if stage == 'pilot':
                roles = ['alone', 'pulse']
            else:
                conditions = ['quiet', 'pulse'] if ordinal in (1, 2, 5) else ['pulse', 'quiet']
                roles = ['alone', *conditions] if ordinal % 2 else [*conditions, 'alone']
            rows.extend(dict(block=ordinal, seed=seed, case=epoch+'-'+role, mode=mode,
                             role=role, alone=alone, epoch=epoch, ded=dedicated) for role in roles)
        if ordinal % 2 == 0:
            rows.append(den)
    return rows


def read_stage(directory, stage, plan_sha):
    expected_parent = RAW / 'junction-focus/tenant-churn'
    check(directory.parent == expected_parent and directory.resolve() == directory,
          'stage directory must be a canonical primary tenant-churn stage')
    deployment_path = directory / 'deployment.json'
    deployment = read(deployment_path)
    check((deployment['launch_cutoff'], deployment['stop_cutoff']) == (LAUNCH, STOP)
          and deployment['stamps']['held'] == directory.name,
          'deployment cutoffs or directory mismatch')
    plan_path = directory / f'{stage}-plan.json'
    check(hash_file(plan_path) == plan_sha, 'plan hash differs from the prospective receipt')
    plan = read(plan_path)
    stamp = deployment['stamps'][stage]
    check(plan['schema'] == 1 and plan['study'] == 'tenant-churn' and plan['stage'] == stage
          and plan['stamp'] == stamp and plan['deployment_sha256'] == hash_file(deployment_path)
          and plan['created_ns'] == deployment['created_ns']
          and plan['rows'] == plans(stage, stamp), 'freeze/matched case order differs')
    method = plan['method']
    for key, value in dict(rate=4000, seconds=24, port=44141, guest_seconds=8, physical_cpus=[2,3,4],
                           pulse_count=6, pulse_interval_ns=PULSE_NS, slot_limit_ns=LIMIT_NS,
                           supervisor_cpu=0, transient_cpu=4, minimum_rps_fraction=.98,
                           p99_us_max=200, minimum_pacing_fraction=.99, stressed_gain_minimum=.10,
                           interval_confidence=.95, dedicated_mode='hw50').items():
        check(method[key] == value, 'changed plan method: '+key)
    check(set(plan['schedules']) == {'80611', *map(str, range(80621, 80626))}
          and len(set(plan['schedules'].values())) == 6
          and all(SHA.fullmatch(item) for item in plan['schedules'].values()), 'seed schedule overlap')
    check(hash_file(directory / 'tenant_actor.py') == deployment['actor']['sha256'], 'staged actor SHA differs')
    pins = read(RAW / 'server-software.json')
    shared = read(RAW / 'junction-focus/share-profile.json')
    stock_path = REMOTE + '/baseline/lib/caladan/iokerneld'
    shared_path = REMOTE + '/' + shared['relative']
    arguments = ['ias','nobw','noht','noidlefastwake','numanode','-1','2,3,4','nicpci','0000:41:00.0']
    check(deployment['scheduler'] == {
        'hw50': dict(argv=[stock_path,*arguments], sha256=pins[stock_path]),
        'shared': dict(argv=[shared_path,*arguments], sha256=shared['digest'])}, 'unmatched scheduler deployment')
    hardware = deployment['hardware']
    check((hardware['server']['boot'], hardware['client']['boot']) == BOOTS
          and hardware['server']['pins'][CACHE] == pins[CACHE]
          and hardware['server']['pins'][RUNTIME] == pins[RUNTIME]
          and hardware['server']['pins'][deployment['actor']['path']] == deployment['actor']['sha256'],
          'boot and deployed image provenance')
    topo = hardware['server']['topology']
    check(all(topo[str(c)]['thread_siblings_list'] == f'{c},{c+16}' for c in (2,3,4))
          and len({(topo[str(c)]['physical_package_id'],topo[str(c)]['core_id']) for c in (2,3,4)}) == 3,
          'unexpected physical scheduler budget')
    return plan, deployment, pins


def manifest_check(directory, stage, plan, sha):
    path = directory / f'{stage}-manifest.json'
    manifest = read(path)
    check(manifest['schema'] == 1 and manifest['stage'] == stage
          and manifest['plan_sha256'] == sha and manifest['started_ns'] > plan['created_ns']
          and manifest['finished_ns'] >= manifest['started_ns'], 'manifest identity or ordering')
    check(type(manifest['complete']) is bool and type(manifest['outcomes']) is list, 'manifest shape')
    held_rows = [row['case'] for row in plan['rows']]
    acquired = [item['case'] for item in manifest['outcomes']]
    check(acquired == held_rows[:len(acquired)], 'acquisition differs from prospective order')
    failures = []
    for key, pin in manifest['files'].items():
        try:
            child = Path(key)
            check(not child.is_absolute() and '..' not in child.parts and SHA.fullmatch(pin),
                  'invalid evidence manifest path')
            check(hash_file(RAW / child) == pin, 'pinned evidence changed')
        except (OSError, ValueError) as error:
            failures.append(f'{key}: {error}')
    return manifest, hash_file(path), failures


def requirement(folder, name, pins):
    path = folder / name
    check(pins.get(str(path.relative_to(RAW))) == hash_file(path), 'missing pinned raw file '+str(path))
    return path


def actor_logs(log, eligible, saved):
    check(log.endswith(b'\n'), 'truncated tenant log')
    lines = log.split(b'\n')[:-1]
    check([line for line in lines if line.lstrip().lower().startswith(b'memcached ')] == [VERSION],
          'expected one exact Memcached version output')
    rules = {
        'provisioned': rb'cfg: provisioned 1 cores \(0 guaranteed, 1 burstable, 0 spinning\)',
        'priority': rb'cfg: task is best effort \(BE\)',
        'address': rb'addr:\s+10\.10\.1\.4',
        'control': rb'CPU (' + b'|'.join(f'{core:02d}'.encode() for core in sorted(eligible)) +
                   rb')\| <5> started control server on port 47',
    }
    check(set(saved) == set(rules), 'registration marker inventory differs')
    for key, pattern in rules.items():
        matched = [line for line in lines if re.search(pattern + rb'[ \t]*$', line)]
        check(len(matched) == 1 and lines.index(matched[0]) < lines.index(VERSION)
              and matched[0].decode('ascii', errors='replace') == saved[key],
              'tenant registration marker differs: '+key)
        if key != 'control':
            cpu_tag=re.search(rb'\bCPU (\d+)\|', matched[0])
            check(cpu_tag is not None and int(cpu_tag[1])==4, 'tenant bootstrapped outside CPU 4')
    return int(re.search(r'CPU (\d+)', saved['control'])[1])


def slot_event(slot, index, role, anchor, receipt, records, limit):
    case = receipt['case']
    eligible = CPU[receipt['mode']]
    check(slot['number'] == index and slot['ok'] is True and slot['error'] is None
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
    if role == 'quiet':
        check(all(slot[key] is None for key in ('start_host_ns','popen_return_host_ns','exit_host_ns',
                   'cleanup_finished_host_ns','child','log','registration','version_line','returncode')),
              'quiet slot has guest-launch evidence')
        return event
    start, spawned, exit_at, reaped = (ns(slot[key]) for key in (
        'start_host_ns','popen_return_host_ns','exit_host_ns','cleanup_finished_host_ns'))
    check(in_order(dispatch,start,spawned,exit_at,reaped,end)
          and type(slot['returncode']) is int and slot['returncode'] == 0
          and slot['version_line'] == VERSION.decode(), 'invalid process timeline or exit')
    child = slot['child']
    initial = child['at_spawn']
    check(child['pid'] == initial['pid'] == initial['pgrp'] == initial['session']
          and initial['ppid'] == receipt['supervisor']['pid'] and child['bootstrap_cpu'] == 4
          and child['unit_clean'] is True and child['other_unit_pids'] == []
          and child['exit_observation'] == 'waitid'
          and identity(initial) == identity(child['before_cleanup']), 'child custody or cleanup differs')
    observations = []
    for key in ('first_runtime','last_runtime'):
        process = child[key]
        if process is not None:
            check(identity(process) == identity(initial)
                  and process['cpu'] in eligible and process['cpus'] in [[cpu] for cpu in eligible]
                  and spawned <= ns(process['observed_host_ns']) <= exit_at
                  and process['cgroup'] == receipt['unit']['cgroup'], 'ineligible runtime sample')
            observations.append(process['cpu'])
    check(len(observations)==2, 'no live verified tenant executable sample')
    check(child['first_runtime']['observed_host_ns']<=child['last_runtime']['observed_host_ns'],
          'reversed live tenant evidence')
    logname = f'slot-{index}.log'
    log = records[logname]
    check(slot['log'] == dict(path=logname,bytes=len(log),sha256=hash_bytes(log),complete=True),
          'raw tenant log differs from completion receipt')
    control_cpu = actor_logs(log, eligible, slot['registration'])
    return dict(event, start_host_ns=start, exit_host_ns=exit_at, cleanup_host_ns=reaped,
                child_pid=child['pid'], child_start_ticks=initial['start_ticks'],
                sampled_runtime_cpus=observations, control_log_cpu=control_cpu,
                log_sha256=hash_bytes(log), response_ms=(exit_at-intended)/1e6,
                startup_ms=(exit_at-start)/1e6, launch_lag_ms=(start-intended)/1e6)


def check_drain(folder, row, role, deployment, scheduler, pins):
    case, mode = row['case'], row['mode']
    unit = f'junction-churn-{case}-{role}.service'
    remote = f'{SRV}/churn/{case}/{role}'
    command = read(requirement(folder,'command.json',pins))
    expected = ['sudo','-n','systemd-run','--quiet','--wait','--collect',
                '--unit='+unit.removesuffix('.service'),'--property=RuntimeMaxSec=60s',
                '--property=KillMode=control-group','--property=TimeoutStopSec=3s',
                '/usr/bin/taskset','-c','0','/usr/bin/python3',deployment['actor']['path'],
                role,case,mode,str(scheduler['pid']),str(scheduler['start_ticks']),scheduler['sha256']]
    check(command['unit'] == unit and command['remote'] == remote
          and command['argv'] == expected and command['ssh_argv'][-len(expected):] == expected,
          'supervisor command identity differs')
    require_result = read(requirement(folder,'result.json',pins))
    path = requirement(folder,'evidence.tar.gz',pins)
    check(require_result['schema'] == 1 and type(require_result['exit']) is int and require_result['exit'] == 0
          and require_result['drained'] is True and require_result['issues'] == []
          and require_result['archive_sha256'] == hash_file(path), 'actor nonzero, undrained, or archive mismatch')
    witnesses = [read(requirement(folder,name+'.json',pins))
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
    unit, remote, host_times, path = check_drain(folder,row,role,deployment,scheduler,pins)
    files = archive(path, ceiling=8*1024*1024)
    count = 1 if role == 'sentinel' else 6
    expected = {'runtime.config','actor.json'}
    if role != 'quiet':
        expected.update(f'slot-{n}.log' for n in range(1,count+1))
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
          and lease['name'] == unit and lease['cgroup'] == cg and {0,*CPU[row['mode']]} <= set(lease['cpus'])
          and lease['properties']['ControlGroup'] == cg and lease['properties']['KillMode'] == 'control-group'
          and lease['properties']['SendSIGKILL'] == 'yes' and lease['properties']['Restart'] == 'no'
          and identity(lease['lineage'][0]) == identity(supervisor), 'supervisor placement/lease differs')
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
    expected_app = ['taskset','-c','4',RUNTIME,cfg,'--interpreter_path='+REMOTE+'/baseline/install/bin/ld.so',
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
              and receipt['preceding_actor']['path'] == f'{SRV}/churn/{row["case"]}/pulse/actor.json'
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
    events = [slot_event(slot,i,role,anchor,receipt,files,limits)
              for i,slot in enumerate(receipt['slots'],1)]
    check(all(a['finished_host_ns'] < b['intended_host_ns'] for a,b in zip(events,events[1:]))
          and events[-1]['finished_host_ns'] <= receipt['finished_host_ns'], 'events were not strictly serial')
    return dict(events=events,raw=receipt,drained_ns=host_times[1],archive_sha256=hash_file(path),
                receipt_sha256=hash_bytes(files['actor.json']))


def primitives():
    for path in reversed([ROOT/'follow-up'/unit for unit in ('junction','burst','ias')]):
        sys.path.insert(0,str(path))
    import capacity_trial
    import held_custody
    import pacing
    import study
    import worker_profiles
    return capacity_trial, held_custody, pacing, study, worker_profiles


def caps_from_schedule(prims, plan, path):
    # Recreate the generator's deterministic inputs under the allowed scratch root.
    from tempfile import TemporaryDirectory
    generator = prims[0]
    with TemporaryDirectory() as directory:
        for seed in plan['schedules']:
            fresh = Path(directory).resolve() / (seed+'.tsv')
            check(generator.schedule(fresh,4000,24,0,1,'sync',int(seed)) == N
                  and hash_file(fresh) == plan['schedules'][seed], 'schedule does not replay '+str(path))


def worker_source(row, scheduler, pins, prims):
    name,mode = row['case'],row['mode']
    folder = RAW/'ias/guests'/name
    for filename in ('evidence.tar.gz','command.json','exit.json'):
        requirement(folder,filename,pins)
    _,_,_,study,profiles = prims
    profiles.verify_config(name,mode,'file',1)
    result = study.verified_guest(name,scheduler['argv'])
    fs = archive(folder/'evidence.tar.gz')
    receipt = decode(fs['receipt.json'])
    phase_matches(receipt['phase'],scheduler)
    check(scheduler_id(receipt['scheduler']) == scheduler_id(scheduler)
          and receipt['boot'] == BOOTS[0] and receipt['seconds'] == 8
          and receipt['output'].get('path','work.csv').endswith('work.csv'),
          'worker seed-cell or scheduler mismatch')
    lines = load_lines(fs['samples.jsonl'])
    child = receipt['child']
    for sample in lines:
        check(scheduler_id(sample['scheduler']) == scheduler_id(scheduler)
              and sample['scheduler']['cpu'] == 3
              and identity(sample['worker']) == identity(child), 'worker live identity switched')
    work = list(csv.DictReader(io.StringIO(fs['work.csv'].decode('ascii'))))
    prior = None
    for row_values in work:
        current = tuple(int(row_values[key]) for key in ('monotonic_ns','thread_cpu_ns','units',
                                                         'verified_bytes','compressed_bytes'))
        check(current[2] * 65536 == current[3] and all(value >= 0 for value in current),
              'invalid verified compression record')
        if prior is not None:
            check(prior[0] < current[0] and all(a<=b for a,b in zip(prior[1:],current[1:])),
                  'worker output regresses')
        prior = current
    check(prior[3] == result['verified_bytes'] > 0 and prior[4] > 0, 'no verified compression')
    mib_s = prior[3] * 1e9 / (2**20 * (receipt['exit_host_ns']-receipt['launch_host_ns']))
    check(mib_s == result['host_mib_s'], 'worker elapsed-time denominator differs')
    return dict(public=dict(result,mib_per_s=mib_s,compressed_bytes=prior[4],
                            sampled_cpus=dict(Counter(v['worker']['cpu'] for v in lines))),
                receipt=receipt,receipt_sha256=hash_bytes(fs['receipt.json']),first=lines[0],
                sample_line=fs['samples.jsonl'].split(b'\n',1)[0])


def scheduler_proof(cell,row,deployment,pins):
    frozen = deployment['scheduler'][row['mode']]
    subset = {}
    for name in ('ias-before.json','ias-after.json'):
        proof = read(requirement(cell,name,pins))
        pid, ticks = scheduler_id(proof)
        threads = proof['threads']
        check(len(threads)>=2 and len({t['tid'] for t in threads})==len(threads)
              and pid in {t['tid'] for t in threads}, 'incomplete scheduler CPU samples')
        observed = {}
        for t in threads:
            target = 3 if t['tid']==pid or row['mode']=='shared' else 2
            check(t['affinity']==[target], 'scheduler mask changed')
            observed[t['tid']] = ns(t['start_ticks'])
        check(ticks == observed[pid] and proof['before_ns']<=proof['after_ns'], 'scheduler PID/start proof')
        value = dict(pid=pid,start_ticks=ticks,boot=BOOTS[0],**frozen)
        if subset:
            check(subset == (value,observed), 'scheduler identity changed across cell')
        subset = value,observed
    if row['epoch'] is not None:
        check(read(requirement(cell,'scheduler.json',pins)) == subset[0], 'stored scheduler pin differs')
    return subset[0]


def service_proof(row,scheduler,pins,software):
    folder = RAW/'services'/row['epoch']
    ready = read(requirement(folder,'verified-server.json',pins))
    controller = read(requirement(folder,'controller-end.json',pins))
    fs = archive(requirement(folder,'host.tar.gz',pins))
    launch, stop, before, after = (decode(fs[name+'.json']) for name in ('launch','stop','before','after'))
    check(decode(fs['verified-server.json']) == ready and ready['boot'] == BOOTS[0]
          and ready['instance'] == launch['instance'] == row['epoch']
          and ready['launch_token'] == launch['launch_token']
          and ready['port'] == launch['port'] == 44141 and ready['threads'] == 1
          and ready['server_elf_sha256'] == launch['server_elf_sha256'] == software[CACHE]
          and ready['runtime_sha256'] == launch['runtime_sha256'] == software[RUNTIME]
          and ready['mapped']['memcached']['sha256'] == software[CACHE]
          and ready['mapped']['libevent']['sha256'] == ready['libevent_sha256']
          and ready['mapping_scope'] == 'junction_guest'
          and ready['scheduler_argv'] == launch['scheduler_argv'] == scheduler['argv'], 'different service image/launch')
    phase_matches(ready['phase'],scheduler)
    if 'scheduler' in ready:
        check(scheduler_id(ready['scheduler'])==scheduler_id(scheduler), 'foreground scheduler start changed')
    check(controller['ready'] is True and controller['error'] is None
          and type(controller['exit']) is int and controller['exit']==0 and controller['issues']=={}
          and stop['reason']=='requested' and stop['error'] is None and stop['pid']==ready['pid']
          and stop['verified'] is True and stop['maps_observed'] is True
          and in_order(before['monotonic_ns'],after['monotonic_ns'])
          and ns(before['wall_ns']) < LAUNCH*PULSE_NS and ns(after['wall_ns']) < STOP*PULSE_NS,
          'service failed or was not drained within its owned window')
    return ready,load_lines(fs['task-samples.jsonl']),[before['monotonic_ns'],after['monotonic_ns']]


def foreground_samples(samples,pid,mode,window):
    times = []
    starts = set()
    cpus = Counter()
    for row in samples:
        if not window[0] < row['monotonic_ns'] < window[1]:
            continue
        key = str(pid)
        check(row['pid'] == pid and set(row['threads']) == {key}, 'unverified foreground tasks')
        task = row['threads'][key]
        fields = task['stat'].rsplit(')',1)[1].split()
        cpu = int(fields[36])
        check(cpu in CPU[mode] and task['cpus'] == [cpu], 'foreground task outside allocation')
        starts.add(int(fields[19]))
        times.append(row['monotonic_ns'])
        cpus[cpu] += 1
    check(len(times)>=3 and len(starts)==1 and all(a<b for a,b in zip(times,times[1:])),
          'unproved foreground residency/timing')
    return dict(cpus=dict(cpus),first_ns=times[0],last_ns=times[-1],start_ticks=starts.pop())


def cache_record(row,scheduler,plan,pins,software,prims):
    folder = RAW/'capacity'/row['case']
    for name in ('analysis.json','trial.json','provenance.json','group.json','group-result.json','digests.json',
                 '0.tsv','0.csv','counts.json'):
        requirement(folder,name,pins)
    _, custody, _, study, _ = prims
    client = custody._check_receipts(folder,row['seed'])
    check(client['boot']==BOOTS[1] and client['schedule_sha256']==plan['schedules'][str(row['seed'])]
          and client['start_wall_ns'] < LAUNCH*PULSE_NS and client['end_wall_ns'] < STOP*PULSE_NS,
          'wrong frozen schedule, client boot or cutoff')
    raw = custody._check_raw(folder,client['origin_ns'],client['schedule_sha256'])
    metrics = study.audit(row)
    check(raw['rows'] == metrics['scheduled'] == N, 'incomplete cache commands')
    server, samples, service_span = service_proof(row,scheduler,pins,software)
    counts = read(folder/'counts.json')
    check(all(int(counts[key]['pid'])>0 for key in ('before','after'))
          and all(counts['before'][key]==counts['after'][key] for key in ('get_misses','evictions'))
          and all(int(counts['after'][key])-int(counts['before'][key])==N for key in ('cmd_get','get_hits')),
          'external operation counters differ')
    from capacity_analysis import map_endpoint, read_clock
    analysis=read(folder/'analysis.json')
    window=analysis['common_server_window_ns']
    service=analysis['services'][0]
    phases,gap=read_clock(read(folder/'trial.json')['clock'])
    start_min,start_max=map_endpoint(service['first_write_client_ns'],'before',phases,gap,'first GET write')
    _,last_reply_max=map_endpoint(raw['max_completion_ns'],'after',phases,gap,'last GET reply')
    check(window and service_span[0]<start_min<=start_max==window[0]<window[1]<=last_reply_max<service_span[1]
          and raw['max_completion_ns']==service['last_observed_client_ns'],
          'GET writes/replies lie outside the owned server epoch')
    guard = bool(metrics['gate'] and raw['first_write_pacing']>=.99)
    return dict(public=dict(metrics=metrics,client=client,raw=raw,gate=guard,window_ns=window,
                            outer_window_ns=[start_min,last_reply_max],foreground=foreground_samples(samples,server['pid'],row['mode'],window)),
                folder=folder,samples=samples,pid=server['pid'],span=service_span)


def protected(row,cache,guest,prims):
    _, _, _, study, _ = prims
    baseline = RAW/'capacity'/row['alone']
    measured = cache['folder']
    check(hash_file(measured/'0.tsv')==hash_file(baseline/'0.tsv'), 'protected schedule mismatch')
    lower,upper,end = study.thresholds(measured,guest['public'])
    grouped = [dict(full_first=0,full_writes=0,latencies=[],first_lats=[],release=0,writes=0,
                    failed=0,lo=None,hi=None) for _ in range(2)]
    with (measured/'0.csv').open() as co, (baseline/'0.csv').open() as alone:
        for pair in zip(csv.DictReader(co),csv.DictReader(alone),strict=True):
            a,b = pair
            check(all(a[k]==b[k] for k in ('ordinal','position','offset_ns','conn','key')),
                  'co-run and alone row identity differs')
            target=int(a['intended_ns'])
            selected=lower<=target<upper
            for index,raw in enumerate(pair):
                bucket=grouped[index]
                first=raw['position']=='1'
                intended=int(raw['intended_ns'])
                release=int(raw['release_ns'])
                written=int(raw['write_ns'])
                if first:
                    bucket['full_first']+=1
                    bucket['full_writes']+=0<=written-intended<=10_000
                if not selected:
                    continue
                resolved=int(raw['completion_ns'])
                valid=raw['status']=='ok' and (index!=0 or resolved<end)
                latency=resolved-intended if valid else math.inf
                bucket['latencies'].append(latency)
                bucket['failed']+=not valid
                bucket['lo']=intended if bucket['lo'] is None else bucket['lo']
                bucket['hi']=resolved if bucket['hi'] is None else max(resolved,bucket['hi'])
                if first:
                    bucket['first_lats'].append(latency)
                    bucket['release']+=0<=release-intended<=10_000
                    bucket['writes']+=0<=written-intended<=10_000

    def percentile(sequence):
        value=sorted(sequence)[math.ceil(.99*len(sequence))-1]
        return (value/1000) if math.isfinite(value) else None

    records=[]
    for bucket in grouped:
        n=len(bucket['latencies'])
        m=len(bucket['first_lats'])
        check(n>=1000 and m and bucket['full_first'], 'not enough protected observations')
        first99=percentile(bucket['first_lats'])
        whole99=percentile(bucket['latencies'])
        failed=bucket['failed']
        throughput=(n-failed)/max(n/4000,(bucket['hi']-bucket['lo'])/1e9)
        release=bucket['release']/m
        writes=bucket['writes']/m
        full=bucket['full_writes']/bucket['full_first']
        gate=(not failed and first99 is not None and whole99 is not None and
              max(first99,whole99)<=200 and throughput>=MIN_RPS and min(release,writes,full)>=.99)
        records.append(dict(n=n,first_n=m,first_p99_us=first99,all_p99_us=whole99,failed=failed,
                            intended_throughput=throughput,first_release_pacing=release,
                            first_write_pacing=writes,full_first_write_pacing=full,gate=gate))
    return dict(co_run=records[0],alone=records[1],gate=all(v['gate'] for v in records),
                co_client_bounds_ns=[lower,upper,end])


def role_failures(path,row,pins):
    details={}
    for role in KINDS[row['role']]:
        location=path/role
        observations={}
        for name in ('result.json','before.json','after.json','after-transfer.json'):
            try:
                observations[name]=read(requirement(location,name,pins))
            except (OSError,KeyError,ValueError) as error:
                observations[name]={'error':str(error)}
        try:
            arch=requirement(location,'evidence.tar.gz',pins)
            evidence=archive(arch,ceiling=8*1024*1024)
            actor=decode(evidence['actor.json'])
            observations['actor_error']=actor['error']
            observations['slots']=[]
            for item in actor['slots']:
                sample={key:item.get(key) for key in (
                    'number','ok','error','timed_out','returncode','intended_host_ns','start_host_ns',
                    'exit_host_ns','cleanup_finished_host_ns','finished_host_ns')}
                if item.get('child'):
                    sample['live_runtime_cpus']=[item['child'][name]['cpu']
                        for name in ('first_runtime','last_runtime') if item['child'][name] is not None]
                if f"slot-{item['number']}.log" in evidence:
                    output=evidence[f"slot-{item['number']}.log"]
                    sample['raw_log_matches']=[line.decode(errors='replace') for line in output.splitlines()
                        if line.startswith(VERSION) or b'started control server on port 47' in line]
                observations['slots'].append(sample)
        except (OSError,KeyError,ValueError,TypeError,tarfile.TarError) as error:
            observations['archive_error']=str(error)
        details[role]=observations
    return details


def cell_check(row,directory,plan,manifest_item,manifest,deployment,software,prims):
    path = directory / plan['stage'] / 'cells'/row['case']
    pins = manifest['files']
    result_path = requirement(path,'result.json',pins)
    check(manifest_item['path'] == str(result_path.relative_to(RAW))
          and hash_file(result_path) == manifest_item['sha256'], 'cell identity differs')
    result = read(result_path)
    intent = read(requirement(path,'intent.json',pins))
    check(result['row'] == row and all(intent[key] == value for key,value in row.items())
          and intent['plan_sha256'] == manifest['plan_sha256'] and result['intent_ns'] == intent['started_ns']
          and in_order(manifest['started_ns'],intent['started_ns'],result['finished_ns'],manifest['finished_ns']),
          'cell intent/order/provenance differs')
    entry = dict(row=row,started_ns=intent['started_ns'],finished_ns=result['finished_ns'],
                 acquisition_error=result['error'],acquisition_complete=manifest_item['complete'])
    if result['error'] is not None:
        entry['error'] = 'recorded acquisition failure: '+str(result['error'])
        entry['role_failures']=role_failures(path,row,pins)
        return entry
    scheduler = scheduler_proof(path,row,deployment,pins)
    entry['scheduler'] = scheduler
    if row['role'] == 'dedicated':
        guest = worker_source(row,scheduler,pins,prims)
        entry.update(worker=guest['public'],gate=manifest_item['complete'],
                     operational_gate=manifest_item['complete'])
        return entry
    cache = cache_record(row,scheduler,plan,pins,software,prims)
    entry.update(cache=cache['public'],gate=cache['public']['gate'] and manifest_item['complete'],
                 operational_gate=manifest_item['complete'])
    if row['role'] == 'alone':
        return entry
    guest = worker_source(row,scheduler,pins,prims)
    work = guest['public']
    window = cache['public']['window_ns']
    first,last = work['first_verified_ns'],work['last_verified_ns']
    check(window[0]<work['host_start_ns']<=first<last<=work['host_end_ns']<window[1],
          'worker not fully inside conservative GET window')
    entry['worker'] = work
    entry['overlap_foreground'] = foreground_samples(cache['samples'],cache['pid'],row['mode'],[first,last])
    entry['protected'] = protected(row,cache,guest,prims)
    role = row['role']
    try:
        trial = actor_role(path/role,row,role,deployment,scheduler,guest,[first,last],pins,software)
        entry[role] = {key:value for key,value in trial.items() if key!='raw'}
        if role == 'pulse':
            sentinel = actor_role(path/'sentinel',row,'sentinel',deployment,scheduler,guest,
                                  [cache['public']['outer_window_ns'][1],cache['span'][1]],
                                  pins,software,predecessor=trial)
            entry['sentinel'] = {key:value for key,value in sentinel.items() if key!='raw'}
            all_events = trial['events']+sentinel['events']
            check(len({(v['child_pid'],v['child_start_ticks']) for v in all_events})==len(all_events),
                  'a repeated child identity is not a fresh admission')
    except (OSError,ValueError,KeyError,ArithmeticError,TypeError,IndexError,tarfile.TarError) as error:
        entry.update(gate=False,operational_gate=False,error=f'{type(error).__name__}: {error}',
                     role_failures=role_failures(path,row,pins))
        return entry
    entry['gate'] = entry['gate'] and entry['protected']['gate']
    return entry


def ci(values):
    candidates = sorted(mean(sample) for sample in product(values,repeat=len(values)))
    return [candidates[math.ceil(q*len(candidates))-1] for q in (.025,.975)]


def report_effect(cells):
    blocks = []
    stressed,quiet,interaction,response = [],[],[],[]
    for block in range(1,6):
        group = [item for item in cells if item['row']['block']==block]
        by_role = {(item['row']['mode'],item['row']['role']):item for item in group}
        item = dict(block=block,qualifies=len(group)==7 and all(r.get('gate',False) for r in group))
        try:
            reference = by_role[('hw50','dedicated')]['worker']['mib_per_s']
            pairs,pulse_ms = {},{}
            for condition in ('quiet','pulse'):
                pairs[condition] = [by_role[(mode,condition)]['worker']['mib_per_s'] for mode in MODE]
            for mode in MODE:
                pulse_ms[mode] = [slot['response_ms'] for slot in by_role[(mode,'pulse')]['pulse']['events']]
            dq,dt = ((v[1]-v[0])/reference for v in (pairs['quiet'],pairs['pulse']))
            item.update(dedicated_mib_s=reference,quiet_mib_s=pairs['quiet'],pulse_mib_s=pairs['pulse'],
                        quiet_patch_minus_stock=dq,stressed_patch_minus_stock=dt,interaction=dt-dq,
                        slot_response_ms=pulse_ms,median_response_difference_ms=
                            median(pulse_ms['shared'])-median(pulse_ms['hw50']))
            if item['qualifies']:
                quiet.append(dq)
                stressed.append(dt)
                interaction.append(dt-dq)
                response.append(item['median_response_difference_ms'])
        except (KeyError,ZeroDivisionError):
            item['qualifies'] = False
        blocks.append(item)
    result = dict(blocks=blocks,all_five_qualify=len(stressed)==5,promote=False)
    if result['all_five_qualify']:
        low,high = ci(stressed)
        result.update(mean_stressed_advantage=mean(stressed),paired_pct95=[low,high],
                      mean_quiet_advantage=mean(quiet),mean_interaction=mean(interaction),
                      mean_block_median_response_diff_ms=mean(response),promote=mean(stressed)>=.10 and low>0)
    return result


def held_admission(directory, sha, manifest):
    pilot_path = directory/'pilot-manifest.json'
    admission_path = directory/'pilot-admission.json'
    pilot = read(pilot_path)
    admission = read(admission_path)
    check(admission['schema']==1 and admission['passed'] is True and pilot['complete'] is True
          and admission['pilot_manifest_sha256']==hash_file(pilot_path)
          and admission['pilot_plan_sha256']==hash_file(directory/'pilot-plan.json')==pilot['plan_sha256']
          and admission['held_plan_sha256']==sha and manifest['admission_sha256']==hash_file(admission_path)
          and pilot['finished_ns']<admission['admitted_ns']<=manifest['started_ns'],
          'held lacks prior hash-sealed passing pilot')
    return dict(admitted_ns=admission['admitted_ns'],admission_sha256=hash_file(admission_path),
                pilot_plan_sha256=admission['pilot_plan_sha256'],pilot_manifest_sha256=admission['pilot_manifest_sha256'])


def order_check(cells):
    result = []
    previous_intent,previous_window_end,previous_client_end = 0,0,0
    for r in cells:
        name = r['row']['case']
        if 'started_ns' not in r:
            continue
        if r['started_ns']<=previous_intent:
            result.append('reordered case intent '+name)
        previous_intent = r['started_ns']
        if 'cache' in r:
            cache = r['cache']
            span = cache['outer_window_ns']
            current = cache['client']
            if current['start_wall_ns']<=previous_client_end:
                result.append('client process windows overlap/reorder at '+name)
            previous_client_end = current['end_wall_ns']
        elif 'worker' in r:
            span = [r['worker']['host_start_ns'],r['worker']['host_end_ns']]
        else:
            continue
        if span[0]<=previous_window_end:
            result.append('server case windows overlap/reorder at '+name)
        previous_window_end = span[1]
    return result


def replay(directory, stage, sha):
    plan,deployment,software = read_stage(directory,stage,sha)
    manifest,digest,failures = manifest_check(directory,stage,plan,sha)
    result = dict(schema=1,stage=stage,stamp=plan['stamp'],plan_sha256=sha,
                  deployment_sha256=plan['deployment_sha256'],manifest_sha256=digest,
                  reducer_sha256=hash_file(Path(__file__).resolve()),
                  manifest_error=manifest['error'],integrity_errors=failures,cells=[],passed=False)
    if stage=='held':
        result['admission'] = held_admission(directory,sha,manifest)
    else:
        check(manifest['admission_sha256'] is None,'pilot carries an admission witness')
    pr = primitives()
    caps_from_schedule(pr,plan,directory)
    found = {item['case']:item for item in manifest['outcomes']}
    for row in plan['rows']:
        if row['case'] not in found:
            result['cells'].append(dict(row=row,error='missing acquisition cell',gate=False))
            continue
        try:
            audited = cell_check(row,directory,plan,found[row['case']],manifest,deployment,software,pr)
            result['cells'].append(audited)
        except (OSError,ValueError,KeyError,ArithmeticError,TypeError,IndexError,tarfile.TarError) as error:
            result['cells'].append(dict(row=row,error=f'{type(error).__name__}: {error}',gate=False))
    failures.extend(order_check(result['cells']))
    complete = not failures and manifest['complete'] is True and len(found)==len(plan['rows'])
    result['operational_gates_passed'] = bool(complete and all(v.get('operational_gate') for v in result['cells']))
    result['slo_gates_passed'] = bool(complete and all(v.get('gate') for v in result['cells']))
    result['passed'] = result['operational_gates_passed'] if stage=='pilot' else result['slo_gates_passed']
    if stage=='held':
        result['effect'] = report_effect(result['cells'])
        result['deployment_claim'] = result['passed'] and result['effect']['promote']
    return result


def main(argv=None):
    parse = argparse.ArgumentParser(description=__doc__)
    parse.add_argument('directory',type=Path)
    parse.add_argument('stage',choices=['pilot','held'])
    parse.add_argument('--plan-sha256',required=True)
    parse.add_argument('--output',type=Path,required=True)
    a = parse.parse_args(argv)
    check(re.fullmatch(r'[a-f0-9]{64}',a.plan_sha256),'expect exact plan SHA-256')
    check(not a.output.exists(),'preserve the previous replay')
    try:
        outcome = replay(a.directory.resolve(),a.stage,a.plan_sha256)
    except (OSError,ValueError,KeyError,ArithmeticError,TypeError,IndexError,tarfile.TarError) as error:
        outcome = dict(schema=1,stage=a.stage,plan_sha256=a.plan_sha256,passed=False,
                       error=f'{type(error).__name__}: {error}')
    with a.output.open('x') as stream:
        json.dump(outcome,stream,sort_keys=True,indent=2,allow_nan=False)
        stream.write('\n')
    print(json.dumps(dict(stage=a.stage,passed=outcome['passed'],output=str(a.output),
                         output_sha256=hash_file(a.output.resolve()),error=outcome.get('error'),
                         integrity_errors=outcome.get('integrity_errors'),
                         cell_failures={item['row']['case']:item.get('error','service/protected gate')
                             for item in outcome.get('cells',[]) if not item.get('gate')},
                         operational_gates_passed=outcome.get('operational_gates_passed'),
                         slo_gates_passed=outcome.get('slo_gates_passed'),
                         deployment_claim=outcome.get('deployment_claim')),sort_keys=True))
    return 0 if outcome['passed'] else 1


if __name__=='__main__':
    raise SystemExit(main())
