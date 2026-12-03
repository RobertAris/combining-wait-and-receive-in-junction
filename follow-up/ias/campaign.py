"""Hold the service schedule fixed while an independently verified IAS guest runs."""
import argparse
import concurrent.futures
import contextlib
import csv
import hashlib
import io
import json
import math
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'burst'))
from capacity_trial import case
from capacity_campaign import summarize
from compare_capacity import read,reduce_trial
from capacity_analysis import map_endpoint,read_clock
from remote_trial import capture_role,check_live,dump,get,raw,server,service,sha,ssh,svcroot
from stack_period import period
from summary_tables import table

PORT=44131
OUT=raw/'ias'

def guest(ident,seconds,helper="guest_worker.py"):
    check_live()
    directory=OUT/'guests'/ident
    directory.mkdir(parents=True,exist_ok=False)
    rd=svcroot+'/ias/'+ident
    if helper not in ('guest_worker.py','guest_slow.py','guest_file_fast_10.py','guest_file_slow_10.py','guest_file_fast_1.py','guest_file_slow_1.py','guest_file_hw_10.py','guest_file_hw_1.py','guest_file_shared_10.py','guest_file_shared_1.py','guest_file_twocore_1.py','guest_file_stockmask_1.py','guest_file_smt_1.py'):raise ValueError('unknown worker supervisor')
    cmd=['sudo','-n','taskset','-c','0','python3',svcroot+'/'+helper,ident,str(seconds)]
    dump(directory/'command.json',cmd)
    status=None
    try:
        with (directory/'supervisor.log').open('x') as log:
            status=subprocess.run(ssh(server,cmd),stdout=log,stderr=subprocess.STDOUT,timeout=seconds+55).returncode
    finally:
        exists=subprocess.run(ssh(server,['sudo','-n','test','-d',rd]),timeout=8)
        dump(directory/'exit.json',dict(status=status,remote_directory=exists.returncode==0))
        if exists.returncode==0:
            # Expected runtime is finite. Allow the owned remote supervisor to finish
            # writing its receipt even if the attached SSH command timed out.
            deadline=time.monotonic()+12
            while subprocess.run(ssh(server,['sudo','-n','test','-s',rd+'/receipt.json']),timeout=4).returncode and time.monotonic()<deadline:
                time.sleep(.25)
            capture_role(server,rd,directory/'evidence.tar.gz')
    if status!=0 or exists.returncode:raise RuntimeError('IAS guest failed: '+ident)
    return verified_guest(ident)

def two_group(scheduler):
    group=scheduler['cgroup'];siblings=scheduler['siblings']
    if (group['path']!='/system.slice/junction-physical-dec02-extra-329924.service'
            or group['effective_cpus']!=[3,4] or any(type(group.get(k)) is not int or group[k]<=0 for k in ('device','inode'))
            or 3 not in siblings['3'] or 4 not in siblings['4'] or set(siblings['3']).intersection(siblings['4'])):
        raise ValueError('invalid two-core cgroup identity or physical sibling mapping')
    return group

def check_two_application(placement,group,spawn=False):
    if placement['cgroup']!=group or placement['cpus']!=[4]:
        raise ValueError('guest differs from the hard two-core reservation')
    if not spawn and (placement['cpu']!=4 or placement['cpus_before']!=[4] or not placement['threads']
            or any(t['cpu']!=4 or t['cpus']!=[4] for t in placement['threads'].values())):
        raise ValueError('guest thread outside its assigned application CPU')

