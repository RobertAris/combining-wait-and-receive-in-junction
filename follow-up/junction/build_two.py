"""Rebuild the separately versioned two-CPU scheduler in the existing private VM."""
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
from configs import HERE,OUT,sha

def build():
    staging=Path('/private/tmp/junction-private-builder-20261202')
    ctr=[str(staging/'lima-command'),'shell','junction-dev-20261202','sudo','nerdctl','exec','-i','junction-amd64']
    out=OUT/'two-core/build';out.mkdir(parents=True,exist_ok=True)
    patch=HERE/'control-share-two.patch';orig=OUT/'ctrl-inputs/sched.c'
    with tempfile.TemporaryDirectory() as temp:
        f=Path(temp)/'iokernel/sched.c';f.parent.mkdir();f.write_bytes(orig.read_bytes())
        subprocess.run(['git','apply','--check',str(patch)],cwd=temp,check=True)
        subprocess.run(['git','apply',str(patch)],cwd=temp,check=True)
        body=f.read_bytes();digest=hashlib.sha256(body).hexdigest()
    remote='/work/iokernel-stage/two-'+digest+'.c';run='two-'+digest[:16]
    (out/'sched.c').write_bytes(body)
    code="from pathlib import Path;import sys;p=Path(sys.argv[1]);b=sys.stdin.buffer.read();assert not p.exists() or p.read_bytes()==b;p.write_bytes(b)"
    subprocess.run(ctr+['python3','-c',code,remote],input=body,check=True)
    args=[str(staging/'iokernel-stage/rebuild-vm'),run,'--replace','sched','--source',remote,'--sha256',digest]
    (out/'argv.json').write_text(json.dumps(args,indent=2)+'\n')
    with (out/'compile.log').open('xb') as log:
        subprocess.run(args,stdout=log,stderr=subprocess.STDOUT,check=True,timeout=300)
    root='/work/iokernel-stage/runs/'+run
    for src,dst in [('result.json','result.json'),('build-argv.json','build-argv.json'),('elf.txt','elf.txt'),('caladan/iokerneld.vm-relink','iokerneld')]:
        with (out/dst).open('xb') as stream:subprocess.run(ctr+['cat',root+'/'+src],stdout=stream,check=True)
    r=json.loads((out/'result.json').read_text())
    if sha(out/'iokerneld')!=r['sha256'] or r['source_replacement_sha256']!=digest:raise ValueError('VM binary or source changed')
    (out/'pins.json').write_text(json.dumps(dict(stock=sha(orig),source=digest,patch=sha(patch),elf=r['sha256'],inputs=sha(OUT/'shared-build/rebuild/inputs.tar.zst')),indent=2)+'\n')
    print(r['sha256'],flush=True)
if __name__=='__main__':build()
