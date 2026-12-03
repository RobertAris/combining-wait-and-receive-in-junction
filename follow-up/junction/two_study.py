"""Admit a two-CPU service and check matched work retention under a sealed placement plan."""
import argparse
import json
import os
from pathlib import Path
import tarfile
import tempfile
import time

from calibration_gate import rates
from configs import MODES, OUT, expected, phase, raw, sha, two_spec
from held_custody import _check_raw, _check_receipts
from share_stage import save_once
from study import PORT, analyze, audit, check_live, detail, measure, service, verified_den, verified_guest
from pacing import first_writes
from capacity_trial import schedule
from worker_profiles import verify_config
from campaign import two_group, check_two_application

FOLDER = OUT / 'two-core'
STOCK = 'hw50'
CANDIDATE = 'twocore'
WORKAROUND = 'stockmask'
SEEDS = {'cal': list(range(79501,79504)), 'held': list(range(79601,79606))}

def verify_topology(epoch,mode,mapping):
    """Tie both guests and the teardown snapshot to the same restricted unit."""
    if Path(mapping).name!=mapping or not mapping.startswith(mode+'-live-mapping-'):
        raise ValueError('unexpected final mapping path')
    proof=verify_topology_snapshot(epoch,mode,json.loads((OUT/mapping).read_text()))
    return dict(**proof,final_sha=sha(OUT/mapping))


def verify_topology_snapshot(epoch,mode,end):
    spec=two_spec(mode);directory=raw/'services'/epoch
    fg=json.loads((directory/'verified-server.json').read_text())
    scheduler=fg['scheduler'];group=two_group(scheduler)
    if fg['phase']['iokernel']['sha256']!=spec['digest'] or fg['scheduler_argv']!=expected(MODES[mode][0]):
        raise ValueError('foreground scheduler identity differs')
    check_two_application(fg['guest_at_spawn'],group,spawn=True)
    check_two_application(fg['foreground'],group)
    with tarfile.open(directory/'host.tar.gz') as archive:
        samples=[json.loads(line) for line in archive.extractfile('./task-samples.jsonl')]
    observed=[row for row in samples if 'foreground' in row]
    if not observed:raise ValueError('missing foreground placement samples')
    for row in observed:
        s=row['scheduler']
        if any(s[k]!=scheduler[k] for k in ('pid','start_ticks','cgroup','siblings','argv')):
            raise ValueError('foreground scheduler drift')
        check_two_application(row['foreground'],group)
    with tarfile.open(raw/'ias/guests'/(epoch+'-co')/'evidence.tar.gz') as archive:
        bg=json.load(archive.extractfile('./receipt.json'))
    if any(bg['scheduler'][k]!=scheduler[k] for k in ('pid','start_ticks','cgroup','siblings','argv')):
        raise ValueError('guest compressor and cache used different scheduling reservations')
    leader=end['threads'][str(scheduler['pid'])]
    if (end['cgroup']!=group or end['siblings']!=scheduler['siblings'] or
            leader['start_ticks']!=scheduler['start_ticks'] or leader['affinity']!=[3] or end['verified_backing_files']<=0):
        raise ValueError('unbound final scheduler witness')
    if (end['pid']!=scheduler['pid'] or int(end['start_ticks'])!=scheduler['start_ticks'] or
            set(end['threads'])!=set(scheduler['threads']) or len(end['threads'])<2):
        raise ValueError('final scheduler thread identity differs')
    for tid,thread in end['threads'].items():
        permitted={3} if mode=='twocore' or tid==str(end['pid']) else {3,4}
        affinity=set(thread['affinity'])
        if (not affinity or not affinity<=permitted or thread['cpu'] not in affinity or thread['policy']!=0 or
                thread['start_ticks']!=scheduler['threads'][tid]['start_ticks']):
            raise ValueError('final scheduler helper outside reservation or reused')
    return dict(group=group,foreground_samples=len(observed))

