"""Check prospective permutation coverage and exact reproduction of the archived original schedule."""
import csv
from collections import Counter, defaultdict
import itertools
import json
from pathlib import Path
import subprocess
import sys
import tempfile

script=Path(__file__).with_name('plan_study.py')
archived=Path(sys.argv[1]).read_bytes()
def make(folder,reps,balanced=False,additional=False,seed=1112026):
    cmd=[sys.executable,str(script),'--output',str(folder),'--purpose','development','--backend','tap',
         '--generator','python','--registered','64','--active','8','--rate64','1000','--rate4096','1000',
         '--reps',str(reps),'--warmup-seconds','5','--measure-seconds','30','--seed',str(seed)]
    if additional:cmd.extend(['--registered','256','--active','16','--rate64','2000','--rate4096','2000'])
    if balanced:cmd.extend(['--variant-order','balanced'])
    subprocess.run(cmd,check=True)
    return (folder/'study.json').read_bytes()
with tempfile.TemporaryDirectory() as folder:
    root=Path(folder)
    assert make(root/'legacy',5)==archived
    expected=set(itertools.permutations(('direct','wrapper','native')))
    for reps in (1,5,6,7,12):
        packed=make(root/str(reps),reps,True,True)
        study=json.loads(packed)
        assert study['variant_order']=='balanced'
        assert make(root/(str(reps)+'-repeat'),reps,True,True)==packed
        cells=defaultdict(list)
        cases=study['cases']
        assert len(cases)==16*3*reps and len({r['id'] for r in cases})==len(cases)
        for i in range(0,len(cases),3):
            group=cases[i:i+3]
            keys=[tuple(row[k] for k in ('registered','active','size','rate')) for row in group]
            assert len(set(keys))==1 and len({r['block'] for r in group})==1
            assert group[0]['block']==1+len(cells[keys[0]])
            cells[keys[0]].append(tuple(row['variant'] for row in group))
        assert len(cells)==16
        for orders in cells.values():
            for i in range(0,reps,6):
                sequence=orders[i:i+6]
                assert set(sequence)<=expected and len(set(sequence))==len(sequence)
                if len(sequence)==5:
                    for pos in range(3):
                        assert sorted(Counter(row[pos] for row in sequence).values())==[1,2,2]
                    for a,b in itertools.combinations(('direct','wrapper','native'),2):
                        assert sum(r.index(a)<r.index(b) for r in sequence) in (2,3)
    assert make(root/'otherseed',12,True,True,97)!=packed
print('Historical bytes reproduced and 16 workload strata independently counterbalanced over 1, 5, 6, 7 and 12 blocks.')
