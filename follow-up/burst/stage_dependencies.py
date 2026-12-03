"""Extract distribution dependencies privately and capture package identities on the server."""
import json
import subprocess
import time
from pathlib import Path

from stage import BOOTS, ops, raw, ssh, LAUNCH_AT, source_bytes

PREPARE = """
from pathlib import Path
import hashlib,json,os,subprocess,sys,tempfile,time
base=Path(sys.argv[1])
if Path('/proc/sys/kernel/random/boot_id').read_text().strip()!=sys.argv[2] or time.time()>=float(sys.argv[3]):
    raise RuntimeError('unexpected boot or staging time')
cache=base/'apt-deps'
cache.mkdir(mode=0o700,exist_ok=True)
dest=base/'deps'
tmp=tempfile.TemporaryDirectory(prefix='private-deps-',dir=base)
fresh=Path(tmp.name)/'tree'
fresh.mkdir(mode=0o700)
out={}
for pkg in ('libevent-2.1-7t64','zlib1g-dev','liblzf1','libjemalloc2'):
    if not list(cache.glob(pkg+'_*.deb')):
        subprocess.run(['apt-get','download',pkg],cwd=cache,check=True,timeout=90,stdout=sys.stderr)
    deb,=cache.glob(pkg+'_*.deb')
    subprocess.run(['dpkg-deb','-x',deb,fresh],check=True,timeout=20)
    with deb.open('rb') as f: h=hashlib.file_digest(f,'sha256').hexdigest()
    out[pkg]=dict(deb=deb.name,sha256=h,version=subprocess.check_output(['dpkg-deb','-f',deb,'Version'],text=True).strip())
def contents(root):
    values={}
    for p in sorted(root.rglob('*')):
        if p.is_symlink():value=['link',os.readlink(p)]
        elif p.is_file():
            with p.open('rb') as f:value=['file',hashlib.file_digest(f,'sha256').hexdigest()]
        else:continue
        values[str(p.relative_to(root))]=value
    return values
expected=contents(fresh)
if dest.exists():
    if dest.is_symlink() or expected!=contents(dest):raise ValueError('private dependency tree differs')
else:fresh.rename(dest)
tmp.cleanup()
print(json.dumps(dict(packages=out,files=expected),indent=2))
"""
def main():
    if not (ops/'original-physical-finished.json').is_file():raise RuntimeError('original still active')
    host=json.loads(source_bytes(ops/'current-placement.json'))['server']
    args=['python3','-',host['root']+'/followup',BOOTS['server'],LAUNCH_AT]
    r=subprocess.run(ssh(host,args),input=PREPARE,text=True,capture_output=True,timeout=400)
    name=raw/('private-dependencies-'+str(time.time_ns()))
    name.with_suffix('.log').write_text(r.stderr);r.check_returncode()
    name.with_suffix('.json').write_text(json.dumps(json.loads(r.stdout),indent=2)+'\n')
if __name__=='__main__':main()