def verified_guest(ident,expected_scheduler=None):
    directory=OUT/'guests'/ident
    if read(directory/'exit.json')['status']!=0:raise ValueError('failed guest '+ident)
    pins=read(OUT/'build-receipt.json')
    with tarfile.open(directory/'evidence.tar.gz','r:gz') as t:
        receipt=json.load(t.extractfile('./receipt.json'))
        data=t.extractfile('./work.csv').read()
        rows=list(csv.DictReader(io.StringIO(data.decode('ascii'))))
        samples=[json.loads(line) for line in t.extractfile('./samples.jsonl')]
        log=t.extractfile('./guest.log').read()
    command=read(directory/'command.json')
    named=command[-3]
    shared=named in (svcroot+'/guest_file_shared_1.py',svcroot+'/guest_file_shared_10.py')
    two_modes={svcroot+'/guest_file_'+m+'_1.py':m for m in ('twocore','stockmask')}
    if named in two_modes:
        mode=two_modes[named]
        spec=read(raw/'junction-focus/two-core'/(mode+'-profile.json'))
        sched=receipt['scheduler']; aff=sched['affinities']
        if (receipt['phase']['iokernel']['sha256']!=spec['digest'] or sched['argv']!=spec['argv']
                or len(aff)<2 or aff.get(str(sched['pid']))!=[3]
                or any(not v or not set(v)<={3,4} for v in aff.values())
                or (mode=='twocore' and any(v!=[3] for v in aff.values()))):
            raise ValueError('two-core worker placement or scheduler mismatch')
        group=two_group(sched)
        check_two_application(receipt['guest_at_spawn'],group,spawn=True)
        for row in samples:
            if (row['guest_cgroup_before']!=group or two_group(row['scheduler'])!=group
                    or any(row['scheduler'][k]!=sched[k] for k in ('pid','start_ticks','argv','siblings'))):
                raise ValueError('guest/scheduler cgroup or process changed during the two-core run')
            check_two_application(row['guest_placement'],group)
    if shared:
        spec=read(raw/'junction-focus/share-profile.json')
        if (len(receipt['scheduler']['affinities'])<2 or str(receipt['scheduler']['pid']) not in receipt['scheduler']['affinities']
                or receipt['scheduler']['argv']!=spec['argv'] or
                any(v!=[3] for v in receipt['scheduler']['affinities'].values())
                or receipt['scheduler']['argv'][0]!=server['root']+'/'+spec['relative']):
            raise ValueError('shared control ELF or placement differs')
    smt=named==svcroot+'/guest_file_smt_1.py'
    if smt:
        spec=read(raw/'junction-focus/smt-operator/profile.json')
        sched=receipt['scheduler']
        if (sched['argv']!=spec['argv'] or receipt['phase']['iokernel']['sha256']!=spec['stock_elf']
                or len(sched['affinities'])<2 or any(mask!=([3] if tid==str(sched['pid']) else [2])
                        for tid,mask in sched['affinities'].items())):
            raise ValueError('SMT comparator scheduler identity or placement')
    allowed=(4,18) if smt else (2,4) if shared else (4,)
    if (not receipt['ok'] or receipt['id']!=ident or receipt['boot']!=server['boot'] or
        receipt['mapped']['worker']['sha256']!=pins['elf'] or receipt['mapped']['zlib']['sha256'] not in {v for k,v in pins['pins'].items() if Path(k).name.startswith('libz.so.1')}
        or len(rows)<2 or not samples):raise ValueError('guest identity or output evidence')
    if expected_scheduler is not None and receipt['scheduler']['argv']!=expected_scheduler:
        raise ValueError('dedicated or co-running worker used a different scheduler')
    payload=receipt['work'];csvhash=hashlib.sha256(data).hexdigest()
    if (csvhash!=receipt['output']['sha256'] or csvhash!=payload['sha256'] or
        hashlib.sha256(log).hexdigest()!=receipt['guest_log']['sha256'] or receipt['guest_log']['size']!=len(log) or
        receipt['output']['size']!=len(data) or data not in log or receipt['returncode']!=0 or receipt.get('cleanup_error') or
        receipt['reason']!='child_exit' or receipt.get('signal') is not None or len(rows)!=payload['rows'] or
        samples[0]['host_ns']!=receipt['first_verified_ready_host_ns'] or samples[-1]['host_ns']!=receipt['last_live_host_ns'] or
        any(a['host_ns']>=b['host_ns'] for a,b in zip(samples,samples[1:]))):
        raise ValueError('transferred evidence disagrees with the supervisor')
    first,last=rows[0],rows[-1]
    units=int(last['units']);work=int(last['verified_bytes']);span=int(last['monotonic_ns'])-int(first['monotonic_ns'])
    hstart=receipt['launch_host_ns'];hend=receipt['exit_host_ns'];hostspan=hend-hstart
    if (int(first['verified_bytes'])!=0 or units*65536!=work or receipt['work']['units']!=units or
        payload['verified_bytes']!=work or payload['guest_sample_span_ns']!=span or
        payload['guest_thread_cpu_span_ns']!=int(last['thread_cpu_ns'])-int(first['thread_cpu_ns']) or
        int(last['compressed_bytes'])!=payload['compressed_bytes'] or
        not 0<span<=hostspan+1000000+math.ceil(hostspan*.0005) or
        any(len(s['cpus'])!=1 or s['cpus'][0] not in allowed or s['worker']['cpu']!=s['cpus'][0] for s in samples) or
        not hstart<=samples[0]['host_ns']<=samples[-1]['host_ns']<=hend or
        len([l for l in log.splitlines() if l.startswith(b'verified_compress version=1 ')])!=1):
        raise ValueError('guest time, completed work or live worker placement')
    out=dict(id=ident,units=units,verified_bytes=work,host_start_ns=hstart,host_end_ns=hend,
             guest_span_ns=span,host_mib_s=work*1e9/(hostspan*2**20),guest_mib_s=work*1e9/(span*2**20),
             first_verified_ns=samples[0]['host_ns'],last_verified_ns=samples[-1]['host_ns'],verified_samples=len(samples),
             archive_sha256=sha(directory/'evidence.tar.gz'))
    return out

