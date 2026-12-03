"""Offline fixtures for the absolute experiment. All measurements are synthetic."""

import csv
from copy import deepcopy
from functools import lru_cache
import io
import json
from pathlib import Path
import re
import sys
import tarfile
import tempfile
from unittest import mock

sys.dont_write_bytecode = True
import absolute_release as experiment


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    experiment.publish_json(path, value)


def revise(path, value):
    path.write_text(json.dumps(value) + '\n')


def reject(message, action, *args):
    try:
        action(*args)
    except (ValueError, OSError, RuntimeError) as exc:
        assert message in str(exc), exc
    else:
        raise AssertionError(f'expected rejection: {message}')


def profile(w, mode):
    digest = w.STOCK if mode == 'stockmask' else '1' * 64
    relative = f'followup/shared-control/{digest}/iokerneld'
    argv = [str(w.ROOT/relative), 'ias', 'nobw', 'noht', 'noidlefastwake',
            'numanode', '-1', '2,3,4' if mode == 'stockmask' else '3,4',
            'nicpci', '0000:41:00.0']
    overlay = mode+'-software.json'
    pins = {name: '2' * 64 for name in (
        f'start_{mode}.py', f'record_{mode}.py', f'host_{mode}.py',
        f'guest_file_{mode}_1.py', f'foreground-{mode}.config', overlay)}
    return dict(mode=mode, digest=digest, relative=relative, argv=argv, pins=pins,
                effective_cpus=[3, 4], app_cpus=[4], base_mode='hw50', base_wake='hw', be_delay=1)


