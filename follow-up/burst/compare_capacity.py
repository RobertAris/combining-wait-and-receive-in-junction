"""Recheck each capacity artifact and report matched operating-point and deployment decisions."""
import argparse
import csv
import hashlib
import json
import statistics
from pathlib import Path
from capacity_analysis import analyze

SHAPES={'one':1,'four-sync':4,'four-stagger':4}
def read(path):
    return json.loads(path.read_text())
def digest(p):
    with p.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def check_files(root,d):
    trial=read(d/'trial.json');provenance=read(d/'provenance.json')
    for name,h in read(d/'digests.json').items():
        if (d/name).parent!=d or digest(d/name)!=h:raise ValueError('raw data identity '+str(d/name))
    if trial['services']:
        group=read(d/'group-result.json');plan=read(d/'group.json');prog=provenance['client']
        if prog=='client_group.py':
            pins=[h for path,h in read(root/'client-software.json').items() if path.endswith('/mc_coordinated')]
            if len(pins)!=1:raise ValueError('ambiguous client ELF pin')
            expected=pins[0]
        elif prog in ('redis_group.py','trace_group.py'):
            expected=read(root/'generated'/(prog.split('_')[0]+'-receipt.json'))['elf_sha256']
        else:raise ValueError('unknown client group')
        if (group['sha256']!=expected or group['items']!=plan['items'] or group['boot']!='02ba7db3-2e78-4005-91de-e9711f73217c'
            or len(plan['items'])!=len(trial['services']) or not group['origin_ns']):
            raise ValueError('client evidence mismatch '+str(d))
        if (group['reason']=='completed') != (trial['client_exit']==0 and group['exits']==[0]*len(plan['items'])):
            raise ValueError('client termination receipt inconsistent '+str(d))
        for planned,observed in zip(plan['items'],trial['services'],strict=True):
            if planned['port']!=observed['port'] or digest(d/observed['schedule'])!=planned['schedule_sha256']:
                raise ValueError('client schedule or port identity '+str(d))
    for s in provenance['services']:
        p=root/s['epoch']/'verified-server.json';proof=read(p)
        if digest(p)!=s['receipt_sha256'] or s['pid']!=proof['pid'] or s['port']!=proof['port']:
            raise ValueError('service identity '+str(p))
        if p.parent.parent.name=='services':
            end=read(p.parent/'controller-end.json')
            if end['exit']!=0 or end['issues'] or not end['ready']:raise ValueError('service epoch closure '+str(p))
    if trial['role']!='isolated':
        identity=read(d/'background-identity.json');complete=read(d/'background-complete.json')
        digests={h for path,h in read(root/'server-software.json').items() if path.endswith('/verified_compress')}
        if identity['elf_sha256'] not in digests or identity['cpu']!=[provenance['background_cpu']] or identity['policy']!=5 or complete['exit']!=0 or complete['work_bytes']!=(d/'work.csv').stat().st_size:
            raise ValueError('background identity '+str(d))
    return trial
def reduce_trial(root,d):
    info=check_files(root,d);a=analyze(d/'trial.json')
    if a!=read(d/'analysis.json'):raise ValueError('offline analysis differs '+str(d))
    per=a['services'];work=a['useful_work'];win=a['common_server_window_ns']
    if not work:rate=None
    elif info['role']=='dedicated':rate=work['verified_mib_per_s']
    elif win:rate=work['verified_bytes']*1e9/(2**20*(win[1]-win[0]))
    else:rate=None
    def upper(k):
        vals=[r[k] for r in per]
        return max(vals)/1000 if vals and all(v is not None for v in vals) else None
    first,all99=upper('first_p99_ns'),upper('all_p99_ns')
    pacing=min((r['first_release_within_10us_pct']/100 for r in per),default=None)
    throughput=min((r['achieved_pct_of_rate'] for r in per if r['achieved_pct_of_rate'] is not None),default=None)
    bad=sum(v['failed'] for v in per);okay=a['status']=='ok'
    gate=bool(per and okay and not bad and first is not None and first<=200 and all99 is not None and all99<=200 and pacing>=.99 and throughput is not None and throughput>=98)
    return dict(case=d.name,role=info['role'],per_service_rps=info['rate'],services=len(per),scheduled=sum(v['scheduled'] for v in per),failed=bad,
                measurement_status=a['status'],gate=gate,first_p99_us=first,all_p99_us=all99,min_first_pacing=pacing,min_achieved_pct=throughput,
                verified_mib_s=rate,verified_bytes=work['verified_bytes'] if work else None,common_seconds=(win[1]-win[0])/1e9 if win else None)
def analyze_matched(root,output):
    b=root/'capacity';output.mkdir(parents=True,exist_ok=False);allrows=[];decisions={}
    for shape,count in SHAPES.items():
        bracket=read(b/(shape+'-bracket.json'));reserve=read(b/(shape+'-reserve.json'))
        lo=bracket['low'];upper=bracket['high']
        label='peak' if bracket['qualified_bracket'] else 'candidate'
        reserves=[]
        for i in (1,2):
            d=b/f"ref-{shape}-{reserve['target']}-b{i}";row=reduce_trial(root,d)
            reserves.append(bool(row['measurement_status']=='ok' and not row['failed'] and row['min_first_pacing']>=.99 and row['min_achieved_pct']>=98))
        rows=[]
        for block in range(1,6):
            dedicated=reduce_trial(root,b/f'dedicated-{shape}-b{block}')
            scale=dedicated['verified_mib_s']
            if not scale or scale<=0 or dedicated['measurement_status']!='ok':raise ValueError('normalization '+shape)
            rows.append(dict(shape=shape,block=block,level='dedicated',work_fraction=1.0,**dedicated))
            for level in ('quiet',label):
                for role in ('isolated','shared'):
                    row=reduce_trial(root,b/f'held-{shape}-b{block}-{level}-{role}')
                    if row['services']!=count:raise ValueError('service count')
                    ratio=row['verified_mib_s']/scale if row['verified_mib_s'] is not None else None
                    rows.append(dict(shape=shape,block=block,level=level,work_fraction=ratio,**row))
        def selected(group,role):return [r for r in rows if r['role']==role and r['level']==group]
        quiet=selected('quiet','shared');peak=selected(label,'shared')
        quiet_pass=sum(r['gate'] and r['work_fraction'] is not None and r['work_fraction']>=.50 for r in quiet)
        peak_joint=sum(r['gate'] and r['work_fraction'] is not None and r['work_fraction']>=.50 for r in peak)
        peak_pass=sum(r['gate'] for r in peak);iso_pass=sum(r['gate'] for r in selected(label,'isolated'))
        decisions[shape]=dict(qualified_bracket=bracket['qualified_bracket'],calibrated_lower=lo,calibrated_upper=upper,reserve_pass=reserves,quiet_shared_work_and_slo_blocks=quiet_pass,upper_shared_slo_blocks=peak_pass,upper_shared_work_and_slo_blocks=peak_joint,upper_isolated_slo_blocks=iso_pass,
            deployment_gate=bool(bracket['qualified_bracket'] and all(reserves) and quiet_pass==peak_joint==iso_pass==5))
        allrows.extend(rows)
    with (output/'blocks.csv').open('x',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(allrows[0]));w.writeheader();w.writerows(allrows)
    (output/'decisions.json').write_text(json.dumps(decisions,indent=2)+'\n')
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('burst_root',type=Path);p.add_argument('new_output',type=Path)
    a=p.parse_args();analyze_matched(a.burst_root,a.new_output)