@contextlib.contextmanager
def while_serving(folder,identities,bg):
    if bg or len(identities)!=(4 if folder.name.startswith('ias4-') else 1):raise ValueError('unexpected Linux worker or foreground count')
    stop=threading.Event()
    def delayed():
        if not stop.wait(8):return guest(folder.name,12)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        task=pool.submit(delayed)
        try:yield
        finally:
            stop.set()
            result=task.result(timeout=60)
            if result is None:raise ValueError('foreground terminated before guest launch')

def run(stage,attempt):
    check_live();OUT.mkdir(exist_ok=True)
    records=[]
    with period('junction'):
        if stage=='smoke':
            standalone=guest('ias-smoke-alone-'+attempt,3)
            ep='ias-smoke-service-'+attempt
            with service('junction',ep,PORT) as loc:
                name='ias-smoke-with-'+attempt
                case(name,'isolated',[PORT],4000,'sync',72700,35,epochs=[loc],observer=while_serving)
                summarize(raw/'capacity'/name)
            win=read(raw/'capacity'/name/'analysis.json')['common_server_window_ns'];g=verified_guest(name)
            if not win[0]<g['host_start_ns']<g['host_end_ns']<win[1]:raise ValueError('smoke overlap')
            dump(OUT/('smoke-accepted-'+attempt+'.json'),dict(alone=standalone,with_service=g,window=win))
            return
        if not list(OUT.glob('smoke-accepted-*.json')):raise ValueError('prerequisite guest smoke')
        for b in range(1,6):
            den='ias-ded-b'+str(b)+'-'+attempt
            if b%2:guest(den,12)
            ep=f'ias-held-b{b}-{attempt}'
            with service('junction',ep,PORT,seconds=640) as loc:
                for rate in ([4000,5968] if b%2 else [5968,4000]):
                    for role in (['co','alone'] if (b+(rate==5968))%2 else ['alone','co']):
                        name=f'ias-b{b}-{rate}-{role}-{attempt}'
                        case(name,'isolated',[PORT],rate,'sync',72700+b,40,epochs=[loc],observer=while_serving if role=='co' else None)
                        summarize(raw/'capacity'/name)
                        records.append(dict(name=name,block=b,rate=rate,role=role,ded=den,epoch=ep))
                        dump(OUT/('progress-'+attempt+'.json'),records);print(name,flush=True)
            if not b%2:guest(den,12)
    dump(OUT/('manifest-'+attempt+'.json'),records)

def thresholds(d,g,idx=0):
    trial=read(d/'trial.json');phases,gap=read_clock(trial['clock'])
    s=read(d/'analysis.json')['services'][idx];left=s['first_intended_client_ns'];right=s['last_observed_client_ns']
    def first(test):
        lo=left;hi=right+1
        while lo<hi:
            mid=(lo+hi)//2
            if test(mid):hi=mid
            else:lo=mid+1
        return lo
    start=first(lambda t:map_endpoint(t,'before',phases,gap,'ready')[0]>=g['first_verified_ns']+1000000)
    stop=first(lambda t:map_endpoint(t,'after',phases,gap,'last live')[1]>g['last_verified_ns']-1000000)
    end=first(lambda t:map_endpoint(t,'after',phases,gap,'last live')[1]>g['last_verified_ns'])
    if not left<start<stop<=end<right:raise ValueError('insufficient verified simultaneous window')
    return start,stop,end

