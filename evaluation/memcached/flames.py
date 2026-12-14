"""Rebuild interactive CPU flame graphs and matched leaf costs from allocation 331446."""
import argparse
from collections import Counter, defaultdict
import csv
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile

from replay_case import STUDY, extract, read, require
from reduce_runs import write_json
from profile_data import PERIOD, RULES, analyze, prepare_elf
from stacks import fold

FLAME_SHA = 'e825e2349a8a185a5f833a126168da9dd22fac5be542af567cc86ea16c82bc24'

def render(folded, output, title):
    renderer=STUDY/'tools/flamegraph.pl'
    require(hashlib.sha256(renderer.read_bytes()).hexdigest()==FLAME_SHA,'renderer digest')
    text=''.join(f'{name} {n}\n' for name,n in sorted(folded.items()))
    output.with_suffix('.folded').write_text(text)
    with output.open('wb') as dest:
        subprocess.run(['perl',renderer,'--hash','--width','1500','--minwidth','0.1','--title',title,
                        '--subtitle','On-CPU user samples | horizontal width = sampled cycles | click to zoom',
                        '--countname','samples'],input=text.encode(),stdout=dest,check=True,
                       env=dict(os.environ,PERL_HASH_SEED='0',PERL_PERTURB_KEYS='0'))

def replay_capture(case, elfs, output):
    ident=case['arguments']['id']
    with tempfile.TemporaryDirectory() as tmp:
        tmp=Path(tmp);server=tmp/'server'
        extract(STUDY/'runs'/ident/'server.tar.zst',case['archives']['server.tar.zst'],server)
        report=analyze(server,case['cpu'],elfs,tmp/'normalized.perf')
        folded=fold(tmp/'normalized.perf',report['pid'],report['lo_ns'],report['hi_ns'],PERIOD)
        require(folded['user_samples']==report['window_modes'].get('U',0) and
                folded['nonuser_samples']==report['window_modes'].get('K',0),'raw/fold sample counts')
    report['logical_depth_and_resolution']={k:v for k,v in folded.items() if k not in ('folded','leaves')}
    # Inclusive membership can overlap. Count one sample per matched family even
    # when multiple frames in the same chain meet its definition.
    families = {
        'Memcached transmit': lambda o,s: o == 'memcached' and s == 'transmit',
        'Junction epoll wait or deliver': lambda o,s: o == 'junction_run' and
            (s == 'usys_epoll_wait' or 'EPollFile::Wait(' in s or 'EPollFile::DeliverEvents(' in s),
        'Junction combined dispatch (mixed wait and read)': lambda o,s: o == 'junction_run' and
            (s == 'junction_wait_recv_dispatch' or 'DispatchWaitRecv(' in s or 'WaitRecvSet::Wait(' in s),
        'TCP receive processing': lambda o,s: o == 'junction_run' and
            (s.startswith('tcp_rx_') or s.startswith('__tcp_rx_')),
        'TCP transmit processing': lambda o,s: o == 'junction_run' and s.startswith('tcp_tx_'),
        'Mutex lock or unlock': lambda o,s: o == 'guest-libc' and
            s.split('@',1)[0] in ('pthread_mutex_lock','pthread_mutex_unlock','pthread_mutex_trylock'),
    }
    inclusive = Counter()
    for chain,n in folded['folded'].items():
        frames=[key.split('!',1) for key in chain.split(';')]
        for label,match in families.items():
            if any(match(obj,symbol) for obj,symbol in frames):
                inclusive[label] += n
    report['inclusive_families'] = dict(inclusive)
    report['covered_reply_bounds']=case['cpu']['covered_reply_bounds']
    report['event_count_per_reply_bounds']={
        name:[n*PERIOD/r for r in reversed(report['covered_reply_bounds'])]
        for name,n in report['categories'].items()}
    report['raw_archives']=case['archives']
    write_json(output/'captures'/(ident+'.json'),report)
    return report, folded['folded']

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pilot',action='store_true')
    args=parser.parse_args()
    output=STUDY/'analysis/flames'
    output.mkdir(exist_ok=True,parents=True)
    schedule=read(STUDY/'profile-schedule.json')
    if args.pilot:
        schedule=[dict(id='dwarf-ordinary-pilot',arm='ordinary',rate=650000,block=0)]
    aggregate=defaultdict(Counter);rows=[]
    with tempfile.TemporaryDirectory() as tmp:
        elfs=prepare_elf(Path(tmp))
        for wanted in schedule:
            ident=wanted['id']
            files=[p for p in (STUDY/'analysis/cases').glob(ident+'*.json')
                   if p.stem==ident or p.stem.startswith(ident+'-try')]
            require(len(files)==1,'absent/duplicate profile case '+ident)
            case=read(files[0]);args_saved=case['arguments']
            require(args_saved['arm']==wanted['arm'] and args_saved['profile']=='dwarf' and
                    case['workload']['rate']==wanted['rate'],'profile treatment')
            if not args.pilot:
                require(args_saved['plan']==wanted['plan'],'profile stream')
            report,folded=replay_capture(case,elfs,output)
            arm,rate=wanted['arm'],wanted['rate']
            aggregate[arm,rate].update(folded)
            low,high=report['covered_reply_bounds']
            for name in (*RULES,'other or unresolved','all user samples'):
                n=report['window_modes']['U'] if name=='all user samples' else report['categories'].get(name,0)
                rows.append(dict(id=args_saved['id'],arm=arm,rate=rate,block=wanted['block'],category=name,
                                 samples=n,cycles_low=n*PERIOD/high,cycles_high=n*PERIOD/low,
                                 pct_user=100*n/report['window_modes']['U']))
    for (arm,rate),counter in aggregate.items():
        name=f'{arm}-{rate}'+('-pilot' if args.pilot else '')
        title=f'{arm.capitalize()} Memcached at {rate:,} offered ops/s'
        render(counter,output/(name+'.svg'),title)
    target=output/('pilot-costs.csv' if args.pilot else 'costs.csv')
    with target.open('w',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=rows[0].keys());writer.writeheader();writer.writerows(rows)
    print(f'{len(schedule)} raw captures and {len(aggregate)} flame graphs verified')
if __name__=='__main__':main()
