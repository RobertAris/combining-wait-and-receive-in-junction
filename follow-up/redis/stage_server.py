"""Record the private distribution Redis ELF, its loader and exact resolved shared libraries."""
import json
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'burst'))
from remote_trial import raw,svcroot,server,check_live,get,put,dump

STAGE=r"""import hashlib,json,os,re,sys,subprocess
from pathlib import Path
base=Path(sys.argv[1]);assert Path('/proc/sys/kernel/random/boot_id').read_text().strip()==sys.argv[2]
tree=base/'redis-bin';d=tree/'usr/lib/x86_64-linux-gnu';d.mkdir(parents=True,exist_ok=True)
assert d.resolve()==d
dep=base/'deps/usr/lib/x86_64-linux-gnu'
def sha(p):
 with p.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
for filename in ('liblzf.so.1','libjemalloc.so.2'):
 src=(dep/filename).resolve(strict=True);assert src.is_relative_to(dep)
 target=d/filename
 try:os.link(src,target)
 except FileExistsError:assert target.is_file() and not target.is_symlink() and sha(target)==sha(src)
exe=tree/'usr/bin/redis-server';env={**os.environ,'LD_LIBRARY_PATH':str(d),'LC_ALL':'C'}
version=subprocess.check_output([exe,'--version'],env=env,text=True)
out=subprocess.check_output(['ldd',exe],env=env,text=True)
assert 'Redis server v=7.' in version and 'not found' not in out
paths={exe,exe.resolve()}
for line in out.splitlines():
 line=line.strip()
 if line.startswith('linux-vdso.so.1 '):continue
 path=Path(line.split(' => ')[-1].split(' (0x')[0])
 assert path.is_absolute() and path.is_file(),str(path)
 paths.add(path);paths.add(path.resolve())
print(json.dumps(dict(version=version,ldd=out,hashes={str(p):sha(p) for p in sorted(paths)})))
"""
def run():
    check_live();here=Path(__file__).resolve().parent
    out=raw/'generated';out.mkdir(exist_ok=True)
    result=json.loads(get(server,['taskset','-c','0','python3','-c',STAGE,svcroot,server['boot']],timeout=60))
    dump(out/'redis-dependencies.json',result)
    path=out/'redis-software.json';dump(path,result['hashes']);put(server,path,svcroot+'/redis-software.json')
    put(server,here/'host_redis.py',svcroot+'/host_redis.py')
if __name__=='__main__':run()
