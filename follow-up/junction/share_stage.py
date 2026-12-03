"""Stage a content-addressed IAS topology trial without modifying the stock release."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from configs import MODES,OUT,check_live,expected,get,ops,put,raw,server,sha,svcroot
from refine import ranking
from calibration_gate import rates

SPEC=OUT/'share-profile.json'
def save_once(path,data):
    if path.exists():
        if path.read_bytes()!=data:raise ValueError('immutable input differs: '+str(path))
    else:
        with path.open('xb') as f:f.write(data)
def select(path):
    gates=rates(path)
    valid={r['label'] for r in gates if all(s['qualifies'] for s in gates if r['label']==s['label'])}
    return next(label for _,_,_,label in ranking(path) if label in valid)

def stage(binary,reference):
    from shared_profiles import render
    check_live()
    label=select(reference)
    delay=1 if label.endswith('be1') else 10
    mode=label.removesuffix('be1');wake,threshold=MODES[mode]
    digest=sha(binary);relative='followup/shared-control/'+digest+'/iokerneld'
    if get(server,['sha256sum',server['root']+'/baseline/lib/caladan/iokerneld']).split()[0]!='79f43446fe6906a70e5723a68f836ce202760f37627b40ec4673abd2c0f7bb45':raise ValueError('stock scheduler identity')
    dest=server['root']+'/'+relative
    folder=OUT/'shared-install';folder.mkdir(exist_ok=True)
    get(server,['mkdir','-p',str(Path(dest).parent)]);put(server,binary,dest);get(server,['chmod','755',dest])
    if get(server,['sha256sum',dest]).split()[0]!=digest:raise ValueError('transfer differs')
    stock_path=raw/'server-software.json';manifest=json.loads(stock_path.read_bytes())
    if manifest!=json.loads(get(server,['cat',svcroot+'/software.json'])):raise ValueError('stock manifest drift')
    manifest[dest]=digest
    inputs=OUT/'inputs';tools=ops/'host-tools'
    if wake=='fast':
        starter=(inputs/'start_slow.py').read_text()
        anchor="'no_hw_qdel','noidlefastwake','numanode'"
        if starter.count(anchor)!=1:raise ValueError('fast template source')
        starter=starter.replace(anchor,"'no_hw_qdel','numanode'")
    else:starter=(inputs/f'start_{wake}.py').read_text()
    sources=dict(host=(Path(__file__).resolve().parents[1]/'burst/host_service.py').read_text(),
                 service=(inputs/f'host_{mode}.py').read_text(),worker=(inputs/f'guest_file_{wake}_{delay}.py').read_text(),
                 starter=starter,isolate=(tools/'isolated-scheduler.py').read_text(),record=(tools/'record-scheduler.py').read_text())
    outputs=render(mode,digest,sources,be_delay=delay)
    outputs['share-software.json']=json.dumps(manifest,indent=2)+'\n'
    outputs['foreground-shared.config']=(inputs/f'foreground-{mode}.config').read_text()
    pins={}
    for name,value in outputs.items():
        path=folder/name
        if name.endswith('.py'):compile(value,name,'exec')
        save_once(path,value.encode());put(server,path,svcroot+'/'+name)
        pins[name]=sha(path)
        if get(server,['sha256sum',svcroot+'/'+name]).split()[0]!=pins[name]:raise ValueError('staged profile hash')
    data=dict(label=label,base_mode=mode,base_wake=wake,be_delay=delay,qdelay=threshold,
              digest=digest,relative=relative,argv=[dest,*expected(wake)[1:]],cpu_ids=[2,3,4],application_cpus=[2,4],
              evidence={reference.name:sha(reference)},pins=pins,
              templates={k:hashlib.sha256(v.encode()).hexdigest() for k,v in sources.items()})
    save_once(SPEC,(json.dumps(data,indent=2)+'\n').encode())
    print(SPEC, label,digest)
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('binary',type=Path);p.add_argument('reference',type=Path)
    a=p.parse_args();stage(a.binary,a.reference)
