"""Offline checks for the physical study clock reader. Uses synthetic counter values only."""
import csv
import io
import json
import subprocess
import sys
import tempfile
from pathlib import Path

script = Path(__file__).with_name('summarize_clocks.py')
def put(path, obj):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(obj))

with tempfile.TemporaryDirectory() as tmp:
    p = Path(tmp)
    study = p/'studies/test'
    ids = ['case-complete','case-missing','case-quiet','case-reset']
    cases = [dict(id=k,block=i,variant='direct',size=64,registered=64,active=8,rate=1000)
             for i,k in enumerate(ids,1)]
    put(study/'study.json', {'cases':cases})
    placement = {}
    for role, cpu in (('server',2),('client',8)):
        placement[role] = dict(boot=role, all_policy_cpus=[cpu])
        static = {str(cpu):{'hwcr':0x49000011,'pstate0':(1<<63)|(8<<8)|120}}
        put(p/(role+'-cpu-firmware.json'), {'boot':role, 'configuration':static,'treatment':'firmware'})
    put(p/'placement.json',placement)
    for k in (ids[0],ids[2],ids[3]):
        put(study/'runs'/k/'execution.json',{'complete':True,'finished_at':'2026-12-02T06:00:00+00:00'})
        for after in (False,True):
            snap = {}
            for role,h in placement.items():
                cpu=str(h['all_policy_cpus'][0])
                sample=json.loads((p/(role+'-cpu-firmware.json')).read_text())
                a,m=(10000,10000)
                if after:
                    a += -100 if k==ids[3] else 4000000
                    m += 0 if k==ids[2] else 3000000
                t=1000000+(2000000000 if after else 0)
                sample.update(monotonic_ns=t+1000,utc_unix_ns=t+4000,
                    counters={cpu:dict(aperf=a,mperf=m,pair_begin_ns=t,pair_end_ns=t+100,
                                       state_limit=0,state_request=0,state_status=0)})
                snap[role]=sample
            put(study/'clock-witness'/k/('after.json' if after else 'before.json'),{'hosts':snap})
    def invoke():
        return subprocess.run([sys.executable,script,p,'test'],capture_output=True,text=True)
    proc=invoke()
    assert proc.returncode==0,proc.stderr
    rows=list(csv.DictReader(io.StringIO(proc.stdout)))
    assert len(rows)==len(ids)*2 and len({(r['case_id'],r['role'],r['cpu']) for r in rows})==8
    for r in rows:
        if r['case_id']==ids[0]:
            assert r['sample_status']=='ok' and int(r['delta_aperf'])==4000000
            assert int(r['delta_mperf'])==3000000 and abs(float(r['active_mhz'])-4000)<1e-7
            assert abs(float(r['nominal_mhz'])-3000)<1e-7 and abs(float(r['reference_active_ms'])-1)<1e-7
            assert abs(float(r['interval_ms'])-2000)<1e-7
        else:
            assert r['sample_status']!='ok' and r['active_mhz']==''
    f=study/'clock-witness'/ids[0]/'after.json'
    obj=json.loads(f.read_text());obj['hosts']['server']['boot']='wrong';put(f,obj)
    bad=invoke()
    if bad.returncode==0:
        rr=[r for r in csv.DictReader(io.StringIO(bad.stdout)) if r['role']=='server' and r['case_id']==ids[0]]
        assert len(rr)==1 and rr[0]['sample_status']!='ok' and rr[0]['active_mhz']==''
print('CPU clock summary checked known ratios, interval, identity and incomplete counter pairs.')
