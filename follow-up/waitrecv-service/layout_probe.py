"""Check sender headroom at 200k on two fresh matched schedules and both layout orders."""
import json
from physical import OUTPUT, trial, sha, write
from results import score

def run():
    contract=dict(rate=200000,mode='stock',layout_orders=[[12,8],[8,12]],seeds=[93721,93722],
                  criterion='Both 12-core runs must validate all operations and meet the existing 0.99 full-write pacing gate, then a 300k pilot is eligible.')
    path=OUTPUT/'layout-probe'
    path.mkdir(exist_ok=True)
    write(path/'plan.json',contract)
    rows=[]
    for b,(order,seed) in enumerate(zip(contract['layout_orders'],contract['seeds']),1):
        digest=None
        for n in order:
            tag=f'pace200-b{b}-n{n}'
            folder=OUTPUT/'runs'/tag
            if not folder.exists():trial(tag,'stock',200000,seed,n)
            r=score(tag)
            if r['seed']!=seed or r['shards']!=n or r['mode']!='stock' or r['rate']!=200000:
                raise ValueError('inconsistent sender probe')
            if digest is not None and digest!=r['schedule']:raise ValueError('arrival schedule changed with layout')
            digest=r['schedule'];rows.append(r)
    decision=dict(plan=sha(path/'plan.json'),rows=rows,passed=all(r['clean'] and r['achieved_fraction']>=.98
                  for r in rows if r['shards']==12))
    write(path/'decision.json',decision)
    print(decision['passed'],[(r['shards'],r['pacing'],r['p99_us']) for r in rows],flush=True)
if __name__=='__main__':run()
