"""Offline fixtures for the generated shared-control supervisors."""

import ast
from contextlib import redirect_stdout
import io
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from check_shared_profiles import ROOT, I, T
from shared_profiles import SERVER, STOCK_CONFIG, render, sha


def rejects(function, *args, error=(ValueError, OSError), **kwargs):
    try:
        function(*args, **kwargs)
    except error:
        return
    raise AssertionError(f'unexpected acceptance by {function}')


def stock_sources():
    return {
        'host': (ROOT / 'follow-up/burst/host_service.py').read_text(),
        'service': (I / 'host_slow50.py').read_text(),
        'worker': (I / 'guest_file_slow_10.py').read_text(),
        'starter': (I / 'start_slow.py').read_text(),
        'isolate': (T / 'isolated-scheduler.py').read_text(),
        'record': (T / 'record-scheduler.py').read_text(),
    }


def module(source):
    result = SimpleNamespace(__name__='fixture')
    exec(compile(source, '<generated fixture>', 'exec'), vars(result))
    return result


def fake_task(path, *, cpu=3, ticks=97, user_ticks=0, system_ticks=0):
    path.mkdir(parents=True, exist_ok=True)
    fields = ['0'] * 37
    fields[0], fields[1], fields[2], fields[3] = 'S', str(os.getpid()), path.name, path.name
    fields[11], fields[12] = str(user_ticks), str(system_ticks)
    fields[19], fields[36] = str(ticks), str(cpu)
    (path / 'stat').write_text(f'{path.name} (test ) task) ' + ' '.join(fields))
    (path / 'comm').write_text('scheduler\n')