def contract(stage, modes):
    inputs = {mode: sha(FOLDER / (mode+'-profile.json')) for mode in modes if mode != STOCK}
    if len(modes)==2:
        orders=[list(modes if i%2==0 else reversed(modes)) for i in range(len(SEEDS[stage]))]
    else:
        indices=((0,1,2),(1,2,0),(2,0,1)) if stage=='cal' else ((0,1,2),(2,1,0),(1,0,2),(2,0,1),(0,2,1))
        orders=[[modes[i] for i in order] for order in indices]
    return dict(stage=stage, seeds=SEEDS[stage], modes=modes, order=orders, rate=4000,
                guest_minimum_retention=.95, be_qdelay=1, inputs=inputs,
                method=sha(Path(__file__).with_name('two-core.md')))

def startup(mode):
    check_live()
    os.environ.update(JUNCTION_WORKER_OUTPUT='file',JUNCTION_BE_QDELAY='1')
    name='jf-two-admit-'+mode
    record=FOLDER/(mode+'-admission.json')
    if record.exists():raise ValueError('preserve original admission')
    result=dict(mode=mode,started_ns=time.time_ns(),profile_sha=sha(FOLDER/(mode+'-profile.json')),passed=False)
    try:
        with phase(mode) as proof:
            verified_den(name+'-ded',mode)
            verify_config(name+'-ded',mode,'file',1)
            with service('junction',name,PORT,seconds=180,junction_profile=mode) as ep:
                measure(name+'-co',mode,ep,4000,79500,True,retain_failed=True)
                verify_config(name+'-co',mode,'file',1)
        result['topology']=verify_topology(name,mode,proof['mapping'])
        result['mapping']=proof['mapping']
        case=name+'-co';folder=raw/'capacity'/case
        r=audit(dict(case=case,epoch=name,mode=mode))
        g=verified_guest(case,expected(MODES[mode][0]))
        window=json.loads((folder/'analysis.json').read_text())['common_server_window_ns']
        if not window[0]<g['host_start_ns']<g['host_end_ns']<window[1]:raise ValueError('worker outside cache window')
        overlap=detail(folder,folder,g)[0]
        pacing=first_writes(folder,folder,g)[0]
        result.update(whole_us=r['all_p99_us'],overlap=overlap,writes=pacing,failed=r['failed'],
                      mib_s=g['host_mib_s'],sample_sha=sha(folder/'0.csv'))
        result['passed']=bool(r['gate'] and overlap['subset_gate'] and min(pacing['full_write'],pacing['overlap_write'])>=.99)
        if not result['passed']:raise ValueError('two-core startup completed but missed admission gates')
    except Exception as exc:
        result['error']=repr(exc)
        raise
    finally:
        result['finished_ns']=time.time_ns()
        save_once(record,(json.dumps(result,indent=2)+'\n').encode())

def acquisition(stage, modes):
    check_live()
    if modes not in ([STOCK,CANDIDATE],[STOCK,CANDIDATE,WORKAROUND],[STOCK,WORKAROUND]):
        raise ValueError('unsupported comparison')
    for mode in modes[1:]:
        admission=json.loads((FOLDER/(mode+'-admission.json')).read_text())
        if admission['passed'] is not True or admission['profile_sha']!=sha(FOLDER/(mode+'-profile.json')):
            raise ValueError('mode lacks a positive startup admission')
    if stage=='held':
        cal=json.loads((FOLDER/'cal-decision.json').read_text())
        if not all(cal['qualifying_modes'].get(m) for m in modes[1:]):
            raise ValueError('qualifying calibration required before confirmation')
    chosen=contract(stage,modes)
    path=FOLDER/(stage+'-plan.json')
    if not path.exists():
        save_once(path,(json.dumps(dict(sealed_ns=time.time_ns(),contract=chosen),indent=2)+'\n').encode())
    if json.loads(path.read_text())['contract']!=chosen:raise ValueError('different plan already sealed')
    os.environ.update(JUNCTION_WORKER_OUTPUT='file',JUNCTION_BE_QDELAY='1')
    records=[]
    for b,(seed,order) in enumerate(zip(chosen['seeds'],chosen['order'],strict=True),1):
        for mode in order:
            name=f'jf-two{stage}-b{b}-{mode}'
            file=FOLDER/(name+'.json')
            if file.exists():
                cell=json.loads(file.read_text())
                if cell['plan_sha']!=sha(path) or 'finished' not in cell:
                    raise ValueError('incomplete or changed cell '+name)
            else:
                cell=dict(started=time.time_ns(),plan_sha=sha(path),rows=[])
                with phase(mode) as proof:
                    if b%2:verified_den(name+'-ded',mode)
                    with service('junction',name,PORT,seconds=240,junction_profile=mode) as ep:
                        for co in ((False,True) if b%2 else (True,False)):
                            tag=name+('-co' if co else '-alone')
                            measure(tag,mode,ep,4000,seed,co,retain_failed=True)
                            cell['rows'].append(dict(case=tag,epoch=name,co=co,stage=stage,block=b,mode=mode,
                                treatment=mode,rate=4000,seed=seed,ded=name+'-ded',be_delay=1,output='file',plan_sha256=sha(path)))
                    if not b%2:verified_den(name+'-ded',mode)
                    for tag in (name+'-ded',name+'-co'):verify_config(tag,mode,'file',1)
                if mode!=STOCK:
                    cell['mapping']=proof['mapping']
                    cell['topology']=verify_topology(name,mode,proof['mapping'])
                cell['finished']=time.time_ns()
                save_once(file,(json.dumps(cell,indent=2)+'\n').encode())
            records.extend(cell['rows'])
            print(name,'closed',flush=True)
    manifest=FOLDER/(stage+'-cells.json')
    save_once(manifest,(json.dumps(records,indent=2)+'\n').encode())
    return replay(stage)

