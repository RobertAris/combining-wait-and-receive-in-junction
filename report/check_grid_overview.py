"""Check equal-condition aggregation of precomputed physical results with one incomplete condition."""
import copy
from itertools import product
import json
from pathlib import Path
import subprocess
import sys
import tempfile

metrics=['guest_cpu_us_per_request','runtime_cpu_us_per_request','p99_us','iokernel_cpu_us_per_request','achieved_rps']
cells=[]
contrasts=[]
for size,registered,active,rate in product([64,4096],[64,256],[1,16,64],[1000,8000,64000]):
    hole=(size,registered,active,rate)==(64,64,1,1000)
    key=dict(size=size,registered=registered,active=active,rate=rate)
    for variant in ('direct','wrapper','native'):
        n=2 if hole and variant=='wrapper' else 5
        cells.append({**{k:str(v) for k,v in key.items()},'variant':variant,'planned_blocks':'5','valid_blocks':str(n),'paired_blocks':str(n)})
        if variant=='direct':continue
        values=[-1.,0.,0.,1.,1.] if variant=='wrapper' else [-6.,-5.,-4.,-3.,5.]
        values=values[:n]
        import statistics
        m={'n':n,'median':statistics.median(values),'block_deltas':list(values)}
        contrasts.append({**key,'variant':variant,'metrics':{k:copy.deepcopy(m) for k in metrics}})
data={'study':'qs-grid','planned':540,'valid':537,'complete':537,'cells':cells,'contrasts':contrasts}
with tempfile.TemporaryDirectory() as td:
    root=Path(td);src=root/'paired-results.json';out=root/'overview.json'
    cmd=[sys.executable,str(Path(__file__).with_name('grid_overview.py')),str(src),str(out)]
    def call(value):
        src.write_text(json.dumps(value))
        return subprocess.run(cmd,stdout=subprocess.PIPE,stderr=subprocess.PIPE).returncode
    assert call(data)==0
    overview=json.loads(out.read_text())
    assert overview['planned_settings']==36 and overview['complete_settings']==35
    assert len(overview['incomplete_settings'])==1 and overview['valid_cases']==537
    assert overview['signs']['native'][metrics[0]]=={'lower':35,'equal':0,'higher':0}
    assert overview['signs']['wrapper'][metrics[0]]=={'lower':0,'equal':35,'higher':0}
    saved=out.read_bytes();assert call(data)!=0 and out.read_bytes()==saved
    out.unlink()
    for bad in ('duplicate','missing','nan','wrong_n','wrong_median','wrong_valid','missing_contrast'):
        d=copy.deepcopy(data)
        if bad=='duplicate':d['cells'].append(d['cells'][0])
        if bad=='missing':d['cells'].pop()
        if bad=='nan':d['contrasts'][-1]['metrics'][metrics[0]]['median']=float('nan')
        if bad=='wrong_n':d['contrasts'][-1]['metrics'][metrics[0]]['n']=4
        if bad=='wrong_median':d['contrasts'][-1]['metrics'][metrics[0]]['median']=-3.5
        if bad=='wrong_valid':d['valid']-=1
        if bad=='missing_contrast':d['contrasts'].pop()
        assert call(d)!=0 and not out.exists(),bad
print('Equal-setting signs, incomplete triplet exclusion, 7 malformed inputs and overwrite refusal passed.')
