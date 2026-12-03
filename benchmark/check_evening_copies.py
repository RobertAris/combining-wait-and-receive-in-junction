"""Audit the two-copy verifier on genuine role layouts with small synthetic byte strings."""
from pathlib import Path
import hashlib,json,subprocess,sys,tempfile
program=Path(__file__).resolve().parents[1]/'scripts/verify-evening-copies.py'
def write(path,data):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(data))
def artifact(dest,data):
    dest.parent.mkdir(parents=True,exist_ok=True);dest.write_bytes(data)
    return dict(bytes=len(data),sha256=hashlib.sha256(data).hexdigest())
with tempfile.TemporaryDirectory() as tmp:
    root=Path(tmp)/'evening';root.mkdir()
    remote='/users/jahnke/junction-20261201-evening/'
    placement={role:{'root':remote+role} for role in ('server','client')}
    write(root/'placement.json',placement)
    d=root/'studies/pilot';key='pilot';runid='one';case={'id':runid}
    write(d/'study.json',{'cases':[case,{'id':'two'},{'id':'three'}]})
    dep={'study_key':key,'client_root':remote+'client','server_root':remote+'server-profile'}
    write(d/'deployment.json',dep)
    tags={'server/server.log':'server','server/host.json':'server','client/requests.csv':'client','client/summary.json':'client','client-resource.txt':'client'}
    def result(folder,ident,complete,names,controls):
        ends={};art={}
        for role in ('server','client'):
            variant=role if controls else Path(dep[role+'_root']).name
            sub=Path('controls')/ident/role if controls else Path('runs')/key/role/ident
            ends[role]={'run_dir':str(Path(remote+variant)/sub)}
            for name,ro in names.items():
                if ro!=role:continue
                raw=name.removesuffix('.partial')
                basename='server.log' if raw=='peer/server.log' else raw
                data=(ident+name).encode()
                art[name]=artifact(folder/name,data)
                artifact(root/'mirrors'/variant/sub/basename,data+(b'more' if name.endswith('.partial') else b''))
        if not controls:write(folder/'case.json',{'id':ident})
        write(folder/'execution.json',{'finished_at':'2026-12-01T23:00:00+00:00','complete':complete,'artifacts':art,'plan':{'id':ident,'study_key':ident if controls else key,'endpoints':ends},'server_exit':0 if complete else 1,'client_exit':0 if complete else 1})
    result(d/'runs/one','one',True,tags,False)
    result(d/'runs/two','two',False,{'server/server.log':'server'},False)
    c=root/'controls/reserve'
    write(c/'schedule.json',{'order':['c1','c2']})
    for name in ('c1','c2'):
        write(c/'configs'/(name+'.json'),{'study_key':name,'server_root':remote+'server','client_root':remote+'client'})
    result(c/'runs/c1','c1',True,{k:v for k,v in tags.items() if v=='client'}|{'peer/server.log':'server','peer/summary.json':'server'},True)
    result(c/'runs/c2','c2',False,{'client/requests.csv.partial':'client'},True)
    (c/'runs/c2/peer').mkdir(exist_ok=True)
    (c/'runs/c2/peer/summary.json.partial').touch()
    def run(o):
        return subprocess.run([sys.executable,str(program),str(root),'--output',str(o)],capture_output=True,text=True)
    out=Path(tmp)/'new.json'
    answer=run(out);assert answer.returncode==0,answer.stderr+answer.stdout
    expected=dict(scheduled=5,complete=2,failed=2,unattempted=1,verified_pairs=11,verified_prefixes=1)
    data=json.loads(out.read_text())
    assert all(data['totals'][k]==v for k,v in expected.items()),data
    original=out.read_bytes()
    assert run(out).returncode and out.read_bytes()==original
    pending=d/'runs/two/execution.json'
    original_receipt=pending.read_bytes()
    unfinished=json.loads(original_receipt);del unfinished['finished_at'];write(pending,unfinished)
    rejected=Path(tmp)/'unfinished.json'
    bad=run(rejected)
    assert bad.returncode and 'unfinished' in bad.stderr and not rejected.exists()
    pending.write_bytes(original_receipt)
    empty=root/'mirrors/client/runs/pilot/client/three'
    empty.mkdir()
    rejected=Path(tmp)/'empty-mirror.json'
    bad=run(rejected)
    assert bad.returncode and 'missing run' in bad.stderr and not rejected.exists()
    empty.rmdir()
    cfg=c/'configs/c2.json'
    original_config=cfg.read_bytes()
    value=json.loads(original_config);value['study_key']='c1';write(cfg,value)
    rejected=Path(tmp)/'shared-mirror.json'
    bad=run(rejected)
    assert bad.returncode and 'already claimed' in bad.stderr and not rejected.exists()
    cfg.write_bytes(original_config)
    mirrored=root/'mirrors/client/runs/pilot/client/one/client/requests.csv'
    mirrored.write_bytes(b'wrong')
    assert run(Path(tmp)/'mismatch.json').returncode
    mirrored.unlink()
    assert run(Path(tmp)/'missing.json').returncode
print('Full, failed, unattempted, partial-prefix, profile and peer-control mapping; missing, wrong and overwrite checks passed.')