def replay(stage):
    plan=FOLDER/(stage+'-plan.json');seal=json.loads(plan.read_text());c=seal['contract']
    if c!=contract(stage,c['modes']):raise ValueError('sealed topology inputs changed')
    cells=json.loads((FOLDER/(stage+'-cells.json')).read_text())
    cursor=seal['sealed_ns'];last_client=0;ordered=[]
    with tempfile.TemporaryDirectory() as tmp:
        for b,(seed,order) in enumerate(zip(c['seeds'],c['order'],strict=True),1):
            reference=Path(tmp)/str(seed);schedule(reference,4000,24,0,1,'sync',seed)
            for mode in order:
                name=f'jf-two{stage}-b{b}-{mode}';cell=json.loads((FOLDER/(name+'.json')).read_text())
                if cell['plan_sha']!=sha(plan) or not cursor<cell['started']<cell['finished']:
                    raise ValueError('unsealed or overlapping acquisition')
                cursor=cell['finished']
                ordered.extend(cell['rows'])
                for row,co in zip(cell['rows'],((False,True) if b%2 else (True,False)),strict=True):
                    d=raw/'capacity'/(name+('-co' if co else '-alone'))
                    if row['case']!=d.name or row['mode']!=mode or row['seed']!=seed or row['co']!=co:
                        raise ValueError('plan identities differ')
                    rec=_check_receipts(d,seed)
                    if rec['schedule_sha256']!=sha(reference) or rec['origin_ns']<=last_client:
                        raise ValueError('physical schedule or chronology differs')
                    last_client=_check_raw(d,rec['origin_ns'],sha(reference))['max_completion_ns']
                if mode!=STOCK:
                    if verify_topology(name,mode,cell['mapping'])!=cell['topology']:
                        raise ValueError('two-core custody replay differs')
    if cells!=ordered:raise ValueError('materialized records disagree with sealed order')
    path=FOLDER/(stage+'-cells.csv');rows=analyze(FOLDER/(stage+'-cells.json'),path,STOCK)
    valid={r['case']:r['qualifies'] for r in rates(path)}
    work={(r['block'],r['mode']):r['worker_mib_s'] for r in rows if r['co']}
    retention={mode:[work[b,mode]/work[b,STOCK] for b in range(1,len(c['seeds'])+1)] for mode in c['modes'][1:]}
    qualifies={mode:min(values)>=.95 and all(valid[r['case']] for r in rows if r['mode'] in (STOCK,mode)) for mode,values in retention.items()}
    result=dict(stage=stage,qualifying_modes=qualifies,retention=retention,gates=valid,requires_independent_cpu2_witness=True)
    (FOLDER/(stage+'-decision.json')).write_text(json.dumps(result,indent=2)+'\n');print(result,flush=True)
    return result

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('action',choices=['admit','cal','held','replay']);p.add_argument('modes',nargs='+');a=p.parse_args()
    if a.action=='admit':
        for m in a.modes:startup(m)
    elif a.action=='replay':replay(a.modes[0])
    else:acquisition(a.action,a.modes)
