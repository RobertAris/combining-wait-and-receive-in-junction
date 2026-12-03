"""Compare a stock SMT placement and opt-in control sharing under the same physical budget."""
import argparse
from collections import Counter
import itertools
import json
import math
import os
from pathlib import Path
import statistics
import tempfile
import time

from configs import HERE, OUT, expected, get, ops, phase, put, raw, server, sha, share_spec, svcroot
from operator_pair import dedicated_order
from placement_residency import read_archive
from share_stage import save_once
from held_custody import _check_raw, _check_receipts
from smt_bitmap import validate
from study import PORT, SECS, audit, check_live, detail, measure, service, verified_den, verified_guest
from pacing import first_writes
from capacity_trial import schedule
from summary_tables import table
from worker_profiles import verify_config

DEST = OUT/'smt-operator'
PROFILE = DEST/'profile.json'
PLAN = DEST/'held-plan.json'
STOCK = '79f43446fe6906a70e5723a68f836ce202760f37627b40ec4673abd2c0f7bb45'


def read(path):
    return json.loads(path.read_bytes())


def save(path, data):
    save_once(path,(json.dumps(data,indent=2)+'\n').encode())


def stage():
    from smt_profile import render
    check_live()
    DEST.mkdir(parents=True,exist_ok=True)
    base = share_spec()
    if base['label'] != 'hw50be1' or read(raw/'server-software.json') != json.loads(get(server,['cat',svcroot+'/software.json'])):
        raise ValueError('stock baseline or deployment changed')
    if get(server,['sha256sum',expected('smt')[0]]).split()[0] != STOCK:
        raise ValueError('wrong stock iokernel')
    names = ('start_hw.py','host_hw50.py','guest_file_hw_1.py')
    inputs = {n:(OUT/'inputs'/n) for n in names}
    pins = {n:sha(path) for n,path in inputs.items()}
    scripts = render({n:p.read_bytes() for n,p in inputs.items()},pins)
    config = OUT/'inputs/foreground-hw50.config'
    if sha(config) != base['pins']['foreground-shared.config']:
        raise ValueError('foreground drift')
    scripts['foreground-smt.config'] = config.read_text()
    installation = {}
    for name,source in scripts.items():
        if name.endswith('.py'):
            compile(source,name,'exec')
        dest = DEST/name
        save_once(dest,source.encode())
        put(server,dest,svcroot+'/'+name)
        installation[name] = sha(dest)
        if get(server,['sha256sum',svcroot+'/'+name]).split()[0] != installation[name]:
            raise ValueError('deployed helper differs')
    save(PROFILE,dict(stock_elf=STOCK,argv=expected('smt'),inputs=pins,pins=installation,
                      shared_sha=sha(OUT/'share-profile.json'),bitmap_sha=sha(HERE/'smt_bitmap.py')))


def expected_scheduler(mode, state):
    return dict(pid=int(state['pid']),start_ticks=int(state['start_ticks']),boot=server['boot'],
                sha256=STOCK if mode=='smt' else share_spec()['digest'],argv=expected(mode))


def bitmap(mode):
    state=read(ops/'current-scheduler.json')
    want=expected_scheduler(mode,state)
    if sha(HERE/'smt_bitmap.py') != read(PROFILE)['bitmap_sha']:
        raise ValueError('allocation observer changed after staging')
    result=json.loads(get(server,['sudo','-n','python3','-c',(HERE/'smt_bitmap.py').read_text(),mode,json.dumps(want)]))
    validate(result,want)
    return result