def workload(w, start, units=22400, *, guest=False, live_pct=98):
    """Produce integer work and OS accounting with a common eight-second interval."""
    step = w.NS // 20
    samples = tuple((start+i*step, i*step*live_pct//100) for i in range(1, 160))
    stamp = 1 if guest else start+step
    rows = tuple((stamp+i*step, i*step*98//100, i*units//160,
                  (i*units//160)*65536, (i*units//160)*8192) for i in range(161))
    end = start+81*w.NS//10
    return w.Work(start, end, samples[0][0], samples[-1][0], rows, samples, not guest)


def check_work(w, root):
    start = 30*w.NS
    native = workload(w, start)
    guest = workload(w, start, guest=True)
    slow_cpu = workload(w, start, guest=True, live_pct=40)
    proof = w.joint_progress(guest, native, (start-w.NS, native.end+w.NS))
    assert all(half['simultaneous_cpu_lower_ns'] > 0 for half in proof['halves'])
    no_cpu = workload(w, start, guest=True, live_pct=0)
    reject('no sustained', w.joint_progress, no_cpu, native, (start-w.NS, native.end+w.NS))
    slow_host = workload(w, start, live_pct=40)
    reject('no positive simultaneous CPU', w.joint_progress, slow_cpu, slow_host,
           (start-w.NS, native.end+w.NS))
    late_cpu = tuple((t, cpu if t <= start+4*w.NS else 4*w.NS*98//100)
                     for t, cpu in guest.samples)
    late = w.Work(guest.start, guest.end, guest.ready, guest.last_live,
                  guest.rows, late_cpu, False)
    reject('no sustained', w.joint_progress, late, native, (start-w.NS, native.end+w.NS))
    reject('outside', w.joint_progress, slow_cpu, native, (start, native.end+w.NS))
    rec = dict(host_start_ns=start, host_end_ns=native.end, host_span_ns=native.end-start,
               seconds=w.SECONDS, first_verified_ns=native.ready, last_verified_ns=native.last_live)
    data = (w.CSV_HEADER+'\n'+''.join(','.join(map(str, r))+'\n' for r in native.rows)).encode()
    log = data+f'verified_compress version=1 zlibVersion=1.3 completed_units={native.units}\n'.encode()
    # Use the actual summary syntax and byte/time parser from the pinned supervisor.
    assert w.SUMMARY.fullmatch(log.splitlines()[-1])
    rec.update(output=dict(sha256=w.sha(data), size=len(data)),
               guest_log=dict(sha256=w.sha(log), size=len(log)),
               work=dict(w.parse_work(data, w.SECONDS, rec['host_span_ns']), zlib_version='1.3'))
    assert w.validate_work(rec, data, log, guest=False, samples=native.samples) == native
    reject('hash/size', lambda: w.validate_work(rec, data+b'0', log, guest=False,
                                                samples=native.samples))
    assert w.rate_floor(native, workload(w, start, native.units*95//100))
    assert not w.rate_floor(native, workload(w, start, native.units*95//100-1))
    check_native_receipt(w, root/'host', native, rec, data, log)


def check_native_receipt(w, directory, native, rec, data, log):
    spec = profile(w, 'twocore')
    script_bytes = w.native_derivative((experiment.HERE/'native_control.py').read_bytes(), 'twocore', spec)
    script_sha = w.sha(script_bytes)
    script = f'witness_twocore_{script_sha[:16]}.py'
    name = experiment.names('twocore', 5)['host']
    path = '/system.slice/junction-physical-dec02-extra-329924.service'
    group = dict(path=path, controller_path=path, inode=7, configured='3-4', effective='3-4')
    worker_group = dict(path='/', controller_path='/', inode=1, configured='', effective='0-4')
    scheduler = dict(pid=10, ticks=20, boot=w.BOOT, argv=spec['argv'], exe=dict(sha256=spec['digest']),
                     cmdline_sha256=w.cmdline_sha(spec['argv']), cgroup=group, siblings={
                         '2': '2,16', '3': '3,17', '4': '4,18'},
                     tasks={str(pid): dict(ticks=pid+10, policy=0, cpu=3, cpus=[3], cgroup='0::'+path)
                            for pid in (10, 11)},
                     systemd=dict(MainPID='10', ControlGroup=path, AllowedCPUs='3-4',
                                  InvocationID='1'*32, ExecMainStartTimestampMonotonic='1234'))
    samples = [dict(host_ns=t, cpu=2, affinity=[2], policy=0, pid=42, ticks=21, tasks=[42],
                    uid=[1001]*4, gid=[1001]*4, groups=[], caps=dict(CapInh=0, CapPrm=0, CapEff=0, CapAmb=0),
                    cgroup=worker_group, scheduler_cgroup=group, schedstat=f'{cpu} 0 1')
               for t, cpu in native.samples]
    receipt = dict(rec, name=name, mode='twocore', ok=True, exit=0, boot=w.BOOT,
                   supervisor_sha256=script_sha, argv=[w.IMAGE, str(w.SECONDS), '-'], samples=samples,
                   scheduler=scheduler, after_scheduler=scheduler, cache=None, after_cache=None,
                   start_ticks=21, worker_sha256=w.ELF, zlib_sha256=w.ZLIB,
                   mapped=dict(elf=dict(sha256=w.ELF), zlib=dict(sha256=w.ZLIB)),
                   start_wall_ns=w.LAUNCH_NS-20*w.NS, end_wall_ns=w.LAUNCH_NS-11*w.NS)
    write(directory/'argv.json', w.native_argv(script, name, scheduler))
    write(directory/'transport.json', dict(exit=0, remote_directory=True))

    def archive_receipt():
        with tarfile.open(directory/'host.tar.gz', 'w:gz') as archive:
            for filename, content in (('receipt.json', json.dumps(receipt).encode()),
                                      ('work.csv', data), ('worker.log', log)):
                item = tarfile.TarInfo('./'+filename)
                item.size = len(content)
                archive.addfile(item, io.BytesIO(content))

    archive_receipt()
    assert w.native_evidence(directory, name, spec, script, script_sha)[0] == native
    reject('native worker run', w.native_evidence, directory, 'jf-wit-twocore-b3-host',
           spec, script, script_sha)
    samples[0]['cgroup'] = group
    archive_receipt()
    reject('CPU-2 identity', w.native_evidence, directory, name, spec, script, script_sha)


def calibration_fixture(e, runtime):
    w = e.witness
    study = e.load('two_study')
    folder = study.FOLDER
    base = w.LAUNCH_NS-100000*w.NS
    modes = ['hw50', 'twocore', 'stockmask']
    overlays = {}
    for mode in experiment.MODES:
        p = profile(w, mode)
        name = mode+'-software.json'
        overlays[mode] = name
        primary = {w.RUNTIME: runtime, str(w.ROOT/'baseline/lib/caladan/iokerneld'): w.STOCK}
        body = json.dumps(dict(primary, **{p['argv'][0]: p['digest']}), indent=2)+'\n'
        p['pins'][name] = w.sha(body.encode())
        path = folder/(mode+'-profile.json')
        write(path, p)
        write(folder/(mode+'-admission.json'), dict(mode=mode, profile_sha=experiment.digest(path),
                                                  passed=True, started_ns=base-2, finished_ns=base-1))
    # configs.MODES is resolved when it loads. Register the two fixture profiles.
    e.load('configs').MODES.update({m: (m, 50) for m in experiment.MODES})
    contract = study.contract('cal', modes)
    write(folder/'cal-plan.json', dict(contract=contract, sealed_ns=base))
    cal_sha = experiment.digest(folder/'cal-plan.json')
    cells, csv_rows, gates, work, origins = [], [], {}, {}, {}
    cursor = base
    for b, (seed, order) in enumerate(zip(contract['seeds'], contract['order'], strict=True), 1):
        for mode in order:
            epoch = f'jf-twocal-b{b}-{mode}'
            block_rows = []
            for co in (b % 2 == 0, b % 2 == 1):
                name = epoch+('-co' if co else '-alone')
                row = dict(case=name, epoch=epoch, co=co, stage='cal', block=b, mode=mode,
                           treatment=mode, rate=w.RATE, seed=seed, ded=epoch+'-ded', be_delay=1,
                           output='file', plan_sha256=cal_sha)
                block_rows.append(row)
                gates[name] = (mode, b, co) != ('hw50', 2, True)
                if (mode, co) == ('hw50', True):
                    span_start = b*30*w.NS
                    origins[name] = span_start-w.NS
                    rank = (21000, 22000, 21500)[b-1]
                    ref = workload(w, span_start, rank, guest=True)
                    work[name] = (ref, (b, 100+b), (b+100, 200+b))
                    archive = e.raw/'ias/guests'/name
                    capacity = e.raw/'capacity'/name
                    service = e.raw/'services'/epoch
                    for root, files in ((archive, w.GUEST_FILES), (capacity, w.CACHE_FILES),
                                        (service, w.SERVICE_FILES)):
                        for filename in files:
                            write(root/filename, {'synthetic': filename})
                    revise(capacity/'analysis.json', dict(common_server_window_ns=[span_start-w.NS,
                                                                                   ref.end+w.NS]))
                    revise(service/'verified-server.json', dict(phase=dict(iokernel=dict(pid=b,
                                                                                        sha256=w.STOCK))))
                    mib = ref.mib_s
                else:
                    mib = 0.0
                csv_rows.append(dict(row, worker_mib_s=mib,
                                     subset_first_p99_us=80 if gates[name] else 200.525))
            write(folder/(epoch+'.json'), dict(started=cursor+1, finished=cursor+2,
                                               plan_sha=cal_sha, rows=block_rows))
            cursor += 2
            cells.extend(block_rows)
    write(folder/'cal-cells.json', cells)
    with (folder/'cal-cells.csv').open('x', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(csv_rows[0]))
        writer.writeheader()
        writer.writerows(csv_rows)
    write(folder/'cal-decision.json', dict(stage='cal', requires_independent_cpu2_witness=True,
                                          qualifying_modes={m: False for m in experiment.MODES},
                                          gates=gates))
    return overlays, work, origins, cursor


def seal_fixture(e, run_dir, overlays, cursor):
    w = e.witness
    plan, scripts = experiment.prospective(e, overlays)
    deployed = {}
    for mode, spec in plan['deployments'].items():
        folder = run_dir/mode
        folder.mkdir(parents=True)
        native = scripts[mode].decode()
        compile(native, spec['native_script'], 'exec')
        rule = next(line for line in native.splitlines() if 'jf-absolute-' in line)
        assert "r'-b[1-5]-(host|co)'" in rule and "MODE=" + repr(mode) in native
        assert "BASE/'absolute-release'/a.name" in native and 'os.SCHED_OTHER' in native
        assert 'host_phase(\'junction\',primary)' not in native
        scanner = e.load('stack_period').SCAN
        assert re.search(r'witness_\(\?:twocore\|stockmask\)', scanner)
        (folder/spec['native_script']).write_bytes(scripts[mode])
        primary = w.read_json(e.raw/'server-software.json')
        overlay = overlays[mode]
        write(folder/'software.json', primary)
        write(folder/overlay, dict(primary, **{spec['scheduler']['argv'][0]: spec['scheduler']['digest']}))
        deployed[mode] = dict(spec['scheduler']['pins'], **{
            'software.json': experiment.digest(folder/'software.json'),
            'ias-software.json': '2'*64, 'host_service.py': w.HOST_SHA, 'guest_worker.py': w.SUPERVISOR})
    plan.update(sealed_ns=cursor+1, deployed_files=deployed)
    write(run_dir/'plan.json', plan)
    plan_hash = experiment.digest(run_dir/'plan.json')
    for mode in experiment.MODES:
        write(run_dir/mode/'plan.json', dict(plan['deployments'][mode], deployment=deployed[mode],
                                           plan_authority=plan['plan_authority'], campaign_sha256=plan_hash))
    return plan_hash, plan


def case_fixture(e, run_dir, plan, plan_hash):
    """Use synthetic proof-leaf receipts to exercise real custody and aggregate replay."""
    w = e.witness
    processed = {}
    cursor = plan['sealed_ns']
    for ordinal, arm in enumerate(plan['acquisition_order'], 1):
        b, mode = arm['block'], arm['mode']
        case = arm['cases']['epoch']
        folder = run_dir/mode/f'b{b}'
        base = ordinal*1000*w.NS
        start, close = cursor+1, cursor+20
        write(folder/'attempt.json', experiment.attempt_scope(arm, plan_hash, start))
        timeline, spans, clocks = [], {}, {}
        for i, role in enumerate(arm['roles']):
            left = base + (10*i+1)*w.NS
            right = left+8*w.NS
            spans[role] = [left, right]
            timeline.append(dict(role=role, start_ns=start+3*i+1, end_ns=start+3*i+2))
            if role in ('co', 'alone'):
                clocks[role] = dict(server_outer_ns=[left-1, right+1],
                                    origin_ns=left+100, end_ns=right+100)
        write(folder/'timeline.json', timeline)
        spec = plan['deployments'][mode]['scheduler']
        unit = 'junction-physical-dec02-extra-329924.service'
        state = dict(argv=['systemd-run', '--unit', unit, '-p', 'AllowedCPUs=3,4',
                           'taskset', '-c', '3', *spec['argv']])
        write(folder/'startup.json', dict(state=state))
        write(folder/'teardown.json', {})
        invoc = f'{ordinal:032x}'
        pid = 100+ordinal
        if mode == 'stockmask':
            line = dict(MESSAGE='control: failed to pin control thread to core 2',
                        _BOOT_ID=w.BOOT.replace('-', ''), _SYSTEMD_UNIT=unit, _PID=str(pid),
                        _SYSTEMD_INVOCATION_ID=invoc, _EXE=spec['argv'][0],
                        __MONOTONIC_TIMESTAMP=str((base+1000)//1000))
            write(folder/'stock-affinity.json',
                  dict(command=experiment.affinity_command(w.BOOT, unit, pid), rows=[line], startup_log=None))
        pair = arm['cases']
        roots = [(e.raw/'capacity'/pair[role], w.CACHE_FILES) for role in ('alone', 'co')]
        roots += [(e.raw/'ias/guests'/pair[role], w.GUEST_FILES) for role in ('guest', 'co')]
        roots += [(folder/'native'/pair[role], w.HOST_FILES) for role in ('host', 'co')]
        roots.append((e.raw/'services'/case, w.SERVICE_FILES))
        for root, files in roots:
            for filename in files:
                write(root/filename, {'synthetic': filename})
        write(folder/'closure.json', dict(plan_sha256=experiment.digest(folder.parent/'plan.json'),
                                          closed_ns=close,
                                          files=w.evidence_hashes(e.raw, folder, pair)))
        write(folder/'outcome.json', dict(status='acquired', end_ns=close+1,
                                         attempt_sha256=experiment.digest(folder/'attempt.json'),
                                         closure_sha256=experiment.digest(folder/'closure.json')))
        full = dict(per_service_rps=4000, min_achieved_pct=100, first_p99_us=85.0,
                    all_p99_us=90.0, failed=0, gate=True)
        status = dict(passed=True, failed_gates=[], server_intervals=spans,
                      scheduler=dict(pid=pid, start_ticks=pid+100), scheduler_invocation=invoc,
                      scheduler_server_start_ns=base, siblings={'2': '2,16', '3': '3,17', '4': '4,18'},
                      cache=dict(acquisition_clock=clocks, arms={
                          role: dict(full=full.copy(), pacing={}) for role in ('co', 'alone')}),
                      guest=dict(co_mib_s=164.0, dedicated_mib_s=170.0),
                      host=dict(co_mib_s=170.0, dedicated_mib_s=175.0))
        processed[folder] = status
        cursor = close+1
    return processed


def check_campaign(e, tmp):
    w = e.witness
    runtime = 'a' * 64
    write(e.raw/'server-software.json',
          {w.RUNTIME: runtime, str(w.ROOT/'baseline/lib/caladan/iokerneld'): w.STOCK})
    write(e.raw/'client-software.json', {'/client/mc_coordinated': 'b' * 64})
    overlays, work, origins, closed = calibration_fixture(e, runtime)
    cal_path = e.load('two_study').FOLDER/'cal-decision.json'
    real_block = w.replay_block

    def replay_verified_leaves(raw, directory, plan, block, cursor, digest):
        roles = w.ordered_roles(block)
        pair = experiment.names(plan['mode'], block)
        closure = w.read_json(directory/'closure.json')
        if closure['files'] != w.evidence_hashes(raw, directory, pair):
            return real_block(raw, directory, plan, block, cursor, digest)
        end = w.ordered_timeline(w.read_json(directory/'timeline.json'), roles, cursor)
        return deepcopy(statuses[directory]), end

    def receipt(path, seed):
        return dict(schedule_sha256=w.schedule_hash(seed), origin_ns=origins[path.name])

    custody = e.load('held_custody')
    original_cal_sha = experiment.CAL_SHA
    reject('calibration decision SHA-256 changed', experiment.calibration, e)
    assert experiment.CAL_SHA == original_cal_sha
    peak = max(ref.mib_s for ref, _, _ in work.values())
    with (mock.patch.object(experiment, 'CAL_SHA', experiment.digest(cal_path)),
          mock.patch.object(experiment, 'HISTORICAL_PEAK_MIB_S', peak),
          mock.patch.object(w, 'guest_evidence', side_effect=lambda path, name, *a, **k: work[name]),
          mock.patch.object(e.load('worker_profiles'), 'verify_config'),
          mock.patch.object(e.load('study'), 'audit'),
          mock.patch.object(custody, '_check_receipts', side_effect=receipt),
          mock.patch.object(custody, '_check_raw',
                            side_effect=lambda p, origin, sha: dict(rows=96000, max_completion_ns=origin+1)),
          mock.patch.object(w, 'replay_block', side_effect=replay_verified_leaves)):
        run_dir = e.raw/'absolute'
        pin, plan = seal_fixture(e, run_dir, overlays, closed)
        statuses = case_fixture(e, run_dir, plan, pin)
        authority = plan['plan_authority']
        assert len(authority['stock_co']) == 3
        assert not authority['stock_co'][1]['cache_passed']
        assert experiment.peak_reference(authority) == experiment.work_rate(authority['stock_co'][1])
        assert experiment.guest_passes(authority, workload(w, w.NS, 20900))
        assert not experiment.guest_passes(authority, workload(w, w.NS, 20899))
        assert [arm['seed'] for arm in plan['acquisition_order']] == [s for s in experiment.SEEDS for _ in range(2)]
        result = experiment.replay(e, run_dir, pin)
        assert result['qualifying_modes'] == {m: True for m in experiment.MODES}, result['blocks']
        assert result['relative_decision'] == {m: False for m in experiment.MODES}
        assert len(result['paired_differences']) == 5
        reject('external plan', experiment.replay, e, run_dir, '0'*64)
        reject('external plan', experiment.replay, e, run_dir)
        first = run_dir/'stockmask/b1'
        last = run_dir/'twocore/b5'
        statuses[first]['passed'] = False
        statuses[first]['failed_gates'] = ['absolute guest floor']
        result = experiment.replay(e, run_dir, pin)
        assert result['qualifying_modes'] == {'stockmask': False, 'twocore': True}
        assert result['blocks'][0]['failed_gates'] == ['absolute guest floor']
        statuses[first]['passed'] = True
        bad_affinity = deepcopy(statuses[first])
        bad_affinity['scheduler_invocation'] = 'f'*32
        reject('this scheduler', experiment.affinity_rejection, w, first, bad_affinity,
               plan['deployments']['stockmask']['scheduler'])
        affinity_path=first/'stock-affinity.json'
        saved_affinity=affinity_path.read_bytes()
        bad=w.read_json(affinity_path)
        old='scheduler-123.log'
        bad.update(rows=[],before=dict(boot=w.BOOT,host_ns=1,parent=str(w.ROOT/'evidence'),names=[old]),
                   startup_log=dict(path=str(w.ROOT/'evidence'/old)))
        affinity_path.write_text(json.dumps(bad))
        reject('not newly created',experiment.affinity_rejection,w,first,statuses[first],
               plan['deployments']['stockmask']['scheduler'])
        affinity_path.write_bytes(saved_affinity)
        # Shift only the physical evidence. The controller timestamps are still in order.
        previous = statuses[last]['scheduler_server_start_ns']
        statuses[last]['scheduler_server_start_ns'] = statuses[first]['scheduler_server_start_ns']
        result = experiment.replay(e, run_dir, pin)
        assert not result['passed'] and 'scheduler startup' in result['blocks'][-1]['error']
        statuses[last]['scheduler_server_start_ns'] = previous
        last.rename(tmp/'hidden-arm')
        result = experiment.replay(e, run_dir, pin)
        assert not result['passed'] and len(result['blocks']) == 10 and 'error' in result['blocks'][-1]
        (tmp/'hidden-arm').rename(last)
        sample = first/'native'/plan['acquisition_order'][0]['cases']['host']/'host.tar.gz'
        good = sample.read_bytes()
        sample.write_bytes(b'tampered')
        result = experiment.replay(e, run_dir, pin)
        assert not result['passed'] and 'changed block evidence' in result['blocks'][0]['error']
        sample.write_bytes(good)
        ref = authority['stock_co'][1]['case']
        archive = e.raw/'ias/guests'/ref/'evidence.tar.gz'
        good = archive.read_bytes()
        archive.write_bytes(b'stale negative reference')
        reject('calibration references', experiment.replay, e, run_dir, pin)
        archive.write_bytes(good)
        # One incomplete arm is preserved and never returned as pending.
        outcome = last/'outcome.json'
        original = outcome.read_bytes()
        closure = last/'closure.json'
        saved_closure = closure.read_bytes()
        outcome.unlink()
        closure.unlink()
        with mock.patch.object(experiment.time, 'time_ns', return_value=w.LAUNCH_NS-1):
            pending, _ = experiment.resume_cursor(e, run_dir, plan)
            assert pending == [] and w.read_json(outcome)['status'] == 'interrupted'
            before = outcome.read_bytes()
            pending, _ = experiment.resume_cursor(e, run_dir, plan)
            assert pending == [] and before == outcome.read_bytes()
            reject('File exists', experiment.publish_json, outcome, {'lost': 'receipt'})
            closure.write_bytes(saved_closure)
            outcome.unlink()
            pending, _ = experiment.resume_cursor(e, run_dir, plan)
            assert pending == [] and w.read_json(outcome)['status'] == 'acquired'
        outcome.unlink()
        with mock.patch.object(experiment.time,'time_ns',return_value=w.STOP_NS+100):
            result=experiment.replay(e,run_dir,pin)
            assert result['passed'] and not outcome.exists() and closure.read_bytes()==saved_closure
        outcome.write_bytes(original)


def check_raw_cache(e):
    """Run the actual client custody, counter, overlap and intended-time checks."""
    w = e.witness
    pair = experiment.names('stockmask', 1)
    service = e.raw/'services'/pair['epoch']
    spec = profile(w, 'stockmask')
    study = e.load('study')
    analysis = e.load('capacity_analysis')
    runtime = w.read_json(e.raw/'server-software.json')[w.RUNTIME]
    elf_path = str(w.ROOT/'followup/service-bin/usr/bin/memcached')
    revise(e.raw/'server-software.json', {w.RUNTIME: runtime, elf_path: 'e'*64})
    write(service/'verified-server.json', dict(pid=42, port=44141, runtime_sha256=runtime, server_elf_sha256='e'*64))
    write(service/'controller-end.json', dict(exit=0, ready=True, issues={}))
    launch = dict(scheduler_argv=spec['argv'], config_text='runtime_qdelay_us 50\n',
                  argv=['junction_run', '/foreground-stockmask.config'])
    with tarfile.open(service/'host.tar.gz', 'w:gz') as archive:
        data = json.dumps(launch).encode()
        item = tarfile.TarInfo('./launch.json')
        item.size = len(data)
        archive.addfile(item, io.BytesIO(data))
    origins = {}
    for i, role in enumerate(('alone', 'co'), 1):
        case = e.raw/'capacity'/pair[role]
        case.mkdir(parents=True)
        origin = i*100*w.NS
        origins[role] = origin
        tsv, raw = case/'0.tsv', case/'0.csv'
        seed = experiment.SEEDS[0]
        e.load('capacity_trial').schedule(tsv, w.RATE, w.SERVICE_SECONDS, 0, 1, 'sync', seed)
        with tsv.open() as schedule, raw.open('x') as output:
            output.write(schedule.readline().strip().replace('\t', ',')+
                         ',intended_ns,release_ns,write_ns,completion_ns,status\n')
            for line in schedule:
                offset = int(line.split('\t')[5])
                t = origin+offset
                # A 100-burst excursion in co falls below the full p99 cut but
                # fails the protected first-position p99 during both workers.
                latency = 201000 if role == 'co' and 10*w.NS <= offset < 102*w.NS//10 else 90000
                output.write(line.strip().replace('\t', ',')+f',{t},{t+1000},{t+2000},{t+latency},ok\n')
        sha = experiment.digest(tsv)
        items = [dict(cpu=8, port=44141, schedule=f'/schedules/{sha}.tsv', schedule_sha256=sha)]
        write(case/'group.json', dict(items=items))
        write(case/'group-result.json', dict(boot=e.load('remote_trial').client['boot'], reason='completed',
                                             signal=None, error=None, started_children=1, exits=[0],
                                             origin_ns=origin, start_wall_ns=w.LAUNCH_NS-100*w.NS+i,
                                             end_wall_ns=w.LAUNCH_NS-50*w.NS+i, items=items, sha256='b'*64))
        write(case/'digests.json', {'0.tsv': sha, '0.csv': experiment.digest(raw)})
        def packet(t):
            return [dict(mac_before=t, mac_after=t, remote=t)]
        clock = {phase: {host: packet(t) for host in ('client', 'server')}
                 for phase, t in (('before', origin-w.NS), ('after', origin+26*w.NS))}
        write(case/'trial.json', dict(role='isolated', rate=4000, seed=seed, phase='sync', client_exit=0,
                                     services=[dict(port=44141, raw='0.csv', schedule='0.tsv')],
                                     compressor=None, clock=clock))
        write(case/'provenance.json', dict(client='client_group.py', services=[
            dict(pid=42, port=44141, epoch=str(service.relative_to(e.raw)),
                 receipt_sha256=experiment.digest(service/'verified-server.json'))]))
        counts = dict(pid=42, version='1.6.24', cmd_get=0, get_hits=0, get_misses=0, evictions=0)
        write(case/'counts.json', dict(n=96000, before=counts, after=dict(counts, cmd_get=96000, get_hits=96000)))
        write(case/'analysis.json', analysis.analyze(case/'trial.json'))
    start = origins['co']+7*w.NS
    guest, host = workload(w, start, guest=True), workload(w, start)
    co, alone = (e.raw/'capacity'/pair[r] for r in ('co', 'alone'))
    assert study.audit(dict(case=co.name, epoch=pair['epoch'], mode='stockmask'))['gate']
    latest = w.read_json(co/'group-result.json')
    previous = w.read_json(alone/'group-result.json')
    revise(co/'group-result.json', dict(latest, start_wall_ns=previous['end_wall_ns']+1,
                                        end_wall_ns=previous['end_wall_ns']+30*w.NS))
    result = w.cache_checks(e.raw, pair, 'stockmask', 1, w.schedule_hash(experiment.SEEDS[0]), guest, host)
    assert not result['qualifies'] and result['arms']['co']['full']['gate']
    assert not result['arms']['co']['overlap']['common']['subset_gate']
    assert all(x['simultaneous_cpu_lower_ns'] > 0 for x in result['simultaneous']['halves'])


def main():
    with tempfile.TemporaryDirectory() as root:
        tmp = Path(root)
        e = experiment.Evidence(tmp/'raw')
        w = e.witness
        assert experiment.order() == [(1, 'stockmask'), (1, 'twocore'),
                                      (2, 'twocore'), (2, 'stockmask'),
                                      (3, 'stockmask'), (3, 'twocore'),
                                      (4, 'twocore'), (4, 'stockmask'),
                                      (5, 'stockmask'), (5, 'twocore')]
        assert w.ordered_roles(2) == tuple(reversed(w.ordered_roles(1)))
        original = (experiment.HERE/'two_witness.py').read_bytes()
        assert w.sha(original) == experiment.WITNESS_SHA and b'SEEDS = (79701, 79702, 79703)' in original
        reject('unavailable during replay', e.load('remote_trial').check_live)
        check_work(w, tmp)
        with mock.patch.object(w, 'schedule_hash', lru_cache(maxsize=None)(w.schedule_hash)):
            check_campaign(e, tmp)
            # Keep the raw cache fixture separate from the aggregate arm fixture.
            cache = experiment.Evidence(tmp/'cache')
            calibration_fixture(cache, 'a'*64)
            write(cache.raw/'server-software.json', {w.RUNTIME: 'a'*64})
            write(cache.raw/'client-software.json', {'/client/mc_coordinated': 'b'*64})
            check_raw_cache(cache)
    assert experiment.is_control_rejection('[WARN] control: failed to pin control thread to core 2')
    assert not experiment.is_control_rejection('cores: failed to set affinity for thread 188 with err 22')
    assert not experiment.is_control_rejection('control: failed to pin control thread to core 20')
    print('Absolute release offline fixtures passed')


if __name__ == '__main__':
    main()
