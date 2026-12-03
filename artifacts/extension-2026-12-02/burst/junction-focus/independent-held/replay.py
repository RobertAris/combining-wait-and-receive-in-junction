"""Offline independent replay for the fixed Junction placement comparison."""
import csv
from datetime import datetime
from collections import Counter
import hashlib
import io
import json
from math import comb
from pathlib import Path
from random import Random
from statistics import fmean
import sys
import tarfile

root = Path('artifacts/extension-2026-12-02/burst')
focus = root / 'junction-focus'

def read(path):
    return json.loads(path.read_bytes())

def digest(data):
    return hashlib.sha256(data).hexdigest()

def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()

def load_archive(path, names):
    with tarfile.open(path, 'r:gz') as tar:
        return {name: tar.extractfile('./' + name).read() for name in names}

def jsonl(data):
    return [json.loads(line) for line in data.splitlines()]

def unique_pin(source, suffix):
    values = {d for p, d in source.items() if p.endswith(suffix)}
    assert len(values) == 1, suffix
    return values.pop()

def placement(scheduler, expected, shared, live=False):
    assert scheduler['cpu'] == 3
    if 'argv' in scheduler:
        assert scheduler['argv'] == expected
    else:
        assert live and not shared
    if 'affinities' in scheduler:
        affinity = scheduler['affinities']
    elif 'threads' in scheduler:
        affinity = {tid: task['cpus'] for tid, task in scheduler['threads'].items()}
    else:
        return
    assert len(affinity) >= 2 and str(scheduler['pid']) in affinity
    assert all(cpus == [3 if shared or tid == str(scheduler['pid']) else 2]
               for tid, cpus in affinity.items())
    if shared:
        assert scheduler['env'] == 'CALADAN_SHARE_CONTROL=1'
        assert scheduler['app_cpus'] == [2, 4]

