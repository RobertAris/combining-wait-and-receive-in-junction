"""Exercise the raw-to-figure command in a temporary portable project tree."""
import json
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

source=Path(__file__).resolve().with_name('regenerate_figures.py')
with tempfile.TemporaryDirectory() as temp:
    root=Path(temp)
    for d in ['report','benchmark','raw/first','raw/second']:
        (root/d).mkdir(parents=True,exist_ok=True)
    program=root/'report/regenerate_figures.py'
    shutil.copy2(source,program)
    (root/'benchmark/analyze.py').write_text("""import sys,pathlib
p=pathlib.Path(sys.argv[3]); assert sys.argv[2]=='--output'; p.mkdir()
s=pathlib.Path(sys.argv[1]); assert (s/'study.json').is_file()
if (s/'fail').is_file():sys.exit(13)
for n in ('runs.csv','paired.csv','summary.csv','p99.png','cpu.png','iokernel_cpu.png'):(p/n).write_text(s.name)
""")
    (root/'report/plot_paired_pilot.py').write_text("""import pathlib,sys
p=pathlib.Path(sys.argv[1]); assert p.name=='paired.csv'; pathlib.Path(sys.argv[2]).write_text(p.read_text())
""")
    for n in ['first','second']:(root/'raw'/n/'study.json').write_text('{}')
    manifest=root/'report/figure-studies.json'
    studies=[dict(name='pilot',data='first',paired=True),dict(name='matrix',data='second',paired=False)]
    def invoke(entries,out):
        manifest.write_text(json.dumps(dict(studies=entries)))
        return subprocess.run([sys.executable,str(program),'--data-root',str(root/'raw'),'--manifest',str(manifest),'--output',str(out)],capture_output=True,cwd=temp)
    (root/'report/plot_physical_grid.py').write_text("""import pathlib,sys
p=pathlib.Path(sys.argv[1]); assert p.name=='summary.csv'; pathlib.Path(sys.argv[2]).write_text(p.read_text())
""")
    dest=root/'recreated'
    assert invoke(studies,dest).returncode==0
    for name,raw in (('pilot','first'),('matrix','second')):
        for filename in ['p99.png','cpu.png','iokernel_cpu.png','paired.csv','runs.csv','summary.csv']:
            assert (dest/name/filename).read_text()==raw
    assert (dest/'pilot-paired.pdf').read_text()=='first' and not (dest/'matrix-paired.pdf').exists()

    def queue_steered_study(name):
        study = root/'raw/pair/studies'/name
        study.mkdir(parents=True)
        (study/'study.json').write_text('{}')
        (study.parent.parent/'placement.json').write_text(json.dumps({'server': {'bdf': '0000:41:00.0'}}))
        config = '/pair/server/directpath-qs.config'
        (study/'deployment.json').write_text(json.dumps({'server_config': config}))
        case = 'b1-test'
        log = study/'runs'/case/'server/server.log'
        log.parent.mkdir(parents=True)
        log.write_text(f"loading configuration from '{config}'\ndirectpath enabled\n"
                       "directpath: using pci address from iokernel: 0000:41:00.0\n"
                       "directpath_init: selected queue steering mode\n")
        witness = study/'directpath-witness'/case/'guest.json'
        witness.parent.mkdir(parents=True)
        witness.write_text(json.dumps(dict(study=name, case=case, server_log_sha256=hashlib.sha256(log.read_bytes()).hexdigest())))
        return study, log

    grid, log = queue_steered_study('grid')
    analysis=root/'benchmark/analyze.py'
    with analysis.open('a') as f:f.write("""
if (s/'deployment.json').exists():(p/'runs.csv').write_text(f'id,valid,source\\nb1-test,True,{s.name}\\n')
""")
    entry=dict(name='physical',data='pair/studies/grid',paired=False,grid=True)
    assert invoke([entry],root/'grid-figures').returncode==0
    assert (root/'grid-figures/physical-grid.pdf').read_text()=='grid'
    precision = dict(name='precision', data='pair/studies/grid', paired=True)
    (grid/'study.json').write_text(json.dumps({'purpose':'performance'}))
    (root/'report/plot_physical_precision.py').write_text(
        "import pathlib,sys\np=pathlib.Path(sys.argv[1]); assert p.name=='paired.csv'; "
        "pathlib.Path(sys.argv[2]).write_text('precision '+p.read_text())")
    assert invoke([precision],root/'precision-figures').returncode==0
    assert (root/'precision-figures/precision-paired.pdf').read_text()=='precision grid'

    repeat, repeat_log = queue_steered_study('repeat')
    (repeat/'study.json').write_bytes(b'{"purpose": "performance", "fixture": "repeat"}\n')
    (repeat/'client-library.json').write_bytes(b'{"fixture": "receipt"}\n')
    for study in (grid, repeat):
        (study/'analysis').mkdir()
        for filename in ('runs.csv', 'paired.csv'):
            (study/'analysis'/filename).write_text('poisoned old analysis')

    period_plot = root/'report/plot_precision_periods.py'
    period_plot.write_text("""import sys
from pathlib import Path

original, repeat, output = map(Path, sys.argv[1:])
assert original.name == 'paired.csv' and original.read_text() == 'grid'
assert (original.parents[1]/'matrix/runs.csv').read_text() == 'second'
assert Path.cwd() in repeat.parents and output.parent not in repeat.parents
assert {p.relative_to(repeat).as_posix() for p in repeat.rglob('*') if p.is_file()} == {
    'study.json', 'client-library.json', 'analysis/runs.csv', 'analysis/paired.csv',
}
assert (repeat/'study.json').read_bytes() == b'{"purpose": "performance", "fixture": "repeat"}\\n'
assert (repeat/'client-library.json').read_bytes() == b'{"fixture": "receipt"}\\n'
assert (repeat/'analysis/runs.csv').read_text() == 'id,valid,source\\nb1-test,True,repeat\\n'
assert (repeat/'analysis/paired.csv').read_text() == 'repeat'
output.write_text('grid vs repeat')
""")
    periods = dict(name='repeat', data='pair/studies/repeat', paired=False, grid=False,
                   precision_reference='precision')
    period_entries = [periods, precision, studies[1]]
    period_dest = root/'period-figures'

    def raw_state():
        raw_root = root/'raw'
        return {p.relative_to(raw_root): p.read_bytes() if p.is_file() else None
                for p in raw_root.rglob('*')}

    before = raw_state()
    result = invoke(period_entries, period_dest)
    assert result.returncode == 0, result.stderr
    assert (period_dest/'repeat-periods.pdf').read_text() == 'grid vs repeat'
    assert (period_dest/'precision-paired.pdf').read_text() == 'precision grid'
    assert {p.name for p in period_dest.iterdir()} == {
        'repeat', 'precision', 'matrix', 'repeat-periods.pdf', 'precision-paired.pdf',
    }
    assert raw_state() == before

    def reject_periods(entries, error, status=1):
        before = raw_state()
        rejected = root/'bad-periods'
        result = invoke(entries, rejected)
        assert result.returncode == status and error in result.stderr, (result.stdout, result.stderr)
        assert not rejected.exists() and not list(root.glob('.regenerate-figures-*'))
        assert raw_state() == before
        return result

    for reference in ('missing', 'Precision', 'repeat', '', None):
        reject_periods([dict(periods, precision_reference=reference), precision], b'precision_reference')
    for invalid in (dict(precision, paired=False), dict(precision, paired=False, grid=True)):
        reject_periods([periods, invalid], b'distinct declared paired, non-grid study')
    for invalid in (dict(periods, paired=True), dict(periods, grid=True)):
        reject_periods([invalid, precision], b'precision_reference requires paired and grid to be false')
    collision = dict(studies[1], name='REPEAT-PERIODS.PDF')
    for entries in ([periods, precision, collision], [collision, precision, periods]):
        reject_periods(entries, b'conflicting output path')

    for guest_log in (log, repeat_log):
        original = guest_log.read_bytes()
        guest_log.write_bytes(original + b'WARNING: DIRECTPATH DISABLED')
        result = reject_periods(period_entries, b'queue-steering evidence')
        assert b'plot_precision_periods.py' not in result.stdout
        guest_log.write_bytes(original)
    with period_plot.open('a') as stream:
        stream.write('sys.exit(17)\n')
    reject_periods(period_entries, b'plot_precision_periods.py exited with status 17', status=17)

    with log.open('a') as f:f.write('WARNING: DIRECTPATH DISABLED')
    bad=root/'wrong-path'
    assert invoke([entry],bad).returncode!=0 and not bad.exists()
    assert invoke([precision],root/'bad-precision').returncode and not (root/'bad-precision').exists()
    (dest/'preserve').write_text('original')
    assert invoke(studies,dest).returncode and (dest/'preserve').read_text()=='original'
    for entries in ([studies[0],studies[0]], [dict(studies[0],data='../outside')], [dict(studies[0],name='../escape')], [dict(studies[0],paired='true')]):
        path=root/'rejected'
        assert invoke(entries,path).returncode and not path.exists()
    raw = root / 'raw/first'
    (raw/'nested').mkdir()
    alias = root/'alias'
    alias.symlink_to(raw, target_is_directory=True)
    protected = [raw, raw/'nested', alias, alias/'nested']
    capitalized = root/'raw/FIRST'
    if capitalized.exists() and capitalized.samefile(raw):
        protected.append(capitalized)
    for parent in protected:
        attempted = parent/'figures'
        result = invoke(studies, attempted)
        assert result.returncode and b'output would modify a raw study' in result.stderr
        assert not attempted.exists()
    (root/'raw/second/fail').touch()
    fail=root/'failed'
    assert invoke(studies,fail).returncode and not fail.exists()
print('Multiple studies, paired, grid and two-period plots, fresh staging, raw provenance, overwrite refusal, unsafe manifest entries and partial-failure cleanup passed.')
