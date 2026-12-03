"""Extract verified Caladan runtime relinking inputs for isolated matched builds."""
import argparse
import hashlib
import json
import os
import subprocess
import tarfile
from pathlib import Path

def digest(p):
    with p.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()

def make(base,out):
    out.mkdir(parents=True,exist_ok=False)
    c=Path('lib/caladan');link=Path('build/junction/CMakeFiles/junction_run.dir/link.txt')
    pins={'build/junction/junction_run':'eaf203630148a39939924356d03314f597a54ac35ebd4148575619060d839d03',
          str(link):'703a6518e6914a1fde3e3d0072bd8aa448f8360c1d7d720c2522b695a63805c5',
          str(c/'libruntime.a'):'dfa848824a47849f74f2a17120f3491c275bec1d0fb9e2cd3a1430e6d0b8396e',
          str(c/'build/config'):'373b8bb2f0fafa6c7d5086c687862228c50db81eb1a0f468dfe117fb3b67ea0a',
          str(c/'runtime/sched.c'):'f69cbce7f2aa5fb36d575eecbe004cc2ece64c5c5bf85ef65a7c7e235b364e9e'}
    for path,h in pins.items():
        if digest(base/path)!=h:raise ValueError('frozen input mismatch '+path)
    files={link,link.parent/'run.cc.o',Path('build/lib/flatbuffers-build/libflatbuffers.a')}
    for suffix in ('build/config','build/shared.mk','Makefile','base/base.ld','libruntime.a','libbase.a','libnet.a'):
        files.add(c/suffix)
    for dirname in ['build/junction','lib/caladan/rdma-core/build']:
        files.update(p.relative_to(base) for p in (base/dirname).rglob('*.a') if p.is_file())
    for dirname in ['runtime','base','iokernel','inc']:
        files.update(p.relative_to(base) for p in (base/c/dirname).rglob('*') if p.suffix in ('.h','.c','.S','.ld') and p.is_file())
    for p in (base/c/'runtime').glob('*.d'):
        files.add(p.relative_to(base))
    for p in (base/c/'runtime').rglob('*.d'):
        for token in p.read_text().replace('\\\n',' ').split()[1:]:
            q=base/c/token
            if q.is_file() and str(q.resolve()).startswith(str(base)+'/'):files.add(q.relative_to(base))
    files=sorted(files)
    hashes={str(n):digest(base/n) for n in files}
    (out/'files.json').write_text(json.dumps(hashes,sort_keys=True,indent=2)+'\n')
    archive=out/'baseline-link-inputs.tar.zst'
    with archive.open('xb') as dst:
        z=subprocess.Popen(['zstd','-q','-4','-T2','-c'],stdin=subprocess.PIPE,stdout=dst)
        with tarfile.open(fileobj=z.stdin,mode='w|',dereference=True) as t:
            for n in files:t.add(base/n,str(n),recursive=False)
        z.stdin.close()
        if z.wait():raise RuntimeError('zstd')
    (out/'receipt.json').write_text(json.dumps(dict(frozen=pins,files=len(files),sha256=digest(archive),bytes=archive.stat().st_size,
       junction_revision=subprocess.check_output(['git','-C',base,'rev-parse','HEAD'],text=True).strip(),
       installed_caladan_revision=subprocess.check_output(['git','-C',base/c,'rev-parse','HEAD'],text=True).strip()),indent=2)+'\n')
if __name__=='__main__':
    ap=argparse.ArgumentParser();ap.add_argument('archived_tree',type=Path);ap.add_argument('new_directory',type=Path)
    a=ap.parse_args();make(a.archived_tree.resolve(),a.new_directory)
