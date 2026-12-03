import argparse,json,time
from pathlib import Path
from remote_trial import check_live,put,get,raw,server,client,sha
p=argparse.ArgumentParser();p.add_argument('label');a=p.parse_args();check_live()
assert a.label.replace('-','').isalnum()
for role,h in [('server',server),('client',client)]:
    remote=h['root']+'/followup';src=Path(__file__).with_name('net_inventory.py');put(h,src,remote+'/net_inventory.py')
    assert sha(src)==get(h,['sha256sum',remote+'/net_inventory.py']).split()[0]
    name=a.label+'-'+role+'-'+str(time.time_ns())+'.json';path=remote+'/inventory/'+name
    get(h,['sudo','-n','python3',remote+'/net_inventory.py',role,path],timeout=110)
    result=get(h,['sudo','-n','cat',path],timeout=20);dest=raw/'inventory'/name;dest.parent.mkdir(exist_ok=True);dest.write_text(result)
    assert sha(dest)==get(h,['sudo','-n','sha256sum',path]).split()[0]