def check_start_path(starter, host, root, candidate, placement):
    # Execute only the guarded transition, with all external operations replaced.
    tree = ast.parse(starter)
    transition, = [n for n in ast.walk(tree) if isinstance(n, ast.Try)
                   and any(isinstance(s, ast.Assign) and isinstance(s.value, ast.Call)
                           and isinstance(s.value.func, ast.Name)
                           and s.value.func.id == 'start_preflight' for s in n.body)]
    initialize = ast.parse('transferred = False').body
    code = compile(ast.Module(body=[*initialize, transition], type_ignores=[]), '<start transition>', 'exec')
    prefix = starter.split('\nap = argparse.ArgumentParser()', 1)[0]
    start = module(prefix)
    events = []
    token = 'a' * 32
    marker = root / 'address-transfer'
    cancellation = root / ('cancelled-start-' + token)
    original = root / 'scheduler.log'
    env = vars(start)
    env.update(root=root, exe=candidate, cpus=[2, 3, 4], state_dir=root, addr='fixture', dev='fixture',
               args=SimpleNamespace(launch_token=token), time=SimpleNamespace(time=lambda: 0),
               h={'bdf': '0000:41:00.0', 'data_mac': '01:02:03:04:05:06'}, out=original,
               cmd=['systemd-run', *placement['argv']], return_address=lambda: events.append('rollback'),
               boot='fixture', unit='fixture', host_addrs=lambda: [], lib=root)
    start.run = lambda *argv, **kwargs: events.append(argv)

    cancellation.touch()
    rejects(exec, code, env, error=RuntimeError)
    assert not events and not marker.exists()
    cancellation.unlink()
    start.h['bdf'] = 'wrong'
    rejects(exec, code, env)
    assert not events and not marker.exists()
    start.h['bdf'] = '0000:41:00.0'
    assert cancellation.exists()
    rejects(exec, code, env, error=RuntimeError)
    assert not events and not marker.exists()
    cancellation.unlink()
    start.cpus = [2, 3]
    rejects(exec, code, env)
    assert not events and not marker.exists()
    start.cpus = [2, 3, 4]
    cancellation.unlink()

    recorder = root / 'followup/record_shared.py'
    original_record = recorder.read_bytes()
    recorder.write_bytes(b'drift')
    rejects(exec, code, env)
    assert not events and not marker.exists()
    recorder.write_bytes(original_record)
    cancellation.unlink()
    image = candidate.read_bytes()
    candidate.write_bytes(image + b'drift')
    rejects(exec, code, env)
    assert not events and not marker.exists()
    candidate.write_bytes(image)
    cancellation.unlink()
    marker.write_text('prior-owner')
    rejects(exec, code, env)
    assert marker.read_text() == 'prior-owner' and not events
    cancellation.unlink()
    marker.unlink()

    original_open = Path.open
    for failure in ('write', 'close'):
        class FaultyMarker:
            def __init__(self, f):
                self.f = f
            def __enter__(self):
                return self
            def write(self, data):
                self.f.write(data[:2])
                if failure == 'write':
                    raise OSError('fixture marker write')
            def __exit__(self, *args):
                self.f.close()
                if failure == 'close':
                    raise OSError('fixture marker close')
        def broken_open(path, *args, **kwargs):
            f = original_open(path, *args, **kwargs)
            return FaultyMarker(f) if path == marker and args == ('x',) else f
        with patch.object(Path,'open',broken_open):
            rejects(exec, code, env, error=OSError)
        assert not marker.exists() and not events
        cancellation.unlink()

    def failed_delete(*argv):
        assert marker.read_text().strip() == token
        events.append(argv[:4])
        raise RuntimeError('fixture address deletion failed')

    start.run = failed_delete
    rejects(exec, code, env, error=RuntimeError)
    assert events == [('ip', '-4', 'addr', 'del'), 'rollback']
    marker.unlink()

    # Simulate enough of readiness to check that mapping capture precedes success.
    original.touch()
    events.clear()
    libs = [str(root/'rdma-core/build/lib'/lib) for lib in ('libibverbs', 'libmlx5', 'libmana')]
    sched_log = ('running dataplan\ndpdk: driver: net_mlx5 port 0 MAC: 01 02 03 04 05 06\n'
                 'sched: dataplane on 3, control on 3\nmain: core 3 running dataplane\n')
    start.read = lambda path: sched_log if path == original else '\n'.join(libs)
    start.log_json = lambda name, _: events.append(name)
    start.print = lambda _: events.append('success')
    start.Path = lambda path: host.PROC if path == '/proc' else Path(path)

    def sample(*args):
        events.append('sample')
        return host.scheduler_sample(*args)

    start.scheduler_sample = sample
    proc = host.PROC / '901'
    (proc / 'maps').write_text('\n'.join(libs))
    (proc / 'ns').mkdir()
    (proc / 'ns/mnt').touch()
    (proc / 'root/dev/hugepages').mkdir(parents=True)
    (root / 'evidence').mkdir()
    boot_file = root / 'boot-id'
    boot_file.write_text(start.boot)
    (root / 'original.json').write_text(json.dumps(dict(boot=start.boot, page_backing=[])))
    record_source = recorder.read_text()
    for original_path, temp_path in {
        '/proc': host.PROC, '/proc/sys/kernel/random/boot_id': boot_file,
        SERVER: root, '/run/junction-dec02-extra-329924': root,
        '/dev/hugepages': proc / 'root/dev/hugepages',
    }.items():
        record_source = record_source.replace(f'Path({original_path!r})', f'Path({str(temp_path)!r})')

    capture = {}
    cpus = {901: {3}, 902: {3}}
    capture_cpus = cpus.copy()

    def ready_run(*argv, **kwargs):
        if argv[:2] == ('systemctl', 'show'):
            return '901'
        if argv[0] == '/usr/bin/python3':
            assert str(recorder) in argv and start.RECORD_SHA in argv
            events.append('mapping')
            stdout = io.StringIO()
            with (patch.object(sys, 'argv', [str(recorder), *argv[-3:]]), redirect_stdout(stdout),
                  patch.object(os, 'sched_getaffinity', capture_cpus.__getitem__)):
                module(record_source)
            capture.update(json.loads(stdout.getvalue()))
            return stdout.getvalue()
        return ''

    def failed_capture(*argv, **kwargs):
        if argv[0] == '/usr/bin/python3':
            events.append('mapping')
            raise RuntimeError('fixture recorder failed')
        return ready_run(*argv, **kwargs)

    with patch.multiple(os, create=True, SCHED_OTHER=0, sched_getaffinity=cpus.__getitem__,
                        sched_getscheduler=lambda tid: 0):
        start.run = ready_run
        read_before = start.read
        start.read = lambda path: read_before(path).replace('control on 3\n', 'control on 30\n')
        rejects(exec, code, env, error=ValueError)
        assert events == ['rollback']
        marker.unlink()
        events.clear()
        start.read = read_before
        exec(code, env)
        assert events == ['sample', 'mapping', 'sample', 'scheduler-witness', 'success']
        good_capture = capture.copy()
        marker.unlink()
        events.clear()

        # Both startup samples remain valid while the recorder observes a helper off CPU 3.
        capture_cpus[902] = {2}
        rejects(exec, code, env, error=ValueError)
        assert events == ['sample', 'mapping', 'sample', 'rollback']
        for directory in (root, root / 'evidence'):
            saved = json.loads((directory / capture['record']).read_text())
            assert saved['threads']['902']['affinity'] == [2]
        marker.unlink()
        events.clear()

        for changes in ({'pid': 902}, {'start_ticks': '98'}, {'opt_in': False}, {'threads': {}}):
            start.run = lambda *argv: (json.dumps({**good_capture, **changes})
                                       if argv[0] == '/usr/bin/python3' else ready_run(*argv))
            rejects(exec, code, env, error=ValueError)
            assert events == ['sample', 'sample', 'rollback']
            marker.unlink()
            events.clear()

        start.run = failed_capture
        rejects(exec, code, env, error=RuntimeError)
        assert events == ['sample', 'mapping', 'rollback']


