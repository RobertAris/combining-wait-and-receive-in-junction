"""Pair a stock host compressor and shared-control guest in the same reserved budget."""
import argparse
import itertools
import json
import math
import os
from pathlib import Path
import statistics
import tempfile
import time
import tarfile
from configs import HERE, OUT, expected, get, phase, put, raw, server, sha, share_spec, svcroot
from native_operator import acquire, one as operator_rows, parse as host_worker
from study import PORT, SECS, audit, detail, measure, service, verified_den, verified_guest
from worker_profiles import verify_config
from pacing import first_writes
from held_custody import _check_receipts, _check_raw
from remote_trial import check_live
from capacity_trial import schedule
from capacity_analysis import read_clock, map_endpoint
from share_stage import save_once
from summary_tables import table

FOLDER=OUT/'operator-paired'
PLAN=FOLDER/'plan.json'

def frozen():
    spec=share_spec()
    return dict(stock=spec['label'],config_sha=sha(OUT/'share-profile.json'),rate=4000,seconds=SECS,
                seeds=list(range(79401,79406)),threshold=.10,criterion='all gates and paired 95% lower limits above zero MiB/s and at least 0.10 host-dedicated cores',reference='host dedicated MiB/s per paired block',
                order=[['host','guest'] if b%2 else ['guest','host'] for b in range(1,6)])

def guest_run(name,b,seed,delay):
    os.environ.update(JUNCTION_WORKER_OUTPUT='file',JUNCTION_BE_QDELAY=str(delay))
    with phase('shared'):
        if b%2:verified_den(name+'-ded','shared')
        with service('junction',name,PORT,seconds=230,junction_profile='shared') as ep:
            for co in ((False,True) if b%2 else (True,False)):
                measure(name+('-co' if co else '-alone'),'shared',ep,4000,seed,co,retain_failed=True)
        if not b%2:verified_den(name+'-ded','shared')
    verify_config(name+'-co','shared','file',delay)
    verify_config(name+'-ded','shared','file',delay)

def run():
    check_live()
    FOLDER.mkdir(exist_ok=True)
    spec=share_spec();contract=frozen()
    if not PLAN.exists():
        save_once(PLAN,(json.dumps(dict(contract=contract,sealed_ns=time.time_ns()),indent=2)+'\n').encode())
    if json.loads(PLAN.read_text())['contract']!=contract:raise ValueError('operator plan drift')
    base=(HERE/'native_control.py').read_text()
    old='jf-host2-b[1-5]-(ded|co)'
    if base.count(old)!=1:raise ValueError('stock worker guard changed')
    source=FOLDER/'native_control_hostcmp.py';save_once(source,base.replace(old,'jf-hostcmp-b[1-5]-(ded|co)').encode())
    script='native_control_hostcmp_'+sha(source)[:16]+'.py'
    put(server,source,svcroot+'/'+script)
    if get(server,['sha256sum',svcroot+'/'+script]).split()[0]!=sha(source):raise ValueError('worker transfer')
    for b,(seed,order) in enumerate(zip(contract['seeds'],contract['order'],strict=True),1):
        for role in order:
            name=f'jf-{role}cmp-b{b}'
            receipt=FOLDER/(name+'.json')
            if receipt.exists():
                state=json.loads(receipt.read_text())
                if state['plan']!=sha(PLAN) or not state.get('finished'):raise ValueError('unclosed prior acquisition '+name)
                continue
            state=dict(name=name,role=role,block=b,seed=seed,plan=sha(PLAN),worker=sha(source),start=time.time_ns())
            save_once(receipt,(json.dumps(state,indent=2)+'\n').encode())
            if role=='host':acquire(name,b,seed,spec['base_mode'],script)
            else:guest_run(name,b,seed,spec['be_delay'])
            state['finished']=time.time_ns()
            tmp=receipt.with_suffix('.tmp');tmp.write_text(json.dumps(state,indent=2)+'\n');tmp.replace(receipt)
            print(name,'closed',flush=True)
    replay()

