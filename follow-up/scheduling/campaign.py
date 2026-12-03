"""Stock Linux foreground scheduling and one- versus two-CPU placement controls."""
import argparse
import json
import sys
import time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'burst'))
from capacity_campaign import SHAPES, enroll, summarize
from capacity_trial import case
from remote_trial import raw, dump, check_live
from stack_period import period

rates=[4000,8000,16000,32000,64000,96000,128000]
def trial(name,role,ports,total,phase,seed,seconds,cpu=4,foreground=None,threads=1):
    d=raw/'capacity'/name
    if not d.exists():
        d=case(name,role,ports,total//len(ports) if ports else 0,phase,seed,seconds,background_cpu=cpu)
    m=json.loads((d/'trial.json').read_text())
    if (not m.get('finished') or m['role']!=role or m['seed']!=seed or len(m['services'])!=len(ports)
        or m['rate']!=(total//len(ports) if ports else None)):
        raise ValueError('partial or mismatched case '+name)
    from compare_capacity import read,digest
    prov=read(d/'provenance.json')
    if (prov['background_cpu']!=cpu or m['phase']!=phase or [v['port'] for v in m['services']]!=ports
        or [v['port'] for v in prov['services']]!=ports):raise ValueError('placement or phase mismatch '+name)
    if role in ('dedicated','shared'):
        worker=read(d/'background-identity.json')
        if worker['cpu']!=[cpu] or worker['policy']!=5:raise ValueError('worker affinity or priority '+name)
    for s in prov['services']:
        source=raw/s['epoch']/'verified-server.json';ev=read(source)
        if (digest(source)!=s['receipt_sha256'] or ev['pid']!=s['pid'] or ev['port']!=s['port']
            or ev['threads']!=threads or ev['stack']!='linux' or ev.get('foreground_policy')!=foreground):
            raise ValueError('foreground identity mismatch '+name)
        if foreground:
            target=ev['target_scheduling']
            if (ev['supervisor_scheduling']!=dict(policy=0,priority=0,cpus=[0]) or not ev['primed_thread_set']
                or target!=dict(policy=2 if foreground=='rr' else 0,priority=int(foreground=='rr'),cpus=[4])):
                raise ValueError('foreground scheduling verification '+name)
    q=summarize(d); print(name,q['pass_all'],flush=True)
    return q
def now():return str(time.time_ns())[-9:]
def run(action):
    check_live(); f=json.loads((raw/'freeze.json').read_text())
    out=raw/'scheduling';out.mkdir(exist_ok=True)
    for shape,(count,phase) in SHAPES.items():
        ports=list(range(44511,44511+count));rdoc=out/(shape+'-rr-pilot.json')
        if action=='pilot' and shape!='four-stagger':
            results={}
            for b in [1,2]:
                ep=f'rrcal-{shape}-{b}-{now()}'
                with enroll('linux',ep,ports,1,f,linux_scheduler='rr'):
                    for rate in (rates[:2] if b==1 else rates[:2][::-1]):
                        q=trial(f'rrcal-{shape}-{rate}-b{b}','shared',ports,rate,phase,71000+b,6,foreground='rr')
                        results[f'{rate}-{b}']=q['pass_all']
            dump(rdoc,results)
        elif action=='held':
            for b in range(1,6):
                prefix=f'scf-{shape}-b{b}'; seed=71600+b
                def dedicated():
                    with period('linux'):
                        for cpu in ([4,3] if b%2 else [3,4]):
                            trial(prefix+f'-ded{cpu}','dedicated',[],0,'sync',seed,12,cpu)
                if b%2:dedicated()
                for pol in (['rr','other'] if b%2 else ['other','rr']):
                    ep=prefix+'-'+pol+'-'+now()
                    types=[('isolated',4),('shared',4)]
                    if pol=='other':types.append(('shared',3))
                    # Cyclic condition order within each foreground policy.
                    i=(b-1)%len(types);types=types[i:]+types[:i]
                    with enroll('linux',ep,ports,1,f,linux_scheduler=pol):
                        for role,cpu in types:
                            trial(f'{prefix}-{pol}-{role}{cpu}',role,ports,4000,phase,seed,12,cpu,foreground=pol)
                if b%2==0:dedicated()
        elif action=='grid':
            pols=['other']
            if rdoc.exists():
                pilot=json.loads(rdoc.read_text())
                if all(pilot[f'4000-{b}'] for b in [1,2]):pols.append('rr')
            for b in [1,2]:
                for pol in pols:
                    with enroll('linux',f'scg-{shape}-{pol}-b{b}-{now()}',ports,1,f,linux_scheduler=pol):
                        for rate in (rates if b%2 else rates[::-1]):
                            for role in (['isolated','shared'] if (rates.index(rate)+b)%2 else ['shared','isolated']):
                                trial(f'scg-{shape}-{pol}-{role}-{rate}-b{b}',role,ports,rate,phase,71800+b,6,foreground=pol)
        elif action=='reference':
            for b in [1,2]:
                with enroll('linux',f'scr-{shape}-b{b}-{now()}',ports,4,f):
                    trial(f'scr-{shape}-5000-b{b}','isolated',ports,5000,phase,71900+b,8,threads=4)
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('action',choices=['pilot','held','grid','reference'])
    run(p.parse_args().action)
