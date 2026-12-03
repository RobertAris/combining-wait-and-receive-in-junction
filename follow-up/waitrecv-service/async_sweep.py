"""Compare the baseline and SQPOLL senders on two fresh seeded stock-cache schedules."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import time

import physical as lab
from metrics import analyze

FOLDER = lab.OUTPUT / 'async-sender'
SOURCE = '91d66d2a0d2c1e33b9d248003731dcb5d8e1b65bc98e0c0b53046b5490fa5bdb'
BINARY = 'a866fe3fad5f44db46117e720453a9934ea4ad87137d8fe14b75fa59ac79c2bb'
ARMS = ((93801,'sync'), (93801,'sqpoll'), (93802,'sqpoll'), (93802,'sync'))
PATTERN = re.compile(r'^SQPOLL shard=(\d+) phase=(ready|finish) sender_pid=(\d+) sender_cpu=(\d+) worker_tid=(\d+) worker_affinity=(\d+) worker_last_cpu=(\d+) fd=(\d+) SqThread=(\d+) SqThreadCpu=(\d+) features=(0x[0-9a-f]+) sq_entries=(\d+) cq_entries=(\d+)$')


def read(path):
    return json.loads(path.read_text())


def stage():
    lab.check_live()
    config = read(lab.INSTALL/'installed.json')
    build = lab.OUTPUT/'client-builds'/SOURCE
    if read(build/'receipt.json')['elf'] != BINARY or lab.sha(build/'usr_client') != BINARY or lab.sha(build/'usr_client.c') != SOURCE:
        raise ValueError('alternative Linux build differs from its receipt')
    path = lab.clroot+'/usr-bin/'+BINARY+'/usr_client'
    lab.get(lab.client,['mkdir','-p',str(Path(path).parent)])
    lab.put(lab.client,build/'usr_client',path)
    lab.get(lab.client,['chmod','755',path])
    if lab.get(lab.client,['sha256sum',path]).split()[0] != BINARY:
        raise ValueError('staged alternative ELF differs')
    group = lab.get(lab.client,['sha256sum',config['client_grouppath']]).split()[0]
    if group != config['client_group']:
        raise ValueError('original group launcher differs')
    receipt = dict(elf=BINARY,source=SOURCE,group_sha256=group,path=path,
                   original_install=lab.sha(lab.INSTALL/'installed.json'),physical_driver=lab.sha(Path(lab.__file__)),
                   io_uring_policy=lab.get(lab.client,['cat','/proc/sys/kernel/io_uring_disabled']).strip(),
                   boot=lab.get(lab.client,['cat','/proc/sys/kernel/random/boot_id']).strip())
    if receipt['io_uring_policy'] not in ('0','1','2'):
        raise ValueError('unexpected client io_uring policy')
    if receipt['boot'] != lab.client['boot']:
        raise ValueError('client boot changed')
    lab.write(FOLDER/'staged.json',receipt)
    return receipt


def placement(folder,group):
    tids = set()
    for shard,row in enumerate(group['shards']):
        captures = [PATTERN.fullmatch(line) for line in (folder/f'shard-{shard}.log').read_text().splitlines()]
        ready_finish = [m.groups() for m in captures if m is not None]
        if len(ready_finish) != 2 or [m[1] for m in ready_finish] != ['ready','finish']:
            raise ValueError(f'missing SQPOLL thread identity at shard {shard}')
        if ready_finish[0][2:] != ready_finish[1][2:] or ready_finish[0][0] != ready_finish[1][0]:
            raise ValueError('SQPOLL identity changed')
        n,_,pid,cpu,tid,affinity,last,fd,thread,thread_cpu,features,sq,cq = ready_finish[0]
        sibling = 24+shard
        if (int(n)!=shard or int(pid)!=row['pid'] or int(cpu)!=row['cpu'] or int(cpu)!=8+shard
            or any(int(x)!=sibling for x in (affinity,last,thread_cpu)) or int(tid)!=int(thread)
            or int(tid) in tids or int(tid)<=0 or not row['exact_elf'] or row['affinity']!=[int(cpu)]):
            raise ValueError('sender or polling thread differs from frozen placement')
        tids.add(int(tid))
    if len(tids) != 8:
        raise ValueError('expected eight distinct polling threads')


def replay():
    plan = read(FOLDER/'plan.json')
    installed = read(lab.INSTALL/'installed.json')
    receipt = read(FOLDER/'staged.json')
    if (plan['contract']!=contract(receipt) or receipt['original_install']!=lab.sha(lab.INSTALL/'installed.json')
        or receipt['physical_driver']!=lab.sha(Path(lab.__file__))):
        raise ValueError('async plan or original binary pins changed')
    result = []
    last_dispatch = plan['sealed_ns']
    previous_client_end = 0.0
    previous_origin = 0
    schedules = {}
    for seed,arm in ARMS:
        tag=f'cache-async-{arm}-s{seed}'
        folder=lab.OUTPUT/'runs'/tag
        if not folder.is_dir():continue
        try:
            launch=read(folder/'launch.json')
            cfg=lab.validate_epoch(lab.raw/'services'/tag,'stock')
            end=read(lab.raw/'services'/tag/'controller-end.json')
            group=read(folder/'client/group.json')
            if end['exit']!=0 or end['error'] or end['issues'] or not end['ready']:raise ValueError('cache epoch incomplete')
            binary=receipt['elf'] if arm=='sqpoll' else installed['client_elf']
            remote=lab.clroot+'/usr-bin/'+binary+'/usr_client'
            if (launch['mode'],launch['rate'],launch['seed'],launch['shards'],group['binary_sha256'])!=('stock',200000,seed,8,binary) or launch['argv'][4]!=remote or launch['argv'][1]!=cfg['client_grouppath'] or group['diagnostic'] or group['vm']:
                raise ValueError('physical acquisition identity')
            if launch['dispatched_local_ns']<=last_dispatch or not previous_client_end<group['started']<group['ended']:
                raise ValueError('launch chronology or overlapping client epochs')
            last_dispatch=launch['dispatched_local_ns']
            previous_client_end=group['ended']
            saved=read(folder/'score.json')
            if group.get('complete') is not True or group.get('error') or saved.get('client_exit') or saved.get('raw_error'):
                raise ValueError('incomplete client acquisition: '+str(group.get('error') or saved.get('raw_error') or saved.get('client_exit')))
            if previous_origin and group['start_ns']<=previous_origin+14_000_000_000:
                raise ValueError('overlapping client monotonic windows')
            previous_origin=group['start_ns']
            if arm=='sqpoll':placement(folder/'client',group)
            path=lab.OUTPUT/'schedules'/f'r200000-s{seed}-n8'
            lab.checked_manifest(path,200000,seed,8)
            score=analyze(path,folder/'client',async_tx_completion=arm=='sqpoll')
            if not score['fixed_shape'] or not score['ordinary_physical'] or not score['external_ok'] or score['binary_sha256']!=binary:
                raise ValueError('physical shape, external service counts or sender identity')
            if score['plan_sha256']!=launch['plan_sha256'] or schedules.setdefault(seed,score['schedule_sha256'])!=score['schedule_sha256']:
                raise ValueError('paired schedule differs')
            result.append(dict(seed=seed,arm=arm,valid=True,passes=bool(score['qualifies'] and score['fixed_shape'] and score['ordinary_physical'] and score['total_validated']==score['total_scheduled']),
                               ops_s=score['achieved_ops_s'],p99_us=score['latency_us']['0.99'],pacing=score['write_within_20us'],
                               errors=score['errors'],timeouts=score['timeouts'],external=score['external_ok'],sha256=lab.sha(folder/'client/group.json')))
        except (OSError,KeyError,ValueError,TypeError) as exc:
            result.append(dict(seed=seed,arm=arm,valid=False,passes=False,error=str(exc)))
    promoted=len(result)==4 and all(r['valid'] for r in result) and all(r['passes'] for r in result if r['arm']=='sqpoll')
    verdict=dict(promote=promoted,trials=result,physical_client_cores=8,logical_threads=dict(sync=8,sqpoll=16),plan_sha256=lab.sha(FOLDER/'plan.json'))
    (FOLDER/'decision.json').write_text(json.dumps(verdict,indent=2)+'\n')
    return verdict


def contract(receipt):
    return dict(arms=list(map(list,ARMS)),rate=200000,shards=8,method_sha256=lab.sha(lab.HERE/'async-sender.md'),
                controller=lab.sha(Path(__file__)),metrics=lab.sha(lab.HERE/'metrics.py'),schedule=lab.sha(lab.HERE/'schedule.py'),old_install=receipt['original_install'],staged_sha256=lab.sha(FOLDER/'staged.json'))


def run():
    receipt=stage()
    if not (FOLDER/'plan.json').exists():lab.write(FOLDER/'plan.json',dict(contract=contract(receipt),sealed_ns=time.time_ns()))
    if read(FOLDER/'plan.json')['contract']!=contract(receipt):raise ValueError('calibration plan differs')
    if receipt['io_uring_policy']=='2':
        lab.write(FOLDER/'kernel-unavailable.json',dict(reason='io_uring_disabled=2',boot=receipt['boot']))
        return replay()
    for seed,arm in ARMS:
        tag=f'cache-async-{arm}-s{seed}'
        folder=lab.OUTPUT/'runs'/tag
        if folder.exists():
            if not (folder/'score.json').exists():raise ValueError('preserve interrupted acquisition '+tag)
        else:
            lab.trial(tag,'stock',200000,seed,8,sender=receipt if arm=='sqpoll' else None)
        if arm=='sqpoll':
            group=folder/'client/group.json'
            if not group.is_file() or read(group).get('complete') is not True:
                # A setup failure cannot advance to performance testing. Save the captured cause.
                break
    return replay()


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=['run','replay']);args=parser.parse_args()
    print(json.dumps(run() if args.action=='run' else replay(),indent=2))