def check_placement(name,mode,snapshot):
    identity=snapshot['scheduler']
    want=expected_scheduler(mode,identity)
    validate(snapshot,want)
    allowed={4,18} if mode=='smt' else {2,4}
    service_files=read_archive(raw/'services'/name/'host.tar.gz',['verified-server.json','task-samples.jsonl'])
    ready=service_files['verified-server.json']
    if ready!=read(raw/'services'/name/'verified-server.json'):raise ValueError('cache archive and loose receipt differ')
    fg_rows=service_files['task-samples.jsonl']
    guest=read_archive(raw/'ias/guests'/(name+'-co')/'evidence.tar.gz',['receipt.json','samples.jsonl'])
    den=read_archive(raw/'ias/guests'/(name+'-ded')/'evidence.tar.gz',['receipt.json','samples.jsonl'])
    def check_scheduler(s,phase_pid=None,sample=False):
        pid=s.get('pid',phase_pid)
        if int(pid)!=identity['pid'] or int(s['start_ticks'])!=identity['start_ticks']:
            raise ValueError('workload not tied to observed scheduler')
        if ((not sample or 'argv' in s) and s.get('argv')!=identity['argv']) or (sample and s['cpu']!=3):
            raise ValueError('unexpected scheduler command or sampled CPU')
    for r in (ready,guest['receipt.json'],den['receipt.json']):
        mapped=r['phase']['iokernel']
        if mapped['sha256']!=identity['sha256'] or int(mapped['pid'])!=identity['pid']:
            raise ValueError('wrong scheduler backing image')
        check_scheduler(r['scheduler'],mapped['pid'])
    worker_cpus=Counter()
    for obj in (guest,den):
        rec=obj['receipt.json']
        for sample in obj['samples.jsonl']:
            w=sample['worker']
            if not (w['cpu'] in allowed and sample['cpus']==[w['cpu']] and
                    int(w['pid'])==int(rec['child']['pid']) and int(w['start_ticks'])==int(rec['child']['start_ticks'])):
                raise ValueError('worker CPU or process identity differs')
            check_scheduler(sample['scheduler'],sample=True)
            if obj is guest:worker_cpus[w['cpu']]+=1
    fg_counts={}
    for part in ('co','alone'):
        window=read(raw/'capacity'/(name+'-'+part)/'analysis.json')['common_server_window_ns']
        if part=='co':
            window=[max(window[0],guest['samples.jsonl'][0]['host_ns']),
                    min(window[1],guest['samples.jsonl'][-1]['host_ns'])]
        counts=Counter()
        for s in fg_rows:
            if not window[0]<s['monotonic_ns']<window[1]:continue
            pid=str(ready['pid'])
            if str(s['pid'])!=pid or set(s['threads'])!={pid}:raise ValueError('foreground thread identity')
            thread=s['threads'][pid]; fields=thread['stat'].rsplit(')',1)[1].split(); cpu=int(fields[36])
            if cpu not in allowed or thread['cpus']!=[cpu]:raise ValueError('cache escaped CPU allocation')
            counts[cpu]+=1
        if sum(counts.values())<3:raise ValueError('insufficient foreground samples')
        fg_counts[part]=counts
    if mode=='smt' and not (worker_cpus[18] or fg_counts['co'][18]):
        raise ValueError('no guest observed using the offered SMT context during co-run')
    return dict(worker_co=dict(worker_cpus),foreground={k:dict(v) for k,v in fg_counts.items()})


def rows_for(name,mode):
    for part in ('co','ded'):verify_config(name+'-'+part,mode,'file',1)
    wk,den=(verified_guest(name+'-'+part,expected(mode)) for part in ('co','ded'))
    c,a=(raw/'capacity'/(name+'-'+part) for part in ('co','alone'))
    lo,hi=read(c/'analysis.json')['common_server_window_ns']
    if not lo<wk['host_start_ns']<wk['host_end_ns']<hi:raise ValueError('incomplete co-run overlap')
    rows=[]
    for d,subset,pace in zip((c,a),detail(c,a,wk),first_writes(c,a,wk),strict=True):
        v=audit(dict(case=d.name,epoch=name,mode=mode))
        rows.append(dict(case=d.name,co=d==c,mode=mode,whole_us=v['all_p99_us'],first_us=v['first_p99_us'],overlap_us=subset['subset_all_p99_us'],
                         overlap_first_us=subset['subset_first_p99_us'],
                         rate=40*v['min_achieved_pct'],overlap_rate=subset['subset_rps'],errors=v['failed'],
                         overlap_errors=subset['subset_failed'],mib_s=wk['host_mib_s'] if d==c else 0,
                         dedicated_mib_s=den['host_mib_s'],**pace,qualifies=bool(v['gate'] and subset['subset_gate'] and
                            min(pace['full_write'],pace['overlap_write'])>=.99)))
    return rows


def acquire(mode,name,block,seed,plan,smoke=False):
    receipt=DEST/(name+'.json')
    intent=DEST/(name+'-intent.json')
    identifiers=dict(mode=mode,plan=plan,block=block,seed=seed)
    pre=DEST/(name+'-before.json');post=DEST/(name+'-after.json')
    if intent.exists():
        existing=read(intent)
        if any(existing[k]!=v for k,v in identifiers.items()):raise ValueError('different prior epoch')
        start=existing['started_ns']
        # A live or interrupted intent may only be replayed. A second launch
        # would mix evidence with the original dedicated or cache observations.
        if not pre.is_file() or not post.is_file():raise ValueError('partial epoch preserved '+name)
        before,after=map(read,(pre,post))
    else:
        start=time.time_ns()
        save(intent,dict(started_ns=start,**identifiers))
        os.environ.update(JUNCTION_WORKER_OUTPUT='file',JUNCTION_BE_QDELAY='1')
        with phase(mode):
            before=bitmap(mode)
            save(pre,before)
            if block%2:verified_den(name+'-ded',mode)
            with service('junction',name,PORT,seconds=240,junction_profile=mode) as ep:
                for co in ((False,True) if block%2 else (True,False)):
                    measure(name+('-co' if co else '-alone'),mode,ep,4000,seed,co,retain_failed=True)
            if not block%2:verified_den(name+'-ded',mode)
            after=bitmap(mode)
            save(post,after)
        save(DEST/(name+'-closed.json'),dict(finished_ns=time.time_ns(),plan=plan))
    if before != after:raise ValueError('bitmap, thread identity or IPC ownership changed')
    proof=check_placement(name,mode,before)
    save(receipt,dict(mode=mode,plan=plan,block=block,seed=seed,started_ns=start,finished_ns=read(DEST/(name+'-closed.json'))['finished_ns'],
                      placement=proof,before_sha=sha(DEST/(name+'-before.json')),after_sha=sha(DEST/(name+'-after.json'))))
    if smoke:
        save(DEST/'feasibility.json',dict(rows=rows_for(name,mode),proof=proof,receipt=sha(receipt)))
    print(name,proof,flush=True)