def guest_rows(rec):
    name=rec['epoch'];spec=share_spec()
    for tag in (rec['co'],rec['ded']):verify_config(tag,'shared','file',spec['be_delay'])
    wk=verified_guest(rec['co'],expected('shared'));den=verified_guest(rec['ded'],expected('shared'))
    fg=json.loads((raw/'services'/name/'verified-server.json').read_text())
    with tarfile.open(raw/'ias/guests'/rec['co']/'evidence.tar.gz') as archive:
        receipt=json.load(archive.extractfile('./receipt.json'))
    for field in ('pid','start_ticks','file_stamp','argv','app_cpus','env'):
        if fg['scheduler'][field]!=receipt['scheduler'][field]:raise ValueError('foreground and worker used different schedulers')
    if fg['phase']['iokernel']['sha256']!=spec['digest'] or receipt['phase']['iokernel']['sha256']!=spec['digest']:
        raise ValueError('wrong candidate scheduler image')
    c,a=(raw/'capacity'/rec[k] for k in ('co','alone'))
    lo,hi=json.loads((c/'analysis.json').read_text())['common_server_window_ns']
    if not lo<wk['host_start_ns']<wk['host_end_ns']<hi:raise ValueError('compressor overlap')
    rows=[]
    for d,sub,pace in zip((c,a),detail(c,a,wk),first_writes(c,a,wk),strict=True):
        co=(d==c);r=audit(dict(case=d.name,epoch=name,mode='shared'))
        rows.append(dict(co=co,whole_us=r['all_p99_us'],first_us=r['first_p99_us'],failed=r['failed'],
                         achieved=r['min_achieved_pct']*40,worker_mib_s=wk['host_mib_s'] if co else 0,
                         dedicated_mib_s=den['host_mib_s'],**sub,**pace,
                         qualifies=r['gate'] and sub['subset_gate'] and min(pace['full_write'],pace['overlap_write'])>=.99))
    return rows

def dedicated_order(name,role,block,guest_mode='shared'):
    spans=[]
    for suffix in ('-co','-alone'):
        folder=raw/'capacity'/(name+suffix)
        row,=json.loads((folder/'analysis.json').read_text())['services']
        phases,gap=read_clock(json.loads((folder/'trial.json').read_text())['clock'])
        spans.append((map_endpoint(row['first_intended_client_ns'],'before',phases,gap,'first')[0],
                      map_endpoint(row['last_observed_client_ns'],'after',phases,gap,'last')[1]))
    if role=='host':
        den=host_worker(name+'-ded');co=host_worker(name+'-co')
        if (co['scheduler_pid'],co['scheduler_ticks'])!=(den['scheduler_pid'],den['scheduler_ticks']):
            raise ValueError('dedicated host used another scheduler')
    else:
        den=verified_guest(name+'-ded',expected(guest_mode))
        sched=[]
        for suffix in ('-ded','-co'):
            with tarfile.open(raw/'ias/guests'/(name+suffix)/'evidence.tar.gz') as archive:
                s=json.load(archive.extractfile('./receipt.json'))['scheduler']
                fields=('pid','start_ticks','file_stamp','env','argv') if guest_mode=='shared' else ('pid','start_ticks','argv')
                sched.append([s[k] for k in fields])
        if sched[0]!=sched[1]:raise ValueError('dedicated guest used another scheduler')
    if block%2:
        return min(s[0] for s in spans)-den['host_end_ns']
    return den['host_start_ns']-max(s[1] for s in spans)

def replay():
    try:
        return complete_replay()
    except (ValueError,KeyError,FileNotFoundError,tarfile.TarError) as exc:
        failure=[]
        for b in range(1,6):
            for role in ('host','guest'):
                for suffix in ('alone','co'):
                    tag=f'jf-{role}cmp-b{b}-{suffix}';screen=raw/'capacity'/tag/'screen.json'
                    row=dict(block=b,role=role,case=tag,available=screen.is_file(),whole_us=None,errors=None,rate=None)
                    if screen.is_file():
                        sr=json.loads(screen.read_text())['per_service'][0]
                        row.update(whole_us=sr.get('all_p99_us'),errors=sr.get('errors'),rate=sr.get('achieved'))
                    failure.append(row)
        table(FOLDER/'unqualified-cases.csv',failure)
        (FOLDER/'decision.json').write_text(json.dumps(dict(positive=False,complete=False,error=str(exc)),indent=2)+'\n')
        raise

