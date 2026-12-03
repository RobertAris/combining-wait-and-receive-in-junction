"""Offline fixture checks for the third-CPU witness."""
import copy
from dataclasses import replace
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import types
import unittest
from unittest.mock import patch

import two_witness as w

RUNTIME_SHA = '0' * 64


def profile(mode='twocore'):
    digest = '1' * 64 if mode == 'twocore' else w.STOCK
    relative = f'followup/shared-control/{digest}/iokerneld'
    pins = {name: '4'*64 for name in (f'start_{mode}.py', f'record_{mode}.py', f'host_{mode}.py',
            f'guest_file_{mode}_1.py', f'foreground-{mode}.config', f'bootstrap_{mode}.py')}
    pins['hardmask.json'] = '5'*64
    return dict(mode=mode, digest=digest, relative=relative, effective_cpus=[3, 4], app_cpus=[4],
                base_mode='hw50', base_wake='hw', be_delay=1, pins=pins,
                argv=[str(w.ROOT/relative), 'ias', 'nobw', 'noht', 'noidlefastwake', 'numanode',
                      '-1', '3,4' if mode == 'twocore' else '2,3,4', 'nicpci', '0000:41:00.0'])


def scheduler(spec):
    path = '/system.slice/iokernel.service'
    group = dict(path=path, controller_path=path, inode=1234, configured='3-4', effective='3-4')
    return dict(pid=81, ticks=100, argv=spec['argv'], cmdline_sha256=w.cmdline_sha(spec['argv']),
                exe=dict(sha256=spec['digest']), cgroup=group,
                tasks={str(tid): dict(cpus=[3], cpu=3, ticks=ticks, policy=0, cgroup='0::'+group['path'])
                       for tid, ticks in [(81, 100), (85, 103)]},
                siblings={'2': '2,34', '3': '3,35', '4': '4,36'}, boot=w.BOOT,
                systemd=dict(MainPID='81', ControlGroup=group['path'], AllowedCPUs='3-4',
                             InvocationID='1'*32, ExecMainStartTimestampMonotonic='1000000'))