def worker(case, shared, argv, scheduler_hash, build, runtime_hash):
    path = root / 'ias/guests' / case
    assert read(path / 'exit.json') == {'status': 0, 'remote_directory': True}
    cmd = read(path / 'command.json')
    expected_helper = 'guest_file_shared_1.py' if shared else 'guest_file_hw_1.py'
    assert cmd[-3].endswith('/' + expected_helper) and cmd[-2:] == [case, '8']
    archive = path / 'evidence.tar.gz'
    files = load_archive(archive, ['receipt.json', 'samples.jsonl', 'work.csv', 'runtime.config', 'guest.log'])
    receipt = json.loads(files['receipt.json'])
    assert receipt['id'] == case and receipt['seconds'] == 8 and receipt['boot'] == build['boot']
    assert receipt['ok'] and receipt['reason'] == 'child_exit' and receipt['returncode'] == 0
    assert not receipt['signal'] and not receipt.get('cleanup_error')
    assert receipt['argv'][-3].endswith('/verified_compress_stream') and receipt['argv'][-2:] == ['8', '-']
    assert receipt['phase']['iokernel']['sha256'] == scheduler_hash
    assert receipt['software']['files']['runtime']['sha256'] == runtime_hash
    placement(receipt['scheduler'], argv, shared)
    assert receipt['phase']['iokernel']['pid'] == receipt['scheduler']['pid']
    assert receipt['mapped']['worker']['sha256'] == build['elf']
    assert receipt['mapped']['zlib']['sha256'] == unique_pin(build['pins'], '/libz.so.1')
    config = dict(line.split(maxsplit=1) for line in files['runtime.config'].decode().splitlines())
    assert config == {'host_addr': '10.10.1.3', 'host_netmask': '255.255.255.0',
                      'host_gateway': '10.10.1.2', 'runtime_kthreads': '1',
                      'runtime_spinning_kthreads': '0', 'runtime_guaranteed_kthreads': '0',
                      'runtime_priority': 'be', 'runtime_qdelay_us': '1',
                      'runtime_quantum_us': '0', 'enable_directpath': 'qs'}
    assert receipt['runtime_config_sha256'] == digest(files['runtime.config'])
    assert receipt['registration']['address'].endswith('10.10.1.3')
    log, work = files['guest.log'], files['work.csv']
    assert receipt['guest_log']['sha256'] == digest(log) and receipt['guest_log']['size'] == len(log)
    assert receipt['output']['sha256'] == receipt['work']['sha256'] == digest(work)
    assert receipt['output']['size'] == len(work) and work in log
    rows = [tuple(map(int, line)) for line in list(csv.reader(io.StringIO(work.decode())))[1:]]
    first, last = rows[0], rows[-1]
    assert all(r[2] * 65536 == r[3] for r in rows)
    assert all(a[0] < b[0] and all(x <= y for x, y in zip(a[1:], b[1:])) for a, b in zip(rows, rows[1:]))
    assert first[2:] == (0, 0, 0) and last[2] > 0
    assert [line for line in log.splitlines() if line.startswith(b'verified_compress version=1 ')] == [
        f'verified_compress version=1 zlibVersion={receipt["work"]["zlib_version"]} completed_units={last[2]}'.encode()]
    assert receipt['work']['rows'] == len(rows)
    assert [receipt['work'][k] for k in ('units', 'verified_bytes', 'compressed_bytes')] == list(last[2:])
    start, end = (receipt[k] for k in ('launch_host_ns', 'exit_host_ns'))
    assert receipt['host_span_ns'] == min(end, receipt.get('empty_proc_read', {}).get('host_ns', end)) - start
    assert receipt['work']['guest_sample_span_ns'] == last[0] - first[0]
    assert receipt['work']['guest_thread_cpu_span_ns'] == last[1] - first[1]
    assert 8e9 <= last[0] - first[0] <= end - start + 6_000_000
    samples = jsonl(files['samples.jsonl'])
    times = [s['host_ns'] for s in samples]
    assert times == sorted(set(times)) and len(times) >= 3
    lo, hi = (receipt[k] for k in ('first_verified_ready_host_ns', 'last_live_host_ns'))
    assert start <= lo == times[0] < times[-1] == hi <= end
    for s in samples:
        assert s['worker']['pid'] == receipt['child']['pid']
        assert s['worker']['start_ticks'] == receipt['child']['start_ticks']
        assert s['scheduler']['pid'] == receipt['scheduler']['pid']
        assert s['scheduler']['start_ticks'] == receipt['scheduler']['start_ticks']
        assert s['cpus'] == [s['worker']['cpu']] and s['cpus'][0] in ([2, 4] if shared else [4])
        placement(s['scheduler'], argv, shared, live=True)
    return dict(units=last[2], verified_bytes=last[3], compressed_bytes=last[4],
                host_mib_s=last[3] * 1e9 / ((end - start) * 2**20),
                guest_mib_s=last[3] * 1e9 / ((last[0] - first[0]) * 2**20),
                earlier_observation_mib_s=last[3] * 1e9 / (receipt['host_span_ns'] * 2**20),
                observed_exit=receipt['exit_observation'], earlier_observation_seconds=receipt['host_span_ns']/1e9,
                guest_cpu_seconds=(last[1] - first[1]) / 1e9,
                interval=[start, end], live_interval=[lo, hi], launch_wall=receipt['launch_wall'],
                archive_sha256=sha(archive), scheduler_pid=receipt['scheduler']['pid'],
                cpus=dict(Counter(s['cpus'][0] for s in samples)))

def candidate_phase(path, scheduler_hash, argv, pid):
    assert path['iokernel']['sha256'] == scheduler_hash and path['iokernel']['pid'] == pid
    placement(path['iokernel']['placement'], argv, True)

