"""Replay all completed physical epochs into case JSON and aggregate only the frozen held blocks."""
import argparse
import csv
import hashlib
import json
from pathlib import Path
from statistics import median

from replay_case import STUDY, read, replay, require

def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(obj, indent=2, allow_nan=False) + '\n')
    tmp.replace(path)

def write_csv(path, rows):
    with path.open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)

def revision():
    folder = Path(__file__).parent
    names = [folder/f for f in ('score.py','replay_case.py','occupancy.py','operation_score.py','transport.py','reduce_runs.py')]
    names += [STUDY/'ops/lan_witness.py',STUDY/'ops/treatments.py', STUDY.parents[1]/'applications/memcached/metrics.py']
    return hashlib.sha256(b''.join(p.read_bytes() for p in names)).hexdigest()

def case(directory, reference, out, stamp, *, refresh=False):
    cache = out/'cases'/(directory.name+'.json')
    receipt = read(directory/'complete.json')
    if cache.is_file() and not refresh:
        previous = read(cache)
        if previous['replay_revision'] == stamp and previous['archives'] == receipt:
            return previous
    print('replay',directory.name,flush=True)
    result = replay(STUDY, directory.name, service_only=reference, reference=reference)
    result['replay_revision'] = stamp
    write_json(cache, result)
    return result

def row(data, block):
    args, cpu, service = (data[k] for k in ('arguments','cpu','service'))
    lo, hi = cpu['cpu_us_per_reply_bounds']['foreground']
    return dict(block=block, arm=args['arm'], offered_ops_s=data['workload']['rate'],
                goodput_ops_s=service['goodput_ops_s'],worker_pct=cpu['pct']['foreground'],
                poller_pct=cpu['pct']['ias_poll'],p50_us=service['p50_us'],p99_us=service['p99_us'],
                censored=int(service['p50_us'] is None or service['p99_us'] is None),
                id=args['id'],planned=service['offered'],by_end=service['validated_by_end'],
                drain=service['drain_valid'],timeout=service['timeout'],errors=service['errors'],
                foreground_us_per_reply=(lo+hi)/2, foreground_us_lower=lo,foreground_us_upper=hi,
                poller_us_per_reply=sum(cpu['cpu_us_per_reply_bounds']['ias_poll'])/2,
                min_sec_foreground_pct=min(x['pct']['foreground'] for x in cpu['seconds']),
                final_backlog=service['seconds'][-1]['backlog_total'],
                final_unsent=service['seconds'][-1]['backlog_unsent'],
                client_host_retransmits=data.get('client_host_retransmits'),
                attempt_lag_p99_us=service['attempt_lag_us']['p99'],
                send_to_reply_p99_us=service['sent_to_reply_us']['p99'],
                eventual_p99_us=service['eventual_latency_us']['p99'])

def compare(rows):
    indexed={(r['block'],r['arm'],r['offered_ops_s']):r for r in rows}
    metrics = ('goodput_ops_s','worker_pct','poller_pct','foreground_us_per_reply','poller_us_per_reply',
               'p50_us','p99_us','timeout','final_backlog','attempt_lag_p99_us','send_to_reply_p99_us')
    comparisons = []
    for comparator in ('ordinary','epoll','stock'):
        rates=sorted({r['offered_ops_s'] for r in rows if r['arm']==comparator})
        for rate in rates:
            for metric in metrics:
                differences, relative, pairs = [], [], []
                for block in range(1,6):
                    a=indexed.get((block,'native',rate))
                    b=indexed.get((block,comparator,rate))
                    if a is None or b is None: continue
                    av, bv = a[metric], b[metric]
                    pairs.append(dict(block=block,native=av,comparator=bv))
                    if av is None or bv is None: continue
                    differences.append(av-bv)
                    if bv: relative.append(100*(av/bv-1))
                comparisons.append(dict(comparator=comparator,rate=rate,metric=metric,
                    pairs=pairs,n_finite=len(differences),median=median(differences) if differences else None,
                    minimum=min(differences,default=None),maximum=max(differences,default=None),
                    median_percent=median(relative) if relative else None,
                    native_higher=sum(x>0 for x in differences),native_lower=sum(x<0 for x in differences)))
    return comparisons

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--partial',action='store_true',help='allow missing scheduled epochs for in-session replay')
    parser.add_argument('--no-diagnostics',action='store_true',help='skip profile and exploratory epochs')
    parser.add_argument('--refresh',action='store_true',help='decode and hash all raw input archives again')
    args=parser.parse_args()
    out=STUDY/'analysis'
    frozen=read(STUDY/'held-schedule.json')
    rows=[]
    stamp=revision()
    for wanted in frozen:
        base=STUDY/'runs'/wanted['id']
        copies=[p for p in [base,*sorted(base.parent.glob(base.name+'-try*'))] if (p/'complete.json').exists()]
        if not copies and args.partial: continue
        require(len(copies)==1,'missing or duplicate '+str(base))
        data=case(copies[0],False,out,stamp,refresh=args.refresh)
        treatment = data['arguments']
        require(treatment['arm']==wanted['arm'] and treatment['profile'] is None and treatment['plan']==wanted['plan'],'held arm')
        require((data['workload']['rate'],data['workload']['seed'])==(wanted['rate'],wanted['seed']),'frozen stream identity')
        rows.append(row(data,wanted['block']))
    if not args.no_diagnostics:
        for base,reference in [('runs',False),('reference',True)]:
            for p in sorted((STUDY/base).iterdir()):
                if p.name.startswith(('b','slot-b','fuse-b','get-b','shape-b','ctrl-b','one-b','pc-b')) or not (p/'complete.json').is_file():continue
                case(p,reference,out,stamp,refresh=args.refresh)
    if rows:
        write_csv(out/'held-runs.csv',rows)
        write_json(out/'paired.json',compare(rows))
    print(f'{len(rows)}/{len(frozen)} held epochs replayed',flush=True)
if __name__=='__main__':main()
