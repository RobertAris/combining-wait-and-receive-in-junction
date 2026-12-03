"""Build the single-expression output adapter and verify its actual Linux work before IAS."""
import csv
import difflib
import io
import json
import re
import subprocess
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'burst'))
from check_compress import check_csv
from remote_trial import check_live, dump, get, put, raw, repo, server, sha, ssh, svcroot

ORIGINAL = 'FILE *output = fopen(argv[2], "wx");'
STREAM = 'FILE *output = strcmp(argv[2], "-") == 0 ? stdout : fopen(argv[2], "wx");'
BUILD = """from pathlib import Path
import hashlib,json,os,subprocess,sys,tempfile
root=Path(sys.argv[1]);boot=sys.argv[2]
assert Path('/proc/sys/kernel/random/boot_id').read_text().strip()==boot
def digest(p):
 with p.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
base=root/'verified_compress';variant=root/'verified_compress_stream'
prior=json.loads((root/'software.json').read_text())
assert digest(base)==prior[str(base)]
src=root/'verified_compress_stream.c'
with tempfile.TemporaryDirectory(dir=root) as d:
 p=Path(d);binary=p/variant.name
 cmd=['cc','-O2','-std=c11','-Wall','-Wextra','-Werror','-I'+str(root/'deps/usr/include'),str(src),'-l:libz.so.1','-o',str(binary)]
 subprocess.run(cmd,check=True)
 try:os.link(binary,variant)
 except FileExistsError:assert digest(variant)==digest(binary)
 def one(path,arg):
  result=subprocess.run(['taskset','-c','4',str(path),'1',arg],check=True,capture_output=True,text=True,timeout=15)
  return dict(stdout=result.stdout,stderr=result.stderr)
 sample=p/'original.csv'
 original=one(base,str(sample));original['csv']=sample.read_text()
 stream=one(variant,'-');stream['csv']=stream.pop('stdout')
 lib=Path('/lib/x86_64-linux-gnu/libz.so.1')
 print(json.dumps(dict(boot=boot,source=digest(src),original_source=digest(root/'verified_compress.c'),original_elf=digest(base),elf=digest(variant),compiler=subprocess.check_output(['cc','--version'],text=True),argv=cmd,ldd=subprocess.check_output(['ldd',variant],text=True),pins={str(variant):digest(variant),str(lib):digest(lib),str(lib.resolve()):digest(lib.resolve())},original=original,stream=stream)))
"""

def main():
    check_live()
    dest=raw/'ias';dest.mkdir(exist_ok=True)
    source=repo/'follow-up/burst/verified_compress.c'
    before=source.read_text()
    if before.count(ORIGINAL)!=1:raise ValueError('unexpected source initializer')
    adapted=before.replace(ORIGINAL,STREAM)
    output=dest/'verified_compress_stream.c'
    if output.exists() and output.read_text()!=adapted:raise ValueError('preserve existing derivative')
    output.write_text(adapted)
    (dest/'output-adapter.diff').write_text(''.join(difflib.unified_diff(before.splitlines(True),adapted.splitlines(True),'verified_compress.c',output.name)))
    put(server,output,svcroot+'/'+output.name)
    receipt=json.loads(get(server,['python3','-c',BUILD,svcroot,server['boot']],timeout=65))
    if receipt['source']!=sha(output) or receipt['original_source']!=sha(source):raise ValueError('source identity')
    binary=dest/'verified_compress_stream'
    if not binary.exists():
        with binary.open('xb') as data:subprocess.run(ssh(server,['cat',svcroot+'/'+binary.name]),stdout=data,check=True)
    if sha(binary)!=receipt['elf']:raise ValueError('new ELF transfer')
    for role in ['original','stream']:
        result=receipt.pop(role)
        csvfile=dest/(role+'-linux-smoke.csv')
        csvfile.write_text(result['csv'])
        completed=check_csv(csvfile)
        summary=re.fullmatch(r'verified_compress version=1 zlibVersion=(\S+) completed_units=(\d+)\n',result['stderr'])
        if not summary or int(summary[2])!=completed:raise ValueError('summary/actual work mismatch')
        receipt[role+'_smoke']=dict(summary=result['stderr'],sha256=sha(csvfile),units=completed)
    pinfile=dest/'ias-software.json';dump(pinfile,receipt['pins']);put(server,pinfile,svcroot+'/ias-software.json')
    for name in ['guest_worker.py']:
        p=Path(__file__).with_name(name);put(server,p,svcroot+'/'+name)
        if sha(p)!=get(server,['sha256sum',svcroot+'/'+name]).split()[0]:raise ValueError('supervisor deployment')
        receipt[name]=sha(p)
    dump(dest/'build-receipt.json',receipt)

if __name__=='__main__':main()