def service(epoch, shared, argv, scheduler_hash, pins, build, w):
    path = root / 'services' / epoch
    ready = read(path / 'verified-server.json')
    end = read(path / 'controller-end.json')
    assert end['ready'] and end['exit'] == 0 and not end['issues'] and not end['error']
    assert ready['instance'] == epoch and ready['threads'] == 1 and ready['port'] == 44141
    assert ready['stack'] == 'junction' and ready['boot'] == build['boot']
    archive = path / 'host.tar.gz'
    files = load_archive(archive, ['launch.json', 'verified-server.json', 'task-samples.jsonl'])
    launch = json.loads(files['launch.json'])
    assert json.loads(files['verified-server.json']) == ready
    assert launch['argv'] == ready['argv'] and launch['scheduler_argv'] == ready['scheduler_argv'] == argv
    assert launch['launch_token'] == ready['launch_token']
    mode = 'shared' if shared else 'hw50'
    assert ready['argv'][1].endswith('/foreground-' + mode + '.config')
    assert ready['argv'][0].endswith('/baseline/build/junction/junction_run')
    config_path = focus / ('shared-install' if shared else 'inputs') / ('foreground-' + mode + '.config')
    assert ready['config_text'] == launch['config_text'] == config_path.read_text()
    assert ready['phase']['iokernel']['sha256'] == scheduler_hash
    assert ready['phase']['iokernel']['pid'] == w['scheduler_pid']
    if shared:
        for receipt in (ready, launch):
            candidate_phase(receipt['phase'], scheduler_hash, argv, w['scheduler_pid'])
    for key, pin in pins.items():
        assert ready[key] == launch[key] == pin, (key, ready[key])
    lo, hi = w['live_interval']
    samples = [s for s in jsonl(files['task-samples.jsonl']) if lo < s['monotonic_ns'] < hi]
    assert len(samples) >= 3
    cores = Counter()
    for s in samples:
        assert s['pid'] == ready['pid'] and list(s['threads']) == [str(ready['pid'])]
        task, = s['threads'].values()
        cpu = int(task['stat'].rsplit(')', 1)[1].split()[36])
        assert task['cpus'] == [cpu]
        assert cpu in ([2, 4] if shared else [4])
        if shared:
            assert s['scheduler']['pid'] == w['scheduler_pid']
            placement(s['scheduler'], argv, True, live=True)
        cores[cpu] += 1
    return ready, dict(foreground_overlap_cpus=cores, archive_sha256=sha(archive))

def make_schedule(seed):
    rng = Random(seed)
    lines = [b'ordinal\tcycle\tarm\tposition\tconn\toffset_ns\tkey\n']
    for i in range(96000):
        cycle, pos = divmod(i, 8)
        lines.append(f'{i}\t{cycle}\tA\t{pos+1}\t{cycle%2}\t{cycle*2_000_000+pos*100_000}\t{rng.randrange(64)}\n'.encode())
    return b''.join(lines)

