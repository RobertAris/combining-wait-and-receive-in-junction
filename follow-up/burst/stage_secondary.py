"""Generate, build, fingerprint and mirror a fresh secondary service client."""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from remote_trial import check_live, raw, repo, clroot, svcroot, client, server, get, put, sha, dump, ssh
from make_secondary_group import generate

COMPILE=r"""from pathlib import Path
import hashlib,json,os,sys,tempfile,subprocess
root=Path(sys.argv[1]);name=sys.argv[2];boot=sys.argv[3]
assert Path('/proc/sys/kernel/random/boot_id').read_text().strip()==boot and name in ('trace','redis')
source=root/(name+'_coordinated.c');out=root/(name+'_coordinated')
def digest(path):
 with path.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
with tempfile.TemporaryDirectory(dir=root) as d:
 tmp=Path(d)/'bin'
 argv=['cc','-O2','-std=c11','-Wall','-Wextra','-Werror',str(source),'-o',str(tmp)]
 subprocess.run(argv,check=True)
 try:os.link(tmp,out)
 except FileExistsError:assert digest(out)==digest(tmp)
 print(json.dumps(dict(boot=boot,argv=argv,source_sha256=digest(source),elf_sha256=digest(out),cc=subprocess.check_output(['cc','--version'],text=True).strip(),ldd=subprocess.check_output(['ldd',out],text=True))))
"""
def derive(local, make):
    with tempfile.TemporaryDirectory() as temp:
        trial=Path(temp)/local.name
        make(trial)
        if local.exists():
            if sha(local)!=sha(trial):raise ValueError('local generated file changed '+str(local))
        else:local.write_bytes(trial.read_bytes())
def stage(mode):
    check_live();out=raw/'generated';out.mkdir(exist_ok=True)
    if mode=='scheduling':
        base=repo/'follow-up/burst/host_service.py';dest=out/'host_policy.py'
        maker=repo/'follow-up/scheduling/make_host.py'
        derive(dest,lambda p:subprocess.run([sys.executable,maker,base,p],check=True))
        put(server,dest,svcroot+'/host_policy.py')
        dump(out/'host_policy-receipt.json',dict(base=sha(base),maker=sha(maker),deployed=get(server,['sha256sum',svcroot+'/host_policy.py']).split()[0]))
        return
    src=repo/'follow-up/burst/mc_coordinated.c';target=out/(mode+'_coordinated.c')
    maker=repo/'follow-up'/mode/'make_client.py'
    derive(target,lambda p:subprocess.run([sys.executable,maker,src,p],check=True))
    group=out/(mode+'_group.py')
    derive(group,lambda p:generate(repo/'follow-up/burst/client_group.py',p,mode))
    for path in [target,group]:put(client,path,clroot+'/'+path.name)
    receipt=json.loads(get(client,['taskset','-c','0','python3','-c',COMPILE,clroot,mode,client['boot']],timeout=60))
    exe=out/(mode+'_coordinated');remote=clroot+'/'+exe.name
    if not exe.exists():
        with exe.open('xb') as f:subprocess.run(ssh(client,['cat',remote]),stdout=f,check=True,timeout=40)
    if receipt['source_sha256']!=sha(target) or receipt['elf_sha256']!=sha(exe):raise ValueError('compiled artifact mismatch')
    receipt.update(maker=sha(maker),base=sha(src),group=sha(group))
    dump(out/(mode+'-receipt.json'),receipt)
    if mode=='trace':
        put(client,repo/'follow-up/trace/preload.py',clroot+'/preload.py')
        get(client,['mkdir','-p',clroot+'/catalogs'])
        for b in range(1,6):
            cat=raw/'trace-profile/windows'/str(b)/'catalog.tsv';put(client,cat,clroot+'/catalogs/'+sha(cat)+'.tsv')
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('mode',choices=['redis','trace','scheduling']);stage(p.parse_args().mode)
