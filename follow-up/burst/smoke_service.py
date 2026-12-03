"""Run a bounded physical GET smoke and preserve host, schedule and response identities."""
import argparse
import contextlib
import json
import time
from pathlib import Path

from remote_trial import client, server, clroot, svcroot, get, service, single, raw, dump, sha
from stack_period import period, policy
from quick import summarize

def smoke(stack):
    tag='smoke-'+stack+'-'+str(time.time_ns())
    paths={'server':(server,svcroot,['host_service.py','linux_policy.py','verified_compress.c']),
           'client':(client,clroot,['mc_probe.c','mc_coordinated.c','client_group.py','mc_stats.py'])}
    verified={}
    for role,(host,base,names) in paths.items():
        for name in names:
            digest=get(host,['sha256sum',base+'/'+name]).split()[0]
            assert digest==sha(Path(__file__).parent/name),name
            verified[role+'/'+name]=digest
    dump(raw/(tag+'-deployed.json'),verified)
    with period(stack), (policy('original',0) if stack=='linux' else contextlib.nullcontext()), service(stack,tag,43041,seconds=90):
        trial=single(tag+'-get',stack,tag,43041,0,250,50,12,412690)
        result=summarize(raw/trial['raw'])
        assert result['total']==324 and set(result['arms'])==set('ABC'),result
        dump(raw/(tag+'-summary.json'),result)
        print(json.dumps(result),flush=True)
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('stack',choices=['linux','junction']);smoke(p.parse_args().stack)
