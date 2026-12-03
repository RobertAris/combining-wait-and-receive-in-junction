"""Independent signed, block-matched expectations for the secondary wrapper contrast."""
import csv
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

METRICS = ('guest_cpu_us_per_request', 'runtime_cpu_us_per_request',
           'iokernel_cpu_us_per_request', 'p99_us', 'achieved_rps')
CONDITION = ('size', 'registered', 'active', 'rate')
PROGRAM = Path(__file__).with_name('compare_wrapper.py')

def emit(path, rows):
    with path.open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)

with tempfile.TemporaryDirectory() as temp:
    study = Path(temp)/'qs-grid'
    analysis = study/'analysis'
    analysis.mkdir(parents=True)
    out = Path(temp)/'summary.json'
    cases, runs, pairs = [], [], []
    for active, accepted in ((1, 5), (16, 3), (64, 0)):
        for block in range(1, 6):
            common = dict(size=64, registered=64, active=active, rate=1000, block=block)
            # Native-minus-wrapper in block order is [5,-4,0,9,-3], median zero.
            # Native and wrapper marginal medians differ by one in the complete setting.
            wrapper = [10, 25, 30, 12, 20][block-1]
            native = [15, 21, 30, 21, 17][block-1]
            for variant, value in [('direct', 40), ('native', native), ('wrapper', wrapper)]:
                case = dict(**common, variant=variant, id=f'{active}-{block}-{variant}', warmup=5, count=30)
                cases.append(case)
                valid = block <= accepted or variant != 'native'
                runs.append(dict(**case, valid=str(valid), pairing_reason='' if block <= accepted else 'invalid triplet',
                                 **{m: value if valid else '' for m in METRICS}))
                if block <= accepted and variant != 'direct':
                    pairs.append(dict(**common, direct_id=f'{active}-{block}-direct', variant=variant,
                                      variant_id=case['id'], **{m+'_delta_vs_direct': value-40 for m in METRICS}))
    files = [study/'study.json', analysis/'runs.csv', analysis/'paired.csv']
    files[0].write_text(json.dumps(dict(reps=5, cases=cases)))
    emit(files[1], runs[::-1])
    emit(files[2], pairs[::-1])
    def call():
        return subprocess.run([sys.executable, PROGRAM, study, out], capture_output=True)
    result = call()
    assert result.returncode == 0, result.stderr
    saved = out.read_bytes()
    result = json.loads(saved)
    assert result['planned_settings'] == 3 and result['complete_settings'] == 1
    assert result['input_sha256'] == {str(p.relative_to(study)):hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    cells = {row['active']:row for row in result['settings']}
    for active, count in ((1, 5), (16, 3), (64, 0)):
        assert cells[active]['blocks'] == list(range(1, count+1))
        for metric in METRICS:
            values = [5, -4, 0, 9, -3][:count]
            info = cells[active]['metrics'][metric]
            assert info['block_deltas'] == values
            assert info['median'] == (0 if count else None)
            assert info['min'] == (min(values) if count else None) and info['max'] == (max(values) if count else None)
            assert result['signs'][metric] == dict(lower=0, equal=1, higher=0)
    assert call().returncode != 0 and out.read_bytes() == saved
    out.unlink()
    wrong = [dict(row) for row in pairs]
    wrong[0]['direct_id'] = '16-1-direct'
    for damaged in (wrong, pairs + [pairs[0]], pairs[1:]):
        emit(files[2], damaged)
        assert call().returncode != 0 and not out.exists()
    files[0].write_text(json.dumps(dict(reps=5, seed=23, generator='c-poll-v1', cases=cases)))
    for field in ('seed','library_sha256','pacing','count'):
        enriched = [{**r, 'seed':23, 'generator':'c-poll-v1', 'library_sha256':'a'*64, 'pacing':'spin'}
                    for r in runs]
        links = [{**r, 'seed':23, 'generator':'c-poll-v1', 'library_sha256':'a'*64, 'pacing':'spin'}
                 for r in pairs]
        for r in [*enriched, *links]:
            if r['active']==1 and r['block']==5:
                r[field]={'seed':31,'library_sha256':'b'*64,'pacing':'other','count':31}[field]
            if field=='count':
                r.setdefault('count',30)
        emit(files[1], enriched);emit(files[2], links)
        assert call().returncode!=0 and not out.exists(), field
    complete = dict(reps=5, seed=23, cases=cases)
    for fault in ('default_python','seed_only_in_pairs','blank_compiled_sha','missing_both_links'):
        for_schedule = complete.copy()
        is_compiled = fault in ('default_python','blank_compiled_sha')
        if fault == 'blank_compiled_sha':
            for_schedule['generator']='c-poll-v1'
        files[0].write_text(json.dumps(for_schedule))
        gen = 'c-poll-v1' if is_compiled else 'python'
        lib = 'a'*64 if fault=='default_python' else ''
        rr = [{**r,'generator':gen,'library_sha256':lib} for r in runs]
        pp = [{**r,'generator':gen,'library_sha256':lib,'seed':23} for r in pairs]
        if fault=='seed_only_in_pairs':pp[0]['seed']=77
        if fault=='missing_both_links':pp=[r for r in pp if (r['active'],r['block'])!=(1,1)]
        emit(files[1],rr);emit(files[2],pp)
        assert call().returncode!=0 and not out.exists(),fault
print('Coverage, block deltas, immutable output, treatment/seed joins, nonempty compiled SHA and absent accepted links passed.')
