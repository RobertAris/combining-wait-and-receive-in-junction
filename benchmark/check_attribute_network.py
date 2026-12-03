"""Check the restricted source-directory attribution on an immutable, already cut profile."""
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

program=Path(__file__).with_name('attribute_network.py')
def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()
with tempfile.TemporaryDirectory() as temp:
    root=Path(temp);case=root/'case.json';summary=root/'profile-summary.json'
    samples=root/'runtime.samples.txt';catalog=root/'catalog.json';output=root/'attribution.json'
    case.write_text(json.dumps({'id':'b1-direct-control','variant':'wrapper'}))
    dso='/assigned/baseline/build/junction/junction_run'
    events=[(10,10,'U',0,1,'net_rx_one',dso),(10,11,'U',1,20,'net_rx_one',dso),
            (10,10,'U',2,15,'net_rx_one','/other/junction_run'),(10,10,'K',3,20,'net_rx_one',dso),
            (10,10,'U',4,10,'[unknown]','[unknown]'),(10,10,'U',5,35,'softirq_run_locked',dso),
            (11,11,'U',6,200,'net_rx_one',dso),(10,10,'U',9,1,'net_rx_one',dso)]
    samples.write_text(''.join(f'{pid}/{tid} {mode} 10.{ns:09d}: {period} 123abc {sym} ({source})\n'
                                for pid,tid,mode,ns,period,sym,source in events))
    data={'case_id':'b1-direct-control','lo_ns':10000000000,'hi_ns':10000000009,
          'roles':{'runtime':{'identity':{'pid':10,'tgid':10},'perf':{'samples':5,'period':100,
                            'unknown_period':10,'non_user_period':20}}},
          'source_sha256':{'case/case.json':digest(case),'profile/capture/runtime.samples.txt':digest(samples)}}
    summary.write_text(json.dumps(data))
    catalog.write_text(json.dumps({'images':{'baseline':{'elf_sha256':'a'*64,'dso_paths':[dso],
                                        'symbols':{'net_rx_one':['rx.c:50']}},
                                           'native':{'elf_sha256':'b'*64,'dso_paths':['/assigned/native/run'],
                                        'symbols':{'net_rx_one':['rx.c:56']}}}}))
    def call():
        return subprocess.run([sys.executable,program,case,summary,samples,catalog,output],capture_output=True)
    run=call();assert run.returncode==0,run.stderr
    saved=output.read_bytes();r=json.loads(saved)
    assert r['image']=='baseline' and r['elf_sha256']=='a'*64 and r['case_id']==data['case_id']
    assert (r['network_samples'],r['network_period'],r['total_samples'],r['total_period'],r['share'])==(1,20,5,100,.2)
    assert r['unknown_period']==10 and r['non_user_period']==20
    assert r['functions']==[{'symbol':'net_rx_one','samples':1,'period':20,'source':['rx.c:50']}]
    assert r['input_sha256']=={k:digest(v) for k,v in [('case',case),('summary',summary),('samples',samples),('catalog',catalog)]}
    assert call().returncode!=0 and output.read_bytes()==saved
    output.unlink()
    for bad in ('samples','period','foreign_case','changed_source'):
        corrupted=copy.deepcopy(data)
        if bad in ('samples','period'):corrupted['roles']['runtime']['perf'][bad]+=1
        elif bad=='foreign_case':corrupted['case_id']='other'
        else:corrupted['source_sha256']['profile/capture/runtime.samples.txt']='0'*64
        summary.write_text(json.dumps(corrupted));assert call().returncode!=0 and not output.exists(),bad
print('Matched DSO, sampled user mode, TGID, strict time bounds, SHA joins, denominators and failure preservation passed.')