def worker(start=20*w.NS, *, guest=False, clock_origin=None, exit_delay_ns=0):
    duration = w.SECONDS * w.NS
    step = w.NS // 20
    clock = start + step if clock_origin is None else clock_origin
    rows = [(clock+i*step, i*step*19//20, i*10, i*655360, i*81920)
            for i in range(duration//step+1)]
    header = w.CSV_HEADER + '\n'
    data = (header + ''.join(','.join(map(str, r))+'\n' for r in rows)).encode()
    log = data + f'verified_compress version=1 zlibVersion=1.3 completed_units={rows[-1][2]}\n'.encode()
    samples = [(start+step+i*step, 30_000_000+row[1]) for i, row in enumerate(rows)]
    end = start + duration + 2*step
    span = end-start
    receipt = dict(seconds=w.SECONDS, host_span_ns=span, output=dict(size=len(data), sha256=w.sha(data)),
                   guest_log=dict(size=len(log), sha256=w.sha(log)),
                   work=dict(w.parse_work(data, w.SECONDS, span), zlib_version='1.3'))
    if guest:
        samples = [(stamp, cpu // 10_000_000 * 10_000_000) for stamp, cpu in samples]
        receipt.update(launch_host_ns=start, exit_host_ns=end + exit_delay_ns, exit_observation='waitid',
                       first_verified_ready_host_ns=samples[0][0], last_live_host_ns=samples[-1][0])
        if exit_delay_ns:
            receipt['empty_proc_read'] = dict(field='maps', host_ns=end)
    else:
        receipt.update(host_start_ns=start, host_end_ns=end,
                       first_verified_ns=samples[0][0], last_verified_ns=samples[-1][0])
    return receipt, data, log, samples


def archive(path, files):
    with tarfile.open(path, 'w:gz') as out:
        for name, data in files.items():
            if not isinstance(data, bytes):
                data = json.dumps(data).encode()
            member = tarfile.TarInfo('./'+name)
            member.size = len(data)
            out.addfile(member, io.BytesIO(data))


def guest_fixture(directory, pair, spec, *, helper_cpus=None, exit_delay_ns=0, edit=None):
    name = pair['co']
    rec, data, log, samples = worker(guest=True, clock_origin=776*w.NS, exit_delay_ns=exit_delay_ns)
    poller = dict(cpu=3, pid=81, start_ticks=100, state='R')
    process = dict(pid=245, start_ticks=140, cpu=4, session=245, pgrp=245, state='R')
    stock_reference = spec['mode'] == 'hw50'
    if helper_cpus is None:
        helper_cpus = [2] if stock_reference else [3]
    scheduler_evidence = dict(poller, argv=spec['argv'], affinities={'81': [3], '85': helper_cpus})
    folder = w.ROOT/'followup/ias'/name
    install = w.ROOT/'baseline/install'
    staged_runtime = dict(path=str(w.ROOT/'baseline/build/junction/junction_run'),
                          sha256=RUNTIME_SHA, device=[8, 1], inode=37241)
    argv = [staged_runtime['path'], str(folder/'runtime.config'), f'--interpreter_path={install}/bin/ld.so',
            f'--glibc_path={install}/lib/', f'--ld_path={w.ROOT}/followup/deps/usr/lib/x86_64-linux-gnu',
            '--uid=1001', '--gid=1002', '--port=46', '--', w.IMAGE, '8', '-']
    rec.update(id=name, boot=w.BOOT, ok=True, reason='child_exit', returncode=0, signal=None,
               launch_wall=(w.LAUNCH_NS - 40*w.NS)/w.NS, argv=argv, folder=str(folder),
               env=dict(PATH='/usr/sbin:/usr/bin:/sbin:/bin', LANG='C', DROP_PRIV_UID='1001'),
               phase=dict(boot=w.BOOT, iokernel=dict(pid=81, sha256=spec['digest'])),
               child=process, scheduler=scheduler_evidence,
               software=dict(manifests=[dict(path=str(w.ROOT/'followup/hardmask.json'), sha256='5'*64)],
                             files=dict(runtime=staged_runtime)),
               live_runtime=dict(staged_runtime),
               mapped=dict(worker=dict(sha256=w.ELF), zlib=dict(sha256=w.ZLIB)))
    observed = [dict(host_ns=t, worker=dict(process, user_ticks=cpu*100//w.NS, system_ticks=0),
                     cpus=[4], scheduler=poller) for t, cpu in samples]
    if edit is not None:
        edit(rec, observed)
    helper = 'guest_file_hw_1.py' if stock_reference else f"guest_file_{spec['mode']}_1.py"
    w.save_json(directory/'command.json', ['sudo', '-n', 'taskset', '-c', '0', 'python3',
                                          str(w.ROOT/'followup'/helper), name, '8'])
    w.save_json(directory/'exit.json', dict(status=0, remote_directory=True))
    path = directory/'evidence.tar.gz'
    archive(path, {'receipt.json': rec, 'work.csv': data, 'guest.log': log,
                   'samples.jsonl': b'\n'.join(json.dumps(row).encode() for row in observed)})
    return helper


def fixture_dependencies(raw):
    """Give existing reducers local paths and reject any accidental remote call."""
    remote = types.ModuleType('remote_trial')
    def forbidden(*args, **kwargs):
        raise AssertionError('fixture attempted remote work')
    for name in ('capture_role', 'check_live', 'get', 'put', 'service', 'ssh', 'stats'):
        setattr(remote, name, forbidden)
    remote.raw = raw
    remote.ops = raw/'operations'
    remote.server = dict(root=str(w.ROOT), bdf='0000:41:00.0', boot=w.BOOT, logical_interface='fixture')
    remote.client = {}
    remote.svcroot = str(w.ROOT/'followup')
    remote.clroot = '/fixture/client'
    remote.sha = w.file_sha
    remote.dump = w.save_json
    return patch.dict(sys.modules, remote_trial=remote)


def cache_fixture(raw, pair):
    from capacity_analysis import analyze
    from capacity_trial import schedule
    from configs import BASE_CFG, expected
    from study import MODES

    mode = 'twocore'
    spec = profile(mode)
    service = raw/'services'/pair['epoch']
    service.mkdir(parents=True)
    runtime = str(w.ROOT/'baseline/build/junction/junction_run')
    elf = str(w.ROOT/'followup/service-bin/usr/bin/memcached')
    w.save_json(raw/'server-software.json', {runtime: '0'*64, elf: '1'*64})
    w.save_json(raw/'client-software.json', {'/fixture/mc_coordinated': '2'*64})
    w.save_json(service/'verified-server.json', dict(pid=500, port=44141, runtime_sha256='0'*64,
                                                     server_elf_sha256='1'*64))
    w.save_json(service/'controller-end.json', dict(ready=True, issues={}, exit=0))
    archive(service/'host.tar.gz', {'launch.json': dict(
        scheduler_argv=expected(MODES[mode][0]), argv=['junction_run', '/fixture/foreground-twocore.config'],
        config_text=BASE_CFG.replace('enable_directpath qs', 'runtime_qdelay_us 50\nenable_directpath qs'))})
    digest = None
    for role, origin in [('alone', 2*w.NS), ('co', 35*w.NS)]:
        directory = raw/'capacity'/pair[role]
        directory.mkdir(parents=True)
        schedule(directory/'0.tsv', w.RATE, w.SERVICE_SECONDS, 0, 1, 'sync', w.SEEDS[0])
        digest = w.file_sha(directory/'0.tsv')
        with (directory/'0.tsv').open() as plan, (directory/'0.csv').open('x') as out:
            out.write(plan.readline().rstrip().replace('\t', ',')
                      + ',intended_ns,release_ns,write_ns,completion_ns,status\n')
            for line in plan:
                fields = line.rstrip().split('\t')
                t = origin+int(fields[5])
                out.write(','.join(fields+[str(t), str(t+1000), str(t+4000), str(t+72000), 'ok'])+'\n')
        witness_counts = dict(pid='6', version='1.6.24', cmd_get='0', get_hits='0', get_misses='0', evictions='0')
        w.save_json(directory/'counts.json', dict(before=witness_counts, n=96000,
                    after=dict(witness_counts, cmd_get='96000', get_hits='96000')))
        def bridge(t):
            return {key: [dict(mac_before=t, mac_after=t+100, remote=t)] for key in ('client', 'server')}
        trial = directory/'trial.json'
        w.save_json(trial, dict(role='isolated', phase='sync', rate=w.RATE, seed=w.SEEDS[0],
                    compressor=None, client_exit=0, services=[dict(port=44141, raw='0.csv', schedule='0.tsv')],
                    clock=dict(before=bridge(origin-w.NS), after=bridge(origin+25*w.NS))))
        w.save_json(directory/'digests.json', {'0.tsv': digest, '0.csv': w.file_sha(directory/'0.csv')})
        w.save_json(directory/'provenance.json', dict(client='client_group.py', services=[
            dict(pid=500, port=44141, epoch=str(service.relative_to(raw)),
                 receipt_sha256=w.file_sha(service/'verified-server.json'))]))
        items = [dict(port=44141, cpu=8, schedule_sha256=digest, schedule='/fixture/'+digest+'.tsv')]
        w.save_json(directory/'group.json', dict(items=items))
        fixture_wall = w.LAUNCH_NS - 100*w.NS + origin
        w.save_json(directory/'group-result.json', dict(boot='02ba7db3-2e78-4005-91de-e9711f73217c',
                    items=items, sha256='2'*64, reason='completed', started_children=1, signal=None,
                    error=None, exits=[0], origin_ns=origin, start_wall_ns=fixture_wall,
                    end_wall_ns=fixture_wall+25*w.NS))
        w.save_json(directory/'analysis.json', analyze(trial))
    return digest


class WitnessFixtures(unittest.TestCase):
    def test_native_archive_rejects_policy_privilege_and_transport_confusion(self):
        spec = profile()
        ready = scheduler(spec)
        name = w.names('twocore', 1)['co']
        script, digest = 'witness_twocore_fixture.py', '3'*64
        rec, data, log, samples = worker()
        cache = dict(pid=911, ticks=184, affinity=[4])
        worker_group = dict(path='/system.slice/sshd.service', inode=83, controller_path='/',
                            configured='', effective='0-7')
        rec.update(boot=w.BOOT, name=name, ok=True, exit=0, scheduler=ready, after_scheduler=ready,
                   start_ticks=173, mode='twocore', supervisor_sha256=digest, argv=[w.IMAGE, '8', '-'],
                   cache=cache, after_cache=cache, worker_sha256=w.ELF, zlib_sha256=w.ZLIB,
                   mapped=dict(elf=dict(sha256=w.ELF), zlib=dict(sha256=w.ZLIB)),
                   start_wall_ns=w.LAUNCH_NS-40*w.NS, end_wall_ns=w.LAUNCH_NS-32*w.NS,
                   samples=[dict(host_ns=t, cpu=2, affinity=[2], policy=0, pid=90, ticks=173, tasks=[90],
                                 uid=[1001]*4, gid=[1001]*4, groups=[],
                                 caps=dict(CapInh=0, CapPrm=0, CapEff=0, CapAmb=0), cgroup=worker_group,
                                 scheduler_cgroup=ready['cgroup'], schedstat=f'{c} 0 1') for t, c in samples])
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            w.save_json(folder/'argv.json', w.native_argv(script, name, ready, cache['pid']))
            w.save_json(folder/'transport.json', dict(exit=0, remote_directory=True))
            path = folder/'host.tar.gz'
            for field, replacement in ((None, None), ('policy', 5), ('uid', [0]*4), ('pid', 91)):
                evidence = copy.deepcopy(rec)
                if field:
                    evidence['samples'][-1][field] = replacement
                archive(path, {'receipt.json': evidence, 'work.csv': data, 'worker.log': log})
                if field:
                    with self.assertRaisesRegex(ValueError, 'CPU-2'):
                        w.native_evidence(folder, name, spec, script, digest, cache['pid'])
                else:
                    self.assertEqual(w.native_evidence(folder, name, spec, script, digest, cache['pid'])[2], (90, 173))
                    with self.assertRaisesRegex(ValueError, 'identity'):
                        w.native_evidence(folder, name, spec, script, '4'*64, cache['pid'])

    def test_all_cache_gates_replay_from_paired_raw_and_clocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp)
            folder = raw/'junction-focus/two-core'
            folder.mkdir(parents=True)
            w.save_json(folder/'twocore-profile.json', profile())
            sys.path.insert(0, str(w.HERE.parent/'burst'))
            self.addCleanup(sys.path.pop, 0)
            with fixture_dependencies(raw):
                pair = w.names('twocore', 1)
                digest = cache_fixture(raw, pair)
                native = worker(41*w.NS)
                guest = worker(41*w.NS, guest=True, clock_origin=776*w.NS)
                h = w.validate_work(*native[:3], guest=False, samples=native[3])
                g = w.validate_work(*guest[:3], guest=True, samples=guest[3])
                result = w.cache_checks(raw, pair, 'twocore', 1, digest, g, h)
                self.assertTrue(result['qualifies'])
                for arm in result['arms'].values():
                    self.assertEqual(set(arm['overlap']), {'guest', 'host', 'common'})
                counts = raw/'capacity'/pair['co']/'counts.json'
                invalid = w.read_json(counts)
                invalid['after']['get_hits'] = '95999'
                counts.write_text(json.dumps(invalid))
                with self.assertRaisesRegex(ValueError, 'external counters'):
                    w.cache_checks(raw, pair, 'twocore', 1, digest, g, h)

    def test_native_derivative_pins_and_modes(self):
        original = w.HERE.joinpath('native_control.py').read_bytes()
        for mode in w.MODES:
            with self.subTest(mode=mode):
                one = w.native_derivative(original, mode, profile(mode))
                self.assertIn(b'os.SCHED_OTHER', one)
                self.assertIn(b'jf-wit-', one)
                self.assertNotIn(b'jf-host2-', one)
                self.assertNotIn(b'os.SCHED_IDLE', one)
                self.assertEqual(one, w.native_derivative(original, mode, profile(mode)))
        with self.assertRaisesRegex(ValueError, 'source SHA'):
            w.native_derivative(original+b'\n', 'twocore', profile())
        with self.assertRaisesRegex(ValueError, 'profile'):
            w.native_derivative(original, 'stockmask', profile())

    def test_deployment_matches_held_pins_in_both_modes(self):
        for mode in w.MODES:
            with self.subTest(mode=mode):
                spec = profile(mode)
                overlay = 'hardmask.json'
                deployed = dict(spec['pins'], **{'software.json': '6'*64, 'ias-software.json': '7'*64,
                                                 'guest_worker.py': w.SUPERVISOR, 'host_service.py': w.HOST_SHA})
                w.check_deployment(deployed, overlay, spec)
                self.assertEqual(set(w.staged_names(overlay, spec)), deployed.keys())
                primary = {str(w.ROOT/'baseline/lib/caladan/iokerneld'): w.STOCK, w.RUNTIME: RUNTIME_SHA}
                overlaid = {**primary, spec['argv'][0]: spec['digest']}
                w.validate_overlay(primary, overlaid, spec, RUNTIME_SHA)
                with self.assertRaisesRegex(ValueError, 'Junction runtime differs from the stock pin'):
                    w.validate_overlay(primary, overlaid, spec, '9'*64)
                for name in spec['pins']:
                    with self.subTest(name=name):
                        with self.assertRaisesRegex(ValueError, name.replace('.', r'\.')):
                            w.check_deployment(dict(deployed, **{name: '8'*64}), overlay, spec)
                        missing = deployed.copy()
                        del missing[name]
                        with self.assertRaisesRegex(ValueError, 'held profile pin'):
                            w.check_deployment(missing, overlay, spec)

    def test_replay_rejects_resealed_helper_mismatch(self):
        for mode in w.MODES:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                spec = profile(mode)
                overlay = 'hardmask.json'
                profile_path = folder/(mode+'-profile.json')
                w.save_json(profile_path, spec)
                held_sha = 'a'*64
                authority = dict(files={'held-decision.json': held_sha}, stock_co=[])
                with patch.object(w, 'reference_inputs', return_value=(authority, w.file_sha(profile_path))):
                    inputs, derivative = w.runtime_inputs(mode, folder, held_sha, overlay)
                    deployment = dict.fromkeys(w.staged_names(overlay, spec), '6'*64)
                    deployment.update(spec['pins'])
                    deployment.update({'guest_worker.py': w.SUPERVISOR, 'host_service.py': w.HOST_SHA})
                    helper = f'guest_file_{mode}_1.py'
                    deployment[helper] = '8'*64
                    w.save_json(folder/'plan.json', dict(inputs, deployment=deployment, sealed_ns=w.LAUNCH_NS-1))
                    (folder/inputs['native_script']).write_bytes(derivative)
                    with self.assertRaisesRegex(ValueError, 'held profile pin for '+helper.replace('.', r'\.')):
                        w.replay(mode, folder, folder, folder, held_sha)

    def test_scheduler_cgroup_pid_and_exact_argv(self):
        for mode in w.MODES:
            with self.subTest(mode=mode):
                spec = profile(mode)
                good = scheduler(spec)
                w.check_scheduler(good, spec)
                for field, value in [('ticks', 101), ('cmdline_sha256', '0'*64), ('boot', 'wrong')]:
                    bad = dict(good, **{field: value})
                    with self.assertRaises(ValueError):
                        w.check_scheduler(bad, spec)
                for field, value in [('effective', '2-4'), ('configured', ''), ('inode', 0)]:
                    bad = dict(good, cgroup=dict(good['cgroup'], **{field: value}))
                    with self.assertRaises(ValueError):
                        w.check_scheduler(bad, spec)
                bad = copy.deepcopy(good)
                bad['tasks']['85']['cgroup'] = '0::/other.service'
                with self.assertRaises(ValueError):
                    w.check_scheduler(bad, spec)
                bad = copy.deepcopy(good)
                bad['siblings']['3'] = '2-3'
                with self.assertRaises(ValueError):
                    w.check_scheduler(bad, spec)
        with self.assertRaises(ValueError):
            w.check_scheduler(scheduler(profile('stockmask')), profile('twocore'))

    def test_startup_scope_is_independent_of_live_affinity(self):
        for mode in w.MODES:
            spec = profile(mode)
            start = dict(pid='81', start_ticks='100', boot=w.BOOT, argv=[
                '/usr/bin/systemd-run', '--unit=iokernel', '-p', 'AllowedCPUs=3,4',
                '/usr/bin/taskset', '-c', '3', *spec['argv']])
            starter = f'start_{mode}.py'
            launch = dict(args=['sudo', '-n', 'python3', str(w.ROOT/'followup'/starter),
                                'start', str(w.ROOT/'current-placement.json'), 'server',
                                '--launch-token', '1'*32], output=json.dumps(start)+'\n')
            self.assertEqual(w.check_start(dict(state=start, launch=launch), scheduler(spec),
                                           spec, {starter: '0'*64}), 'iokernel.service')
            for index, changed in [(1, '--unit=other'), (3, 'AllowedCPUs=2,3,4'), (6, '3,4')]:
                wrong = dict(start, argv=start['argv'].copy())
                wrong['argv'][index] = changed
                with self.assertRaises(ValueError):
                    w.check_start(dict(state=wrong, launch=dict(launch, output=json.dumps(wrong))),
                                  scheduler(spec), spec, {starter: '0'*64})

    def test_guest_archive_distinguishes_co_dedicated_and_modes(self):
        for mode in w.MODES:
            spec = profile(mode)
            pair = w.names(mode, 1)
            with tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                helper = guest_fixture(folder, pair, spec, helper_cpus=[4] if mode == 'stockmask' else [3])
                def read(name, digest=spec['digest'], overlay='5'*64):
                    return w.guest_evidence(folder, name, helper, spec['argv'], digest,
                                            mode=mode, runtime_digest=RUNTIME_SHA, overlay=('hardmask.json', overlay))
                _, scheduler_id, guest_id = read(pair['co'])
                self.assertEqual(scheduler_id, (81, 100))
                self.assertEqual(guest_id, (245, 140))
                with self.assertRaisesRegex(ValueError, 'identity'):
                    read(pair['guest'])
                with self.assertRaisesRegex(ValueError, 'scheduler'):
                    read(pair['co'], '2'*64)
                with self.assertRaisesRegex(ValueError, 'overlay'):
                    read(pair['co'], overlay='6'*64)

    def test_guest_archive_rejects_wrong_helper_placement(self):
        stock = profile('stockmask')
        argv = [str(w.ROOT/'baseline/lib/caladan/iokerneld'), *stock['argv'][1:]]
        cases = [(profile(), w.names('twocore', 1)['co'], [3], [4]),
                 (dict(stock, mode='hw50', argv=argv), 'jf-twoheld-b1-hw50-co', [2], [3])]
        for spec, name, correct, wrong in cases:
            with self.subTest(mode=spec['mode']), tempfile.TemporaryDirectory() as tmp:
                for cpus in (correct, wrong):
                    folder = Path(tmp)/str(cpus[0])
                    folder.mkdir()
                    helper = guest_fixture(folder, {'co': name}, spec, helper_cpus=cpus)
                    def replay():
                        return w.guest_evidence(folder, name, helper, spec['argv'], spec['digest'],
                                                mode=spec['mode'], runtime_digest=RUNTIME_SHA)
                    if cpus == correct:
                        self.assertEqual(replay()[1], (81, 100))
                    else:
                        with self.assertRaisesRegex(ValueError, 'scheduler placement'):
                            replay()

    def test_guest_archive_preserves_full_envelope_with_delayed_confirmation(self):
        spec = profile()
        pair = w.names('twocore', 1)
        for delay in (0, 40_000_000):
            with self.subTest(delay=delay), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                helper = guest_fixture(folder, pair, spec, exit_delay_ns=delay)
                work, _, _ = w.guest_evidence(folder, pair['co'], helper, spec['argv'], spec['digest'],
                                              mode='twocore', runtime_digest=RUNTIME_SHA)
                self.assertEqual(work.end - work.start, 8_100_000_000 + delay)
                self.assertEqual(work.mib_s, 1600 * w.NS / (16 * (8_100_000_000 + delay)))
                if delay:
                    rec, data, log, samples = worker(guest=True, clock_origin=776*w.NS, exit_delay_ns=delay)
                    longer = data.replace(b'784000000000,', b'784120000000,')
                    longer_log = log.replace(data, longer)
                    rec.update(output=dict(size=len(longer), sha256=w.sha(longer)),
                               guest_log=dict(size=len(longer_log), sha256=w.sha(longer_log)),
                               work=dict(w.parse_work(longer, w.SECONDS, work.end-work.start), zlib_version='1.3'))
                    with self.assertRaisesRegex(ValueError, 'launch-through-exit bound'):
                        w.validate_work(rec, longer, longer_log, guest=True, samples=samples)
                    with self.assertRaisesRegex(ValueError, 'envelope outside'):
                        w.joint_progress(work, work, [work.start-1, work.end-delay//2])

    def test_guest_archive_rejects_inconsistent_exit_confirmation(self):
        spec = profile()
        pair = w.names('twocore', 1)
        edits = {
            'read before latest live sample': lambda r: r['empty_proc_read'].update(host_ns=r['last_live_host_ns']),
            'read after exit': lambda r: r['empty_proc_read'].update(host_ns=r['exit_host_ns'] + 1),
            'unknown empty field': lambda r: r['empty_proc_read'].update(field='status'),
            'excessive wait': lambda r: r.update(exit_host_ns=r['empty_proc_read']['host_ns'] + 250_000_000),
            'unconfirmed exit': lambda r: r.update(exit_observation='owned_reap'),
            'wrong recorded span': lambda r: r.update(host_span_ns=r['exit_host_ns'] - r['launch_host_ns']),
        }
        for case, change in edits.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                helper = guest_fixture(folder, pair, spec, exit_delay_ns=40_000_000,
                                       edit=lambda rec, _: change(rec))
                with self.assertRaisesRegex(ValueError, 'empty procfs read|unconfirmed guest exit|validation span'):
                    w.guest_evidence(folder, pair['co'], helper, spec['argv'], spec['digest'],
                                     mode='twocore', runtime_digest=RUNTIME_SHA)

    def test_guest_archive_requires_pinned_runtime_and_full_argv(self):
        spec = profile()
        pair = w.names('twocore', 1)

        def substitute_runtime(rec):
            for identity in (rec['software']['files']['runtime'], rec['live_runtime']):
                identity['sha256'] = '9' * 64

        edits = {
            'substituted launcher': lambda r: r['argv'].__setitem__(0, '/fixture/replacement-launcher'),
            'worker suffix only': lambda r: r.update(argv=r['argv'][-4:]),
            'missing live evidence': lambda r: r.pop('live_runtime'),
            'different live path': lambda r: r['live_runtime'].update(path='/fixture/replacement-launcher'),
            'different live inode': lambda r: r['live_runtime'].update(inode=1),
            'matching but unpinned runtime digests': substitute_runtime,
        }
        for case, change in edits.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                helper = guest_fixture(folder, pair, spec, edit=lambda rec, _: change(rec))
                with self.assertRaisesRegex(ValueError, 'Junction (runtime identity|launch arguments)'):
                    w.guest_evidence(folder, pair['co'], helper, spec['argv'], spec['digest'],
                                     mode='twocore', runtime_digest=RUNTIME_SHA)

    def test_guest_archive_enforces_cpu4_budget_across_read_brackets(self):
        spec = profile()
        pair = w.names('twocore', 1)

        def jitter(_, samples):
            samples[1]['host_ns'] += 35_000_000

        def inflated(_, samples):
            for sample in samples:
                sample['worker']['user_ticks'] *= 100

        def gradual_inflation(_, samples):
            # Each individual increment fits its read bracket, but longer
            # intervals exceed CPU 4's budget after repeated extra ticks.
            for i, sample in enumerate(samples):
                sample['worker']['system_ticks'] += i

        for edit in (jitter, inflated, gradual_inflation):
            with self.subTest(edit=edit.__name__), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                helper = guest_fixture(folder, pair, spec, edit=edit)

                def read():
                    return w.guest_evidence(folder, pair['co'], helper, spec['argv'], spec['digest'],
                                            mode='twocore', runtime_digest=RUNTIME_SHA)

                if edit is jitter:
                    self.assertEqual(read()[0].units, 1600)
                else:
                    with self.assertRaisesRegex(ValueError, 'CPU-4 read brackets'):
                        read()

    def test_positive_progress_cannot_credit_serial_workers(self):
        from unittest.mock import patch
        args=worker()
        host=w.validate_work(*args[:3], guest=False, samples=args[3])
        with patch.object(w,'progress',return_value={'verified_bytes':65536,'thread_cpu_ns':100,
                                                      'observed_cpu_ns':100,'production_rows':2}):
            with self.assertRaisesRegex(ValueError,'simultaneous CPU'):
                w.joint_progress(host,host,[19*w.NS,46*w.NS])

    def test_independent_clock_origins_and_real_overlap(self):
        host_args = worker()
        native = w.validate_work(*host_args[:3], guest=False, samples=host_args[3])
        args = worker(guest=True, clock_origin=548*w.NS)
        guest = w.validate_work(*args[:3], guest=True, samples=args[3])
        result = w.joint_progress(guest, native, [19*w.NS, 46*w.NS])
        self.assertEqual(len(result['halves']), 2)
        self.assertTrue(all(q[p]['verified_bytes'] > 0 and q[p]['observed_cpu_ns'] > 0
                            for q in result['halves'] for p in ('guest', 'host')))
        args = worker(30*w.NS, guest=True, clock_origin=100*w.NS)
        late = w.validate_work(*args[:3], guest=True, samples=args[3])
        with self.assertRaisesRegex(ValueError, 'simultaneous'):
            w.joint_progress(late, native, [19*w.NS, 46*w.NS])
        with self.assertRaisesRegex(ValueError, 'cache'):
            w.joint_progress(guest, native, [21*w.NS, 46*w.NS])
        wrong_clock = worker(clock_origin=100*w.NS)
        with self.assertRaisesRegex(ValueError, 'production clock'):
            w.validate_work(*wrong_clock[:3], guest=False, samples=wrong_clock[3])

    def test_tampered_hashes_and_semantic_units(self):
        receipt, data, log, samples = worker()
        with self.assertRaisesRegex(ValueError, 'hash'):
            w.validate_work(receipt, data+b'\n', log, guest=False, samples=samples)
        bad = data.replace(b',655360,81920\n', b',655361,81920\n', 1)
        bad_log = log.replace(data, bad)
        receipt['output'] = dict(size=len(bad), sha256=w.sha(bad))
        receipt['guest_log'] = dict(size=len(bad_log), sha256=w.sha(bad_log))
        with self.assertRaisesRegex(ValueError, 'unit accounting'):
            w.validate_work(receipt, bad, bad_log, guest=False, samples=samples)

    def test_no_credit_for_cpu_stall(self):
        rec, data, log, samples = worker()
        host = w.validate_work(rec, data, log, guest=False, samples=samples)
        stalled = tuple((t, min(cpu, w.NS)) for t, cpu in samples)
        with self.assertRaisesRegex(ValueError, 'schedstat and CSV thread CPU disagree'):
            w.validate_work(rec, data, log, guest=False, samples=stalled)
        with self.assertRaisesRegex(ValueError, 'CPU progress'):
            w.joint_progress(replace(host, samples=stalled), host, [19*w.NS, 46*w.NS])

    def test_native_cpu_reconciles_deltas_with_sampling_gaps(self):
        rec, data, log, samples = worker()
        # The counter reads can precede their reported times and need not
        # cover the first or last CSV row.
        sparse = [(t+7_000_000, cpu) for t, cpu in samples[1:-1:3]]
        bracketed = dict(rec, first_verified_ns=sparse[0][0], last_verified_ns=sparse[-1][0])
        w.validate_work(bracketed, data, log, guest=False, samples=sparse)
        half_rate = [(t, (t - rec['host_start_ns'])//2) for t, _ in samples]
        reshaped = [(t, cpu - min(i, len(samples)-1-i)*2_000_000)
                    for i, (t, cpu) in enumerate(samples)]
        self.assertEqual(reshaped[-1][1] - reshaped[0][1], samples[-1][1] - samples[0][1])
        for inconsistent in (half_rate, reshaped):
            with self.assertRaisesRegex(ValueError, 'schedstat and CSV thread CPU disagree'):
                w.validate_work(rec, data, log, guest=False, samples=inconsistent)

    def test_worst_held_stock_reference_governs_retention(self):
        rec, data, log, samples = worker()
        work = w.validate_work(rec, data, log, guest=False, samples=samples)
        matched = dict(bytes=work.rows[-1][3], span_ns=work.end-work.start)
        self.assertTrue(w.rate_floor(work, work))
        self.assertTrue(w.guest_retains(dict(stock_co=[matched]*5), work))
        slow = dict(matched, bytes=matched['bytes']//2)
        fast = dict(matched, bytes=matched['bytes']*11//10)
        self.assertFalse(w.guest_retains(dict(stock_co=[slow]*4+[fast]), work))


if __name__ == '__main__':
    unittest.main()