def contract():
    return dict(seeds=list(range(79801,79806)),order=[['smt','shared'] if b%2 else ['shared','smt'] for b in range(1,6)],
                stock_minimum_retention=.95,patch_minimum_extra_core=.10,profile=sha(PROFILE),
                method=sha(HERE/'smt-operator.md'),service_rate=4000,seconds=SECS)


def interval(values):
    dist=sorted(statistics.mean(x) for x in itertools.product(values,repeat=len(values)))
    return [dist[math.ceil(len(dist)*q)-1] for q in (.025,.975)]


def replay():
    seal=read(PLAN);c=contract()
    if c!=seal['contract']:raise ValueError('frozen comparison differs')
    cursor=seal['sealed_ns'];last_client=0;rows=[];ratios=[];gains=[];absolute=[]
    with tempfile.TemporaryDirectory() as tmp:
        for b,(seed,order) in enumerate(zip(c['seeds'],c['order'],strict=True),1):
            ref=Path(tmp)/str(seed);schedule(ref,4000,SECS,0,1,'sync',seed);digest=sha(ref);pair={}
            for mode in order:
                name=f'jf-smtpair-b{b}-{mode}';rec=read(DEST/(name+'.json'))
                if (rec['mode'],rec['seed'],rec['block'],rec['plan'])!=(mode,seed,b,sha(PLAN)) or not cursor<rec['started_ns']<rec['finished_ns']:
                    raise ValueError('plan chronology')
                cursor=rec['finished_ns']
                paths=[DEST/(name+'-'+part+'.json') for part in ('before','after')]
                if [sha(p) for p in paths]!=[rec['before_sha'],rec['after_sha']] or read(paths[0])!=read(paths[1]):
                    raise ValueError('pre/post allocation attestations')
                proof=check_placement(name,mode,read(paths[0]))
                if json.loads(json.dumps(proof))!=rec['placement']:raise ValueError('workload placement evidence changed')
                for part in (('alone','co') if b%2 else ('co','alone')):
                    case=raw/'capacity'/(name+'-'+part);r=_check_receipts(case,seed)
                    if r['schedule_sha256']!=digest or r['origin_ns']<=last_client:raise ValueError('physical schedule or order')
                    w=_check_raw(case,r['origin_ns'],digest)
                    if w['first_release_ns']<=last_client:raise ValueError('overlapping runs')
                    last_client=w['max_completion_ns']
                if dedicated_order(name,'guest',b,mode)<=0:raise ValueError('dedicated worker overlaps measured service')
                arm=rows_for(name,mode)
                pair[mode]=arm[0]
                rows.extend(dict(block=b,seed=seed,**v) for v in arm)
            stock,patch=(pair[k]['mib_s'] for k in ('smt','shared'))
            ratios.append(stock/patch);absolute.append(patch-stock);gains.append((patch-stock)/pair['smt']['dedicated_mib_s'])
    ok=all(v['qualifies'] for v in rows);rci=interval(ratios);gci=interval(gains)
    verdict=dict(complete=True,all_qualify=ok,stock_to_patch_ratio=ratios,ratio_mean=statistics.mean(ratios),ratio_ci=rci,
                 patch_gain_mib_s=absolute,mib_s_ci=interval(absolute),patch_gain_core=gains,
                 core_mean=statistics.mean(gains),core_ci=gci,select_stock=ok and rci[0]>=.95,
                 patch_clears_extra_target=ok and gci[0]>=.10,plan=sha(PLAN))
    table(DEST/'cases.csv',rows);(DEST/'decision.json').write_text(json.dumps(verdict,indent=2)+'\n')
    print(verdict,flush=True)


def held():
    admission=read(DEST/'feasibility.json')
    if not all(r['qualifies'] for r in admission['rows']):raise ValueError('stock feasibility did not qualify')
    c=contract()
    if not PLAN.exists():save(PLAN,dict(contract=c,sealed_ns=time.time_ns()))
    if c!=read(PLAN)['contract']:raise ValueError('cannot change frozen plan')
    for b,(seed,order) in enumerate(zip(c['seeds'],c['order'],strict=True),1):
        for mode in order:acquire(mode,f'jf-smtpair-b{b}-{mode}',b,seed,sha(PLAN))
    replay()


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('action',choices=['stage','smoke','held','replay'])
    action=p.parse_args().action
    if action=='stage':stage()
    elif action=='smoke':acquire('smt','jf-smt-feasibility',1,79790,sha(PROFILE),True)
    elif action=='held':held()
    else:replay()
