"""Audit recorded Python and compiled triplets, then change one receipt at a time."""
import hashlib
import json
from pathlib import Path
import shlex
import shutil
import sys
import tempfile

import analyze

ARTIFACTS = ['client/requests.csv', 'client/summary.json', 'server/server.log',
             'server/host.json', 'client-resource.txt']


def read(path):
    return json.loads(path.read_bytes())


def put(path, value):
    path.write_text(json.dumps(value) + '\n')


def fingerprint(path):
    return {'bytes': path.stat().st_size, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}


def launch(execution, role):
    records = [record for record in execution['commands'] if record['name'] == role]
    assert len(records) == 1
    return records[0]


def update_launch(execution, role):
    launch(execution, role)['ssh_argv'][-1] = 'exec ' + shlex.join(execution[role + '_argv'])


def exercise(source, engine):
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        study = read(source / 'study.json')
        cases = [case for case in study['cases'] if case['size'] == 64 and case['block'] == 1]
        assert sorted(case['variant'] for case in cases) == ['direct', 'native', 'wrapper']
        study['cases'] = cases
        put(root / 'study.json', study)
        for case in cases:
            relative = Path('runs') / case['id']
            for name in [*ARTIFACTS, 'case.json', 'execution.json', 'ssh-server-uid.stdout.log']:
                dest = root / relative / name
                dest.parent.mkdir(exist_ok=True, parents=True)
                shutil.copyfile(source / relative / name, dest)

        def trial(case):
            metadata, _ = analyze.read_study(root)
            return analyze.Trial(root, metadata, case).analyze()

        def contrasts():
            metadata, _ = analyze.read_study(root)
            return analyze.paired_results([trial(case) for case in cases], metadata)[1]

        for case in cases:
            row = trial(case)
            assert row['valid'] and row['generator'] == engine, row['reason']
        assert len(contrasts()) == 2

        case = next(c for c in cases if c['variant'] == 'direct')
        folder = root / 'runs' / case['id']
        record = folder / 'execution.json'
        original = record.read_bytes()

        def reject(execution):
            put(record, execution)
            row = trial(case)
            assert not row['valid'] and row['reason'], row
            assert not contrasts()
            record.write_bytes(original)

        for name in ARTIFACTS:
            execution = read(record)
            execution['artifacts'][name]['sha256'] = '0' * 64
            reject(execution)
        attributes = [('client', 'returncode', 9), ('server', 'error', 'lost transport')]
        for role, field, value in attributes:
            execution = read(record)
            launch(execution, role)[field] = value
            reject(execution)
        for index, value in [(-2, 'guest@different.invalid'), (-4, '2222')]:
            execution = read(record)
            argv = launch(execution, 'client')['ssh_argv']
            assert argv[-3] == '--' and argv[-5] == '-p'
            argv[index] = value
            reject(execution)
        execution = read(record)
        execution['plan']['id'] = 'wrong'
        reject(execution)

        execution = read(record)
        argv = execution['server_argv']
        arg = argv.index('--network-pid') + 1
        argv[arg] = str(int(argv[arg]) + 1)
        update_launch(execution, 'server')
        reject(execution)

        host = folder / 'server/host.json'
        before_host = host.read_bytes()
        target = '/baseline/build/junction/junction_run'
        replacement = '/native/build/junction/junction_run'
        execution = read(record)
        for parent in (execution, execution['plan']):
            argv = parent['server_argv']
            assert any(target in token for token in argv)
            parent['server_argv'] = [token.replace(target, replacement) for token in argv]
        update_launch(execution, 'server')
        data = read(host)
        data['command'] = [token.replace(target, replacement) for token in data['command']]
        put(host, data)
        execution['artifacts']['server/host.json'] = fingerprint(host)
        reject(execution)
        host.write_bytes(before_host)

        summary = folder / 'client/summary.json'
        before_summary = summary.read_bytes()
        for status in ('idle_eof', 'missing_ack'):
            data = read(summary)
            data['phases']['teardown'] = {'status': status}
            put(summary, data)
            execution = read(record)
            execution['artifacts']['client/summary.json'] = fingerprint(summary)
            reject(execution)
        summary.write_bytes(before_summary)

        resource = folder / 'client-resource.txt'
        before = resource.read_bytes()
        other_engine = (b'fast_client.py', b'echo_client.py') if engine != 'python' else (b'echo_client.py', b'fast_client.py')
        for old, new in [other_engine, (b'Exit status: 0', b'Exit status: 7')]:
            assert old in before
            resource.write_bytes(before.replace(old, new))
            execution = read(record)
            execution['artifacts']['client-resource.txt'] = fingerprint(resource)
            reject(execution)
        resource.write_bytes(before)

        execution = read(record)
        study.update(purpose='performance', backend='dpdk')
        put(root / 'study.json', study)
        execution['plan']['study'].update(purpose='performance', backend='dpdk')
        reject(execution)
        study.update(purpose='development', backend='tap')
        put(root / 'study.json', study)
        assert trial(case)['valid']

        if engine == 'c-poll-v1':
            summary = folder / 'client/summary.json'
            data = read(summary)
            data['config']['library_sha256'] = 'b' * 64
            put(summary, data)
            execution = read(record)
            execution['artifacts']['client/summary.json'] = fingerprint(summary)
            put(record, execution)
            assert trial(case)['valid'] and not contrasts()
        else:
            # A Python run re-labelled in its headers still has independent launch evidence.
            summary = folder / 'client/summary.json'
            data = read(summary)
            execution = read(record)
            old = '/bench/echo_client.py'
            new = '/bench/fast_client.py'
            script = next(token for token in execution['client_argv'] if token.endswith(old))
            data['config'].update(generator='c-poll-v1', library=str(Path(script).with_name('libwrphase.so')),
                                  library_sha256='a' * 64)
            put(summary, data)
            execution['artifacts']['client/summary.json'] = fingerprint(summary)
            study['generator'] = 'c-poll-v1'
            put(root / 'study.json', study)
            execution['plan']['study']['generator'] = 'c-poll-v1'
            for parent in (execution, execution['plan']):
                parent['client_argv'] = [v.replace(old, new) for v in parent['client_argv']]
            reject(execution)
            update_launch(execution, 'client')
            reject(execution)


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit('usage: check_generator_analysis.py PYTHON_STUDY COMPILED_STUDY')
    exercise(Path(sys.argv[1]), 'python')
    exercise(Path(sys.argv[2]), 'c-poll-v1')
    print('Genuine Python and compiled triplets, transfer hashes, actual launches, resource log and pairing checked.')