def observed(case, seed, schedule, schedule_hash, client_hash, ready, sealed):
    d = root / 'capacity' / case
    for name, expected in read(d / 'digests.json').items():
        assert Path(name).name == name and sha(d / name) == expected
    assert (d / '0.tsv').read_bytes() == schedule
    receipt = read(d / 'group-result.json')
    assert receipt['sha256'] == client_hash and receipt['boot'] == '02ba7db3-2e78-4005-91de-e9711f73217c'
    assert receipt['reason'] == 'completed' and receipt['started_children'] == 1
    assert receipt['exits'] == [0] and receipt['signal'] is None and receipt['error'] is None
    assert receipt['start_wall_ns'] < receipt['end_wall_ns']
    assert sealed is None or receipt['start_wall_ns'] > sealed
    cutoff = int(datetime.fromisoformat('2026-12-03T07:30:00-05:00').timestamp() * 1e9)
    assert receipt['end_wall_ns'] < cutoff
    item, = receipt['items']
    assert item['cpu'] == 8 and item['port'] == 44141
    assert item['schedule_sha256'] == schedule_hash and item['schedule'].endswith('/' + schedule_hash + '.tsv')
    assert read(d / 'group.json')['items'] == receipt['items']
    trial = read(d / 'trial.json')
    assert (trial['seed'], trial['rate'], trial['phase'], trial['role'], trial['client_exit'], trial['compressor']) == (
        seed, 4000, 'sync', 'isolated', 0, None)
    assert trial['services'] == [{'port': 44141, 'raw': '0.csv', 'schedule': '0.tsv'}]
    provenance = read(d / 'provenance.json')
    assert provenance['client'] == 'client_group.py'
    assert sealed is None or provenance['start_unix'] > sealed / 1e9
    epoch = root / 'services' / ready['instance']
    assert provenance['services'] == [dict(port=44141, epoch=str(epoch.relative_to(root)),
                                          pid=ready['pid'], receipt_sha256=sha(epoch / 'verified-server.json'))]
    counts = read(d / 'counts.json')
    before, after = counts['before'], counts['after']
    assert counts['n'] == 96000 and before['pid'] == after['pid']
    assert before['version'] == after['version'] == '1.6.24'
    assert [int(after[key]) - int(before[key]) for key in ('cmd_get', 'get_hits', 'get_misses', 'evictions')] == [96000, 96000, 0, 0]
    assert not any((d / f).exists() for f in ('ias-before.json', 'runtime-before.json', 'count-discrepancy.json'))
    assert not (focus / 'traces' / case).exists()
    raw_rows = (d / '0.csv').read_bytes().splitlines()
    assert raw_rows[0] == (schedule.split(b'\n', 1)[0].replace(b'\t', b',')
                          + b',intended_ns,release_ns,write_ns,completion_ns,status')
    origin = receipt['origin_ns']
    prev = [[0, 0], [0, 0]]
    records = []
    for expected, line in zip(schedule.splitlines()[1:], raw_rows[1:], strict=True):
        fields = line.split(b',')
        assert fields[:7] == expected.split(b'\t')
        i, r, w, c = map(int, fields[7:11])
        assert len(fields) == 12 and i == origin + int(fields[5])
        conn = int(fields[4])
        assert i <= r <= w <= c and r >= prev[conn][0] and c >= prev[conn][1]
        assert fields[11] == b'ok'
        prev[conn] = [w, c]
        records.append((i, r, w, c, int(fields[3]) == 1))
    assert len(records) == 96000
    assert max(r[3] for r in records) < records[-1][0] + 2_000_000_000
    return trial, receipt, records