def check_foreground_service(source, host, root, placement):
    optimized = {'__name__': 'fixture'}
    exec(compile(source, '<optimized-service>', 'exec', optimize=1), optimized)
    optimized['sys'] = SimpleNamespace(flags=SimpleNamespace(optimize=1))
    rejects(optimized['main'], error=ValueError)
    service = module(source)
    service.ROOT, service.PROC = root, host.PROC
    service.LAUNCH_AT, service.STOP_AT = 30, 60
    followup = root / 'followup'
    config = STOCK_CONFIG.format('10.10.1.1', 1, 'lc')
    (followup / 'foreground-shared.config').write_text(config + 'runtime_qdelay_us 50\nenable_directpath qs\n')
    boot = host.PROC / 'sys/kernel/random/boot_id'
    boot.parent.mkdir(parents=True)
    boot.write_text(service.BOOT)
    runtime = root / service.RUNTIME
    paths = [runtime, followup / service.MEMCACHED, followup / 'libevent-fixture.so']
    pins = {}
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('fixture')
        pins[str(path)] = sha('fixture')
    service.shared_manifest = lambda _: (pins, [])
    service.machine = lambda: {'fixture': True}
    service.host_phase = lambda *_: {'iokernel': {'pid': placement['pid'], 'placement': placement}}
    service.verify_maps = lambda *a, **kw: {'guest': {'range': '1-2'}}
    service.guest_map_rows = str.splitlines
    pid = 904
    proc = host.PROC / str(pid)
    fake_task(proc, cpu=2)
    (proc / 'exe').symlink_to(runtime)
    (proc / 'maps').write_text('1-2 fixture\n')

    for failure in ('telemetry', 'affinity', 'both', 'identity'):
        now = 0
        instance = 'fixture-' + failure
        folder = followup / 'services' / instance
        signals = []
        child = SimpleNamespace(pid=pid, returncode=None)
        fake_task(proc, cpu=2)

        def affinity(tid):
            if tid == pid and now >= 1 and failure in ('affinity', 'both'):
                raise OSError('fixture foreground affinity unavailable')
            return {2} if tid == pid else {3}

        def process(pid, maps):
            if now >= 1 and failure in ('telemetry', 'both'):
                raise OSError('fixture optional telemetry unavailable')
            return dict(pid=pid, maps=maps, sched='fixture')

        def sleep(_):
            nonlocal now
            assert (folder / 'verified-server.json').is_file()
            now += 1
            if failure == 'identity':
                fake_task(proc, cpu=2, ticks=98)
            if now == 2:
                (folder / 'STOP').touch()

        def wait(*, timeout):
            assert timeout == 2
            child.returncode = -service.signal.SIGTERM

        child.wait = wait
        service.child_exited = lambda _: bool(signals)
        service.process = process
        service.time = SimpleNamespace(time=lambda: now, monotonic=lambda: now,
                                       time_ns=lambda: now * 10**9, sleep=sleep)
        with (patch.object(sys, 'argv', ['host_shared.py', 'junction', instance, '42000', '5']),
              patch.object(service.signal, 'signal'),
              patch.object(service.pwd, 'getpwnam', return_value=SimpleNamespace(pw_uid=1000, pw_gid=1000)),
              patch.object(service.subprocess, 'Popen', return_value=child),
              patch.multiple(os, create=True, geteuid=lambda: 0, SCHED_OTHER=0,
                             sched_getaffinity=affinity, sched_getscheduler=lambda _: 0,
                             killpg=lambda *args: signals.append(args))):
            if failure == 'telemetry':
                service.main()
            else:
                rejects(service.main, error=ValueError if failure == 'identity' else OSError)

        stopped = json.loads((folder / 'stop.json').read_text())
        assert stopped['verified'] and stopped['returncode'] == -service.signal.SIGTERM
        assert signals == [(pid, service.signal.SIGTERM), (pid, service.signal.SIGKILL)]
        assert (folder / 'after.json').is_file()
        if failure == 'telemetry':
            assert stopped['reason'] == 'requested' and stopped['error'] is None
        else:
            message = ('foreground process identity drift' if failure == 'identity'
                       else 'fixture foreground affinity unavailable')
            assert stopped['reason'] != 'requested' and stopped['error'] == message


