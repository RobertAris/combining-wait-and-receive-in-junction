"""Stage a two-CPU topology under new names and keep both three-core trees intact."""
import argparse
import json
from pathlib import Path
from configs import HERE, OUT, check_live, expected, get, put, raw, server, sha, share_spec, svcroot
from share_stage import save_once

STOCK='79f43446fe6906a70e5723a68f836ce202760f37627b40ec4673abd2c0f7bb45'
TWO=OUT/'two-core'

def stage(mode):
    from two_profiles import render
    check_live()
    if mode not in ('stockmask','twocore'):raise ValueError('unknown two-core arm')
    if sha(OUT/'inputs/foreground-hw50.config')!=share_spec()['pins']['foreground-shared.config']:
        raise ValueError('selected stock foreground configuration changed')
    before=share_spec()
    if before['label']!='hw50be1':raise ValueError('unexpected finalist')
    sourcefolder=OUT/'shared-install';templates={n:(sourcefolder/n).read_text() for n in before['pins'] if n.endswith('.py')}
    dest=TWO/mode;dest.mkdir(parents=True,exist_ok=True)
    stock_path=server['root']+'/baseline/lib/caladan/iokerneld'
    if get(server,['sha256sum',stock_path]).split()[0]!=STOCK:raise ValueError('stock scheduler changed')
    binary=TWO/'build/iokerneld'
    digest=STOCK if mode=='stockmask' else sha(binary)
    if mode=='twocore' and json.loads((binary.parent/'result.json').read_text())['sha256']!=digest:raise ValueError('two-core VM ELF digest')
    rel='followup/shared-control/'+digest+'/iokerneld';target=server['root']+'/'+rel
    get(server,['mkdir','-p',str(Path(target).parent)])
    if mode=='stockmask':
        code="""from pathlib import Path
import hashlib,sys
src,dst=map(Path,sys.argv[1:3]); data=src.read_bytes()
assert hashlib.sha256(data).hexdigest()==sys.argv[3]
if dst.exists():assert dst.is_file() and not dst.is_symlink() and dst.read_bytes()==data
else:
 with dst.open('xb') as out:out.write(data)
"""
        get(server,['python3','-c',code,stock_path,target,digest])
    else:put(server,binary,target)
    get(server,['chmod','755',target])
    if get(server,['sha256sum',target]).split()[0]!=digest:raise ValueError('staged two-core ELF')
    results=render(mode,digest,templates,before)
    stock=json.loads((raw/'server-software.json').read_text())
    if json.loads(get(server,['cat',svcroot+'/software.json']))!=stock or target in stock:raise ValueError('stock software manifest drift')
    results[mode+'-software.json']=json.dumps({**stock,target:digest},indent=2)+'\n'
    results['foreground-'+mode+'.config']=(OUT/'inputs/foreground-hw50.config').read_text()
    pins={}
    for name,body in results.items():
        path=dest/name
        if name.endswith('.py'):compile(body,name,'exec')
        save_once(path,body.encode());put(server,path,svcroot+'/'+name);pins[name]=sha(path)
        if get(server,['sha256sum',svcroot+'/'+name]).split()[0]!=pins[name]:raise ValueError('deployed helper diverged')
    argv=[target,*expected('hw')[1:]]
    if mode=='twocore':argv[argv.index('2,3,4')]='3,4'
    profile=dict(mode=mode,base_mode='hw50',base_wake='hw',be_delay=1,relative=rel,argv=argv,
                 digest=digest,effective_cpus=[3,4],app_cpus=[4],pins=pins,parent=sha(OUT/'share-profile.json'))
    save_once(TWO/(mode+'-profile.json'),(json.dumps(profile,indent=2)+'\n').encode())

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('modes',nargs='+',choices=('stockmask','twocore'))
    for mode in p.parse_args().modes:stage(mode)