def metric(values):
    if not values:raise ValueError('empty latency subset')
    x=sorted(values)[math.ceil(.99*len(values))-1]
    return x/1000 if math.isfinite(x) else None

def analyze(attempt):
    recs=read(OUT/('manifest-'+attempt+'.json'));rows=[]
    for b in range(1,6):
        for rate in [4000,5968]:
            pair={r['role']:r for r in recs if (r['block'],r['rate'])==(b,rate)}
            co=raw/'capacity'/pair['co']['name'];ctrl=raw/'capacity'/pair['alone']['name']
            if sha(co/'0.tsv')!=sha(ctrl/'0.tsv'):raise ValueError('schedules differ')
            g=verified_guest(co.name);den=verified_guest(pair['co']['ded'])
            win=read(co/'analysis.json')['common_server_window_ns']
            nested=bool(win and win[0]<g['host_start_ns']<g['host_end_ns']<win[1])
            ordinals=[]
            if nested:
                start,stop,end=thresholds(co,g)
                with (co/'0.csv').open() as a,(ctrl/'0.csv').open() as c:
                    for x,y in zip(csv.DictReader(a),csv.DictReader(c),strict=True):
                        if x['ordinal']!=y['ordinal'] or x['position']!=y['position']:raise ValueError('unmatched ordinal')
                        if start<=int(x['intended_ns'])<stop:ordinals.append((x,y))
            for idx,(role,d) in enumerate([('co',co),('alone',ctrl)]):
                r=reduce_trial(raw,d);norm=g['host_mib_s']/den['host_mib_s'] if role=='co' and nested else None
                lat=[];first=[];paced=0;fail=0;boundary=0;last_observed=0
                for pairrows in ordinals:
                    v=pairrows[idx];obs=int(v['completion_ns']);intended=int(v['intended_ns'])
                    ok=v['status']=='ok'
                    if role=='co' and ok and obs>=end:boundary+=1;ok=False
                    fail+=not ok
                    lag=int(v['release_ns'])-intended
                    elt=obs-intended if ok else math.inf
                    last_observed=max(last_observed,obs,intended)
                    lat.append(elt)
                    if v['position']=='1':
                        first.append(elt);paced+=0<=lag<=10000
                f99=metric(first) if first else None;q99=metric(lat) if lat else None
                pacing=paced/len(first) if first else None
                # Limit achieved throughput to the nominal duration of the intended
                # subset, preserving any delay draining its final responses.
                span=max(len(lat)/rate,(last_observed-int(ordinals[0][idx]['intended_ns']))/1e9) if lat else None
                achieved=(len(lat)-fail)/span/rate if span else None
                subset=bool(nested and not fail and f99 is not None and f99<=200 and q99 is not None and q99<=200
                            and pacing>=.99 and achieved>=.98)
                rows.append(dict(block=b,total=rate,foreground=role,work_fraction=norm,
                                 nested_guest=nested,whole_gate=r['gate'],subset_gate=subset,
                                 combined_fixed_gate=r['gate'] and subset and (role=='alone' or norm is not None and norm>=.5),
                                 ordinal_subset_n=len(ordinals),subset_failed=fail,first_subset_p99_us=f99,all_subset_p99_us=q99,
                                 subset_first_pacing=pacing,subset_achieved_fraction=achieved,overlap_boundary_crossings=boundary,
                                 guest_mib_s=g['guest_mib_s'] if role=='co' else None,
                                 guest_host_mib_s=g['host_mib_s'] if role=='co' else None,dedicated_host_mib_s=den['host_mib_s'],**r))
    table(OUT/('blocks-'+attempt+'.csv'),rows)

if __name__=='__main__':
    ap=argparse.ArgumentParser()
    ap.add_argument('stage',choices=['smoke','held','analyze']);ap.add_argument('attempt',type=str)
    args=ap.parse_args()
    if not args.attempt.isalnum() or len(args.attempt)>8:raise ValueError('attempt ID')
    if args.stage=='analyze':analyze(args.attempt)
    else:run(args.stage,args.attempt)