def main():
    image = b'\x7fELFshared IAS fixture'
    digest = sha(image.decode('ascii'))
    sources = stock_sources()
    files = render('slow50', digest, sources)
    assert files == render('slow50', digest, dict(reversed(list(sources.items()))))
    for invalid in ('../slow50', 'hw65'):
        rejects(render, invalid, digest, sources)
    rejects(render, 'slow50', digest[:-1], sources)
    rejects(render, 'slow50', digest, {**sources, 'host': sources['host'] + '\n'})
    broken = sources['service'] + "\n# foreground-slow50.config"
    rejects(render, 'slow50', digest, {**sources, 'service': broken})
    wrong_delay = sources['service'].replace('runtime_qdelay_us 50', 'runtime_qdelay_us 65')
    assert wrong_delay != sources['service']
    rejects(render, 'slow50', digest, {**sources, 'service': wrong_delay})
    hardware = {**sources, 'service': (I/'host_hw65.py').read_text(), 'worker': (I/'guest_file_hw_10.py').read_text(), 'starter': (I/'start_hw.py').read_text()}
    render('hw65', digest, hardware)
    wrong_flags = hardware['service'].replace("'noht', 'noidlefastwake'", "'noht', 'no_hw_qdel', 'noidlefastwake'")
    assert wrong_flags != hardware['service']
    rejects(render, 'hw65', digest, {**hardware,'service':wrong_flags})
    worker = sources['worker']
    renamed = worker.replace('CONFIG =', 'RENAMED_CONFIG =')
    rejects(render, 'slow50', digest, {**sources, 'worker': renamed})
    rejects(render, 'slow50', digest, {**sources, 'worker': worker + '\nCONFIG = None\n'})
    shorter = worker.replace('runtime_priority be\n', 'runtime_priority be\nruntime_qdelay_us 1\n')
    assert 'guest_file_shared_1.py' in render('slow50', digest, {**sources, 'worker': shorter}, be_delay=1)
    spaced = shorter.replace('runtime_qdelay_us 1', 'runtime_qdelay_us  1')
    rejects(render, 'slow50', digest, {**sources, 'worker': spaced})
    assert 'guest_file_shared_1.py' in render('slow50', digest, {**sources, 'worker': spaced}, be_delay=1)
    explicit = spaced.replace('qdelay_us  1', 'qdelay_us\t10')
    assert 'guest_file_shared_10.py' in render('slow50', digest, {**sources, 'worker': explicit})
    duplicate = explicit.replace('qdelay_us\t10\n', 'qdelay_us\t10\nruntime_qdelay_us 10\n')
    rejects(render, 'slow50', digest, {**sources, 'worker': duplicate})
    rejects(render, 'slow50', digest, sources, be_delay=1)
    fast = {**sources,
            'service': sources['service'].replace('foreground-slow50.config', 'foreground-fast10.config')
            .replace('runtime_qdelay_us 50', 'runtime_qdelay_us 10').replace("'noidlefastwake', ", ''),
            'worker': sources['worker'].replace("'noidlefastwake', ", ''),
            'starter': sources['starter'].replace("'noidlefastwake',", '')}
    assert 'runtime_qdelay_us 10' in render('fast10', digest, fast)['host_shared.py']
    rejects(render, 'fast10', digest, {**fast, 'starter': sources['starter']})
    stripped = {k: v.replace("'no_hw_qdel', ", '').replace("'no_hw_qdel',", '') for k, v in fast.items()}
    rejects(render, 'fast10', digest, stripped)

    host = module(files['host_sharedbase.py'])
    worker = module(files['guest_file_shared_10.py'])
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        host.ROOT, host.PROC = root, root / 'proc'
        followup = root / 'followup'
        followup.mkdir()
        for name, source in files.items():
            (followup / name).write_text(source)
        script = followup / 'guest_file_shared_10.py'
        assert worker.load_host(script).CANDIDATE_SHA == digest
        base = followup / 'host_sharedbase.py'
        base.write_text(files[base.name] + '\n')
        rejects(worker.load_host, script)

        candidate = root / host.IOKERNEL
        candidate.parent.mkdir(parents=True)
        candidate.write_bytes(image)
        stamp = host.candidate_identity(candidate)
        same = candidate.with_name('same')
        same.write_bytes(image)
        same.replace(candidate)
        rejects(host.candidate_identity, candidate, stamp=stamp)

        manifest = followup / 'share-software.json'
        stock = {'/pinned-stock': 'a' * 64}
        (followup / 'software.json').write_text(json.dumps(stock))
        manifest.write_text(json.dumps({**stock, str(candidate): 'b' * 64}))
        rejects(host.shared_manifest, root)
        overlay = json.dumps({**stock, str(candidate): digest})
        manifest.write_text(overlay[:-1] + ', "/pinned-stock": "duplicate"}')
        rejects(host.shared_manifest, root)
        manifest.write_text(overlay)

        scheduler = host.PROC / '901'
        fake_task(scheduler, user_ticks=123, system_ticks=45)
        fake_task(scheduler / 'task/901')
        fake_task(scheduler / 'task/902')
        live_exe = scheduler / 'exe'
        live_exe.symlink_to(candidate)
        argv = [str(candidate), *worker.IAS_ARGS]
        (scheduler / 'cmdline').write_bytes(b'\0'.join(os.fsencode(w) for w in argv) + b'\0')
        environ = scheduler / 'environ'
        environ.write_bytes(b'OTHER=1\0CALADAN_SHARE_CONTROL=1\0')
        cpus = {901: {3}, 902: {3}, 903: {2}}
        policies = {901: 0, 902: 0}
        with patch.multiple(os, create=True, sched_getaffinity=cpus.__getitem__,
                            sched_getscheduler=policies.__getitem__, SCHED_OTHER=0):
            placement = host.scheduler_sample(scheduler, candidate, argv)
            assert set(placement['threads']) == {'901', '902'}
            assert placement['app_cpus'] == [2, 4]
            for tid in (901, 902):
                policies[tid] = 2
                rejects(host.scheduler_sample, scheduler, candidate, argv, placement)
                policies[tid] = 0
                cpus[tid] = {2, 3}
                rejects(host.scheduler_sample, scheduler, candidate, argv, placement)
                cpus[tid] = {3}
            for value in (b'CALADAN_SHARE_CONTROL=0\0',
                          b'CALADAN_SHARE_CONTROL=1\0CALADAN_SHARE_CONTROL=1\0'):
                environ.write_bytes(value)
                rejects(host.scheduler_sample, scheduler, candidate, argv, placement)
            environ.write_bytes(b'CALADAN_SHARE_CONTROL=1\0')
            fake_task(scheduler / 'task/902', ticks=98)
            rejects(host.scheduler_sample, scheduler, candidate, argv, placement)
            fake_task(scheduler / 'task/902')
            live_exe.unlink()
            live_exe.symlink_to(base)
            rejects(host.scheduler_sample, scheduler, candidate, argv, placement)
            live_exe.unlink()
            live_exe.symlink_to(candidate)

            proc = host.PROC / '903'
            child = SimpleNamespace(pid=903)
            user = SimpleNamespace(pw_uid=1000)
            phase = {'boot': host.BOOT, 'modules': ['ksched'], 'ipv4': [],
                     'iokernel': {'pid': 901, 'placement': placement}}
            admitted = worker.scheduler(host, phase)
            stock_stat = worker.proc_stat(host, scheduler)
            assert (admitted['user_ticks'], admitted['system_ticks']) == (123, 45)
            assert {key: admitted[key] for key in stock_stat} == stock_stat
            receipt = {'child': {'start_ticks': 97}, 'scheduler': admitted, 'argv': ['fixture'],
                       'software': {'files': {'runtime': {
                           'path': str(candidate), **host.file_identity(candidate)}}}}
            proc.mkdir()
            (proc / 'exe').symlink_to(candidate)
            (proc / 'cmdline').write_bytes(b'fixture\0')
            (proc / 'status').write_text('Uid: 1000 1000 1000 1000\nGid: 1000 1000 1000 1000\n')
            (proc / 'maps').write_text('fixture maps')

            def verify_maps(*args):
                cpus[903] = {4}
                fake_task(proc, cpu=4)
                fake_task(scheduler, user_ticks=147, system_ticks=62)
                return {'witness': 'verified'}

            worker.verify_maps = verify_maps
            host.child_exited = lambda _: False
            fake_task(proc, cpu=2)
            sample = worker.live_sample(host, child, proc, receipt, {}, user)
            assert sample['worker_before']['cpu'] == 2 and sample['cpus_before'] == [2]
            assert sample['worker']['cpu'] == 4 and sample['cpus'] == [4]
            live_scheduler = sample['scheduler']
            assert (live_scheduler['user_ticks'], live_scheduler['system_ticks']) == (147, 62)
            assert live_scheduler['pid'] == admitted['pid'] == 901
            assert live_scheduler['start_ticks'] == admitted['start_ticks'] == 97
            fake_task(scheduler, ticks=98, user_ticks=151, system_ticks=67)
            fake_task(scheduler / 'task/901', ticks=98)
            rejects(worker.scheduler, host, phase)
            rejects(worker.live_sample, host, child, proc, receipt, {}, user)
            fake_task(scheduler, user_ticks=147, system_ticks=62)
            fake_task(scheduler / 'task/901')
            cpus[903] = {2, 4}
            rejects(worker.live_sample, host, child, proc, receipt, {}, user)
            cpus[903] = {4}
            fake_task(proc, cpu=3)
            rejects(worker.live_sample, host, child, proc, receipt, {}, user)
            fake_task(proc, cpu=4, ticks=98)
            rejects(worker.live_sample, host, child, proc, receipt, {}, user)

        witness = b'CPU 02| <5> started control server on port 46\n'
        assert 'control' in worker.registration(witness)
        assert 'control' in worker.registration(witness.replace(b'02',b'04'))
        rejects(worker.registration,witness+witness.replace(b'02',b'03'))
        assert "registered = registration(captured)" in files['guest_file_shared_10.py']
        assert "registration(captured)\n        work = parse_work(" in files['guest_file_shared_10.py']
        check_foreground_service(files['host_shared.py'], host, root, placement)
        check_start_path(files['start_shared.py'], host, root, candidate, placement)

    print('shared IAS placement, identity, accounting, worker drift and rollback fixtures passed')


if __name__ == '__main__':
    main()
