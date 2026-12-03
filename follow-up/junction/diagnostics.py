"""Independent diagnostic epochs for IAS latency, CPU ownership and verified work."""
import argparse
from contextlib import nullcontext
import time

from configs import MODES, OUT, phase
from study import (BG_SECS, PORT, check_live, dump, measure, raw, runtime_counters,
                   service, sha, stats, verified_den, witness)
from trace_window import observation, stage_traces


def quiet(tag, mode, epoch, kind):
    folder = OUT / 'quiet-controls' / tag
    folder.mkdir(parents=True, exist_ok=False)
    receipt = epoch / 'verified-server.json'
    import json
    pid = json.loads(receipt.read_text())['pid']
    identity = dict(epoch=str(epoch.relative_to(raw)), receipt_sha256=sha(receipt), pid=pid)
    before = stats(PORT)
    observer = observation(folder, identity, kind) if kind in ('switches', 'sample') else nullcontext()
    with observer:
        dump(folder / 'runtime-before.json', runtime_counters())
        worker = verified_den(tag, mode)
        dump(folder / 'worker.json', worker)
        dump(folder / 'runtime-after.json', runtime_counters())
    after = stats(PORT)
    dump(folder / 'cache.json', dict(before=before, after=after, epoch=identity, configured_seconds=BG_SECS))
    if not witness(before, after, 0):
        raise ValueError('background-only control observed external cache traffic')


def run(attempt, modes, kinds, seed, quiet_controls):
    check_live()
    assert attempt.isalnum() and len(attempt) <= 6 and seed in (77707, 77708, 77709)
    assert all(m in MODES for m in modes) and set(kinds) <= {'plain', 'counters', 'switches', 'sample','tcp'}
    if 'tcp' in kinds:
        if quiet_controls:raise ValueError('wire reconstruction requires a measured cache workload')
        from rx_client import stage_capture
        stage_capture()
        stage_traces(tcp=True,modes=modes)
    if {'switches','sample'} & set(kinds):stage_traces(modes=modes)
    records = []
    for mode in modes:
        name = f'jf-diag-{attempt}-{mode}'
        with phase(mode):
            verified_den(name + '-ded', mode)
            with service('junction', name, PORT, seconds=850, junction_profile=mode) as epoch:
                for kind in kinds:
                    tag = name + '-' + kind
                    if quiet_controls and kind != 'plain':
                        quiet(tag + '-quiet', mode, epoch, kind)
                    for co in (False, True):
                        case = tag + ('-co' if co else '-alone')
                        measure(case, mode, epoch, 4000, seed, co, diag=None if kind=='plain' else kind)
                        records.append(dict(case=case, epoch=epoch.name, co=co, rate=4000,
                                            seed=seed, mode=mode, kind=kind, dedicated=name+'-ded'))
                        dump(OUT / ('diag-' + attempt + '.json'), records)
                        print(case, flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('attempt')
    parser.add_argument('--modes', required=True)
    parser.add_argument('--kinds', default='counters')
    parser.add_argument('--seed', type=int, required=True)
    parser.add_argument('--quiet', action='store_true')
    a = parser.parse_args()
    run(a.attempt, a.modes.split(','), a.kinds.split(','), a.seed, a.quiet)