def complete_replay():
    seal=json.loads(PLAN.read_text());contract=seal['contract']
    if contract!=frozen():raise ValueError('unexpected operator pairing')
    rows=[];deltas=[];absolute=[];last=seal['sealed_ns']
    spec=share_spec();last_client=0
    with tempfile.TemporaryDirectory() as tmp:
        for b,(seed,order) in enumerate(zip(contract['seeds'],contract['order'],strict=True),1):
            original=Path(tmp)/str(seed);schedule(original,4000,SECS,0,1,'sync',seed);digest=sha(original)
            rates={};ded=None
            for role in order:
                name=f'jf-{role}cmp-b{b}';clock=json.loads((FOLDER/(name+'.json')).read_text())
                if (clock['role'],clock['block'],clock['seed'],clock['plan'])!=(role,b,seed,sha(PLAN)) or not last<clock['start']<clock['finished']:
                    raise ValueError('operator comparison order or seed')
                last=clock['finished']
                rec=dict(block=b,co=name+'-co',alone=name+'-alone',ded=name+'-ded',epoch=name,mode=spec['base_mode'],wake=spec['base_wake'])
                for key in (('alone','co') if b%2 else ('co','alone')):
                    case=raw/'capacity'/rec[key]
                    receipt=_check_receipts(case,seed)
                    if receipt['schedule_sha256']!=digest or receipt['origin_ns']<=last_client:
                        raise ValueError('mismatched schedule or overlapping client group')
                    witness=_check_raw(case,receipt['origin_ns'],digest)
                    if witness['first_release_ns']<=last_client:raise ValueError('overlapping workload')
                    last_client=witness['max_completion_ns']
                margin=dedicated_order(name,role,b)
                if margin<=0:raise ValueError('unpaired or overlapping dedicated epoch')
                arm=operator_rows(rec) if role=='host' else guest_rows(rec)
                for v in arm:
                    rows.append(dict(block=b,role=role,co=v['co'],seed=seed,rate=v['achieved'],whole_us=v['whole_us'],first_us=v['first_us'],
                                     overlap_us=v['subset_all_p99_us'],overlap_first_us=v['subset_first_p99_us'],overlap_rate=v['subset_rps'],
                                     overlap_failed=v['subset_failed'],dedicated_separation_ns=margin,errors=v['failed'],mib_s=v['worker_mib_s'],dedicated_mib_s=v['dedicated_mib_s'],
                                     qualifies=v['qualifies'],full_write=v['full_write'],overlap_write=v['overlap_write']))
                    if v['co']:
                        rates[role]=v['worker_mib_s']
                        if role=='host':ded=v['dedicated_mib_s']
            absolute.append(rates['guest']-rates['host']);deltas.append(absolute[-1]/ded)
    def interval(values):
        means=sorted(statistics.mean(x) for x in itertools.product(values,repeat=len(values)))
        return [means[math.ceil(len(means)*q)-1] for q in (.025,.975)]
    result=dict(delta='shared-control guest minus stock host',absolute_mib_s=absolute,delta_common_core=deltas,
                mean_mib_s=statistics.mean(absolute),mean_core=statistics.mean(deltas),mib_s_interval=interval(absolute),
                core_interval=interval(deltas),all_qualify=all(r['qualifies'] for r in rows),plan_sha256=sha(PLAN))
    result['positive']=result['all_qualify'] and result['mib_s_interval'][0]>0 and result['core_interval'][0]>=contract['threshold']
    table(FOLDER/'cases.csv',rows);(FOLDER/'decision.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps(result),flush=True)
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('action',choices=('run','replay'));a=p.parse_args()
    (run if a.action=='run' else replay)()