def clock_bounds(clock):
    packets = clock['before'], clock['after']
    joined = {host: packets[0][host] + packets[1][host] for host in ('client', 'server')}
    for rows in joined.values():
        assert all(x['mac_before'] <= x['mac_after'] for x in rows)
        assert all(x['mac_after'] <= y['mac_before'] and x['remote'] < y['remote'] for x, y in zip(rows, rows[1:]))
    window = (max(v[-1]['mac_after'] for v in packets[0].values()),
              min(v[0]['mac_before'] for v in packets[1].values()))
    assert window[0] < window[1]

    def mapped(t, phase):
        def intersect(rows, widening):
            bounds = [(x['remote'] - x['mac_after'] - widen, x['remote'] - x['mac_before'] + widen)
                      for x, widen in zip(rows, widening, strict=True)]
            lo = max(a for a, _ in bounds)
            hi = min(b for _, b in bounds)
            assert lo <= hi
            return lo, hi
        rows = clock[phase]['client']
        lo, hi = intersect(rows, [(abs(t - x['remote']) + 1998)//1999 for x in rows])
        mac_lo, mac_hi = t - hi, t - lo
        assert window[0] <= mac_lo <= mac_hi <= window[1]
        rows = clock[phase]['server']
        drift = [(max(abs(mac_lo - x['mac_after']), abs(mac_hi - x['mac_before'])) + 1999)//2000 for x in rows]
        lo, hi = intersect(rows, drift)
        return mac_lo + lo, mac_hi + hi
    return mapped

def thresholds(trial, records, w):
    project = clock_bounds(trial['clock'])
    lo, hi = w['live_interval']
    left, right = records[0][0], max(r[3] for r in records)
    server = project(records[0][2], 'before')[1], project(records[-1][2], 'after')[0]
    assert server[0] < w['interval'][0] < w['interval'][1] < server[1]
    def boundary(passes):
        low, high = left, right + 1
        while low < high:
            mid = (low + high)//2
            if passes(mid):
                high = mid
            else:
                low = mid + 1
        return low
    start = boundary(lambda t: project(t, 'before')[0] >= lo + 1_000_000)
    stop = boundary(lambda t: project(t, 'after')[1] > hi - 1_000_000)
    end = boundary(lambda t: project(t, 'after')[1] > hi)
    assert left < start < stop <= end < right
    return start, stop, end, server

def metrics(records, nominal, cut=None):
    n = len(records)
    failed = sum(cut is not None and v[3] >= cut for v in records)
    def p99(which):
        values = sorted(c - i if cut is None or c < cut else float('inf')
                        for i, _, _, c, _ in which)
        return values[(99 * len(values) + 99)//100 - 1] / 1000
    first = [v for v in records if v[4]]
    first_p99 = p99(first)
    all_p99 = p99(records)
    r = sum(0 <= v[1] - v[0] <= 10_000 for v in first)/len(first)
    w = sum(0 <= v[2] - v[0] <= 10_000 for v in first)/len(first)
    throughput = (n - failed)/max(nominal, (max(v[3] for v in records) - records[0][0])/1e9)
    passed = failed == 0 and max(first_p99, all_p99) <= 200 and min(r, w) >= .99 and throughput >= 3920
    return dict(n=n, first_n=len(first), first_p99_us=first_p99, all_p99_us=all_p99,
                release_pacing=r, write_pacing=w, failed=failed, achieved_rps=throughput,
                gate=passed)

def audit(plan_name, blocks, sealed=None):
    plan_path = focus / 'plans' / f'{plan_name}.json'
    plan = read(plan_path)
    plan_hash = sha(plan_path)
    base, candidate = 'hw50be1', 'sharedbe1'
    assert plan['name'] == plan_name and plan['reference'] == base and plan['output'] == 'file'
    assert plan['stage'] == ('held' if sealed is not None else 'calibration')
    assert set(blocks) == {r['block'] for r in plan['cells']}
    spec = read(focus / 'share-profile.json')
    argv = spec['argv']
    assert spec['label'] == base and spec['base_mode'] == 'hw50' and spec['qdelay'] == 50 and spec['be_delay'] == 1
    assert argv[1:] == ['ias', 'nobw', 'noht', 'noidlefastwake', 'numanode', '-1', '2,3,4', 'nicpci', '0000:41:00.0']
    assert spec['cpu_ids'] == [2, 3, 4] and spec['application_cpus'] == [2, 4]
    assert sha(focus / 'shared-build/iokerneld') == spec['digest']
    for name, expected in spec['pins'].items():
        assert sha(focus / 'shared-install' / name) == expected
    pin = read(root / 'server-software.json')
    stock_path, = [p for p in pin if p.endswith('/baseline/lib/caladan/iokerneld')]
    pins = dict(runtime_sha256=unique_pin(pin, '/baseline/build/junction/junction_run'),
                server_elf_sha256=unique_pin(pin, '/service-bin/usr/bin/memcached'),
                libevent_sha256=unique_pin(pin, '/libevent-2.1.so.7.0.1'))
    worker_build = read(root / 'ias/build-receipt.json')
    client_hash = unique_pin(read(root / 'client-software.json'), '/mc_coordinated')
    manifest = read(focus / f'{plan_name}-cells.json')
    expected_manifest = []
    entries = []
    client_last = client_wall_last = 0
    seed_prefix = 78100 if sealed is not None else 77700
    for block in blocks:
        expected_seed = seed_prefix + block
        matched = [cell for cell in plan['cells'] if cell['block'] == block]
        expected_labels = [base, candidate]
        if sealed is not None and block % 2 == 0:
            expected_labels.reverse()
        assert [x['label'] for x in matched] == expected_labels
        schedule = make_schedule(expected_seed)
        schedule_hash = digest(schedule)
        for cell in matched:
            label = cell['label']
            shared = label == candidate
            mode = 'shared' if shared else 'hw50'
            assert cell == dict(label=label, mode=mode, be_delay=1, block=block, seed=expected_seed, rate=4000)
            flag_order = (False, True) if block % 2 else (True, False)
            epoch = f'jf-{plan_name}-b{block}-{label}'
            actual_argv = argv if shared else [stock_path, *argv[1:]]
            expected_sha = spec['digest'] if shared else pin[stock_path]
            args = (shared, actual_argv, expected_sha, worker_build, pins['runtime_sha256'])
            co = worker(epoch + '-co', *args)
            dedicated = worker(epoch + '-ded', *args)
            assert co['scheduler_pid'] == dedicated['scheduler_pid']
            assert sealed is None or min(co['launch_wall'], dedicated['launch_wall']) > sealed/1e9
            assert (dedicated['interval'][1] < co['interval'][0] if block % 2
                    else co['interval'][1] < dedicated['interval'][0])
            ready, place = service(epoch, shared, actual_argv, expected_sha, pins, worker_build, co)
            seen = {}
            case_rows = []
            for flag in flag_order:
                case = epoch + ('-co' if flag else '-alone')
                trial, receipt, rows = observed(case, expected_seed, schedule, schedule_hash,
                                                client_hash, ready, sealed)
                assert client_last < rows[0][0] <= rows[0][1]
                assert client_wall_last < receipt['start_wall_ns']
                client_last = max(r[3] for r in rows)
                client_wall_last = receipt['end_wall_ns']
                case_rows.append((case, flag, trial, receipt, rows))
                expected_manifest.append(dict(case=case, epoch=epoch, co=flag, stage=plan['stage'],
                                              block=block, mode=mode, treatment=label, rate=4000, seed=expected_seed,
                                              ded=epoch+'-ded', be_delay=1, output='file', plan_sha256=plan_hash))
            co_case = next(x for x in case_rows if x[1])
            start, stop, end, common = thresholds(co_case[2], co_case[4], co)
            case_spans = []
            for _, _, trial, _, rows in case_rows:
                project = clock_bounds(trial['clock'])
                case_spans.append((project(rows[0][0], 'before')[0],
                                   project(max(r[3] for r in rows), 'after')[1]))
            all_cases_span = [min(s[0] for s in case_spans), max(s[1] for s in case_spans)]
            assert (dedicated['interval'][1] < all_cases_span[0] if block % 2
                    else all_cases_span[1] < dedicated['interval'][0])
            indices = [i for i, v in enumerate(co_case[4]) if start <= v[0] < stop]
            assert len(indices) >= 1000
            for case, flag, trial, receipt, rows in case_rows:
                full = metrics(rows, 24)
                subset = metrics([rows[i] for i in indices], len(indices)/4000, end if flag else None)
                seen['co' if flag else 'alone'] = dict(case=case, full=full, overlap=subset,
                                                       origin=receipt['origin_ns'], start_wall_ns=receipt['start_wall_ns'],
                                                       max_completion_ns=max(r[3] for r in rows))
            entries.append(dict(block=block, role='candidate' if shared else 'stock', seed=expected_seed,
                                order='AB' if matched[0]['label'] == base else 'BA', schedule_sha256=schedule_hash,
                                qualified=all(row['full']['gate'] and row['overlap']['gate'] for row in seen.values()),
                                co=co, dedicated=dedicated, request_metrics=seen, placement=place,
                                overlap_bounds_client_ns=[start, stop, end], common_service_host_interval_ns=common,
                                dedicated_order_margin_ns=(all_cases_span[0]-dedicated['interval'][1] if block%2
                                                           else dedicated['interval'][0]-all_cases_span[1])))
    assert manifest == expected_manifest
    return entries

def infer(entries, rate='host_mib_s'):
    pairs = []
    for block in sorted({r['block'] for r in entries}):
        stock, = [r for r in entries if r['block'] == block and r['role'] == 'stock']
        cand, = [r for r in entries if r['block'] == block and r['role'] == 'candidate']
        baseline, candidate, denominator = (r[rate] for r in (stock['co'], cand['co'], stock['dedicated']))
        absolute = candidate - baseline
        pairs.append(dict(block=block, order=stock['order'], seed=stock['seed'],
                          stock_mib_s=baseline, candidate_mib_s=candidate, stock_dedicated_mib_s=denominator,
                          candidate_dedicated_mib_s=cand['dedicated'][rate],
                          stock_fraction=baseline/denominator, candidate_fraction=candidate/denominator,
                          absolute=absolute, delta=absolute/denominator,
                          stock_qualifies=stock['qualified'], candidate_qualifies=cand['qualified']))
    both = sum(r['stock_qualifies'] and r['candidate_qualifies'] for r in pairs)
    deltas = [r['delta'] for r in pairs]
    n = len(deltas)
    positive = sum(d > 0 for d in deltas)
    negative = sum(d < 0 for d in deltas)
    samples = Random(20261203)
    boot = sorted(fmean(samples.choices(deltas, k=n)) for _ in range(100_000))
    lo, hi = boot[2499], boot[97499]
    sign = min(1., 2 * sum(comb(positive+negative, k) for k in range(min(positive, negative)+1)) / (2**(positive+negative)))
    return dict(pairs=pairs, mean_delta=fmean(deltas), paired_percentile_ci=[lo, hi],
                mean_absolute_mib_s=fmean(r['absolute'] for r in pairs), sign_p=sign, passing_pairs=both,
                deployment_positive=n == both == 10 and lo >= .10)

def main(which, out):
    if which == 'held':
        verdict = focus / 'shareh1-verdict.json'
        campaign = root / 'campaigns/focus-placement-held-1796278724156850000.json'
        assert verdict.is_file() or campaign.is_file(), 'Outcome custody embargo remains active'
        if campaign.is_file():
            campaign_record = read(campaign)
            assert campaign_record['task'] == 'focus-placement-held' and 'exit' in campaign_record
            assert campaign_record['end'] > campaign_record['start']
        lock = read(focus / 'plans/shareh1-selection.json')
        assert lock['stage'] == 'held' and lock['rate'] == 4000 and lock['threshold'] == .10
        assert lock['stock'] == dict(label='hw50be1', mode='hw50', be_delay=1)
        assert lock['candidate'] == dict(label='sharedbe1', mode='shared', be_delay=1)
        assert lock['plan_sha256'] == sha(focus / 'plans/shareh1.json')
        for name, expected in lock['evidence'].items():
            assert sha(focus / name) == expected
        entries = audit('shareh1', range(1, 11), lock['sealed_unix_ns'])
    elif which == 'calibration':
        entries = audit('sharecal', range(7, 10))
    else:
        raise ValueError(which)
    info = dict(entries=entries, inference=infer(entries),
                earlier_exit_sensitivity=infer(entries, rate='earlier_observation_mib_s'),
                guest_window_sensitivity=infer(entries, rate='guest_mib_s'))
    Path(out).write_text(json.dumps(info, indent=2, allow_nan=False) + '\n')
    print(json.dumps(info['inference'], indent=2))

if __name__ == '__main__':
    main(*sys.argv[1:])
