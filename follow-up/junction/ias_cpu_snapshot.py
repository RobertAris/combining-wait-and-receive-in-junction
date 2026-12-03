"""Sample the selected IAS scheduler's actual poll/control threads during diagnostics."""
import json
from remote_trial import dump, get, ops, server

PROBE = """import json,os,sys,time
from pathlib import Path
pid=int(sys.argv[1]);ticks=int(sys.argv[2]);expected=json.loads(sys.argv[3]);proc=Path('/proc')/str(pid)
def stamp():return int((proc/'stat').read_text().rsplit(')',1)[1].split()[19])
assert stamp()==ticks and (proc/'cmdline').read_bytes()==bytes(1).join(os.fsencode(w) for w in expected)+bytes(1)
start=time.monotonic_ns();rows=[]
for path in (proc/'task').iterdir():
    tid=int(path.name);af=sorted(os.sched_getaffinity(tid))
    rows.append(dict(tid=tid,affinity=af,start_ticks=int((path/'stat').read_text().rsplit(')',1)[1].split()[19]),
                     schedstat=list(map(int,(path/'schedstat').read_text().split()))))
counts={s.split()[0]:list(map(int,s.split()[1:])) for s in Path('/proc/stat').read_text().splitlines() if s.split()[0] in ('cpu2','cpu3','cpu4')}
shared=sys.argv[4]=='shared'
assert stamp()==ticks and len(rows)>=2
assert all(r['affinity']==([3] if r['tid']==pid or shared else [2]) for r in rows)
print(json.dumps(dict(before_ns=start,after_ns=time.monotonic_ns(),pid=pid,start_ticks=ticks,threads=rows,cpu_jiffies=counts,hz=os.sysconf('SC_CLK_TCK'))))
"""


def snapshot(path, expected):
    state=json.loads((ops/'current-scheduler.json').read_text())
    shared='/followup/shared-control/' in expected[0]
    result=get(server,['sudo','-n','taskset','-c','0','python3','-c',PROBE,str(state['pid']),str(state['start_ticks']),json.dumps(expected),'shared' if shared else 'stock'])
    dump(path,json.loads(result))
