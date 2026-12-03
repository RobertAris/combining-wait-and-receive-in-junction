"""Audit every sharded raw mirror and rederive classification from the actual rows."""
import argparse,concurrent.futures,hashlib,json,subprocess,sys,tarfile,time
from pathlib import Path
from read_case import read
def sha(f):
    with f.open('rb') as s:return hashlib.file_digest(s,'sha256').hexdigest()
def inventory(archive):
    with tarfile.open(archive) as files:
        answer={}
        for x in files:
            if x.isdir():continue
            k=str(Path(x.name))
            if not x.isfile() or Path(k).is_absolute() or '..' in Path(k).parts or k in answer:raise ValueError(x.name)
            answer[k]=hashlib.file_digest(files.extractfile(x),'sha256').hexdigest()
    return answer
def verify(root,output,physical=False):
    data={};local={'server':{},'client':{}}
    for p in sorted(root.glob('*/trial.json')):
        d=p.parent;j=json.loads(p.read_text());assert j['ident']==d.name
        if j['client_exit'] is None or j['server_exit'] is None or 'mirrors' not in j:raise RuntimeError('incomplete physical receipt '+str(d))
        for role in local:
            archive=d/(role+'.tar.gz');assert sha(archive)==j['mirrors'][role]
            files=inventory(archive);copies={str(f.relative_to(d/role)):sha(f) for f in (d/role).rglob('*') if f.is_file()}
            assert files==copies;local[role].update({k:v for n,v in files.items() for k in [d.name+'/'+n]})
        data[d.name]=read(d)
        if (d/'analysis.json').exists():assert data[d.name]==json.loads((d/'analysis.json').read_text()),d
    expected=root/'physical-file-digests.json'
    if physical:
        from run_case import hosts,ssh
        scanner="""import pathlib,hashlib,json,sys
root=pathlib.Path(sys.argv[1]);assert pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()==sys.argv[2];out={}
for p in sorted(root.rglob('*')):
 if p.is_file():
  assert not p.is_symlink()
  with p.open('rb') as f:out[str(p.relative_to(root))]=hashlib.file_digest(f,'sha256').hexdigest()
print(json.dumps(out))"""
        def fetch(role):
            h=hosts[role];return json.loads(subprocess.check_output(ssh(role,['sudo','-n','python3','-c',scanner,h['root']+'/shard-trials',h['boot']]),timeout=180))
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:results=dict(zip(local,ex.map(fetch,local),strict=True))
        assert results==local
        expected.write_text(json.dumps(results,indent=2,sort_keys=True)+'\n')
    assert json.loads(expected.read_text())==local
    out=dict(trials=data,artifacts={k:len(v) for k,v in local.items()},remote_manifest_sha256=sha(expected))
    output.write_text(json.dumps(out,indent=2,sort_keys=True)+'\n');return out
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('root',type=Path);p.add_argument('output',type=Path);p.add_argument('--physical',action='store_true');a=p.parse_args();verify(a.root,a.output,a.physical)
