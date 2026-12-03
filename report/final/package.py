"""Build a supplemental archive and verify every member by streaming independent decompression."""
import argparse,hashlib,io,json,os,subprocess,tarfile
from pathlib import Path
R=Path(__file__).resolve().parents[2];ART=Path('artifacts/extension-2026-12-02');TMP={'.DS_Store','__pycache__','.git'}
def sha(path):
    with path.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def selected(kind):
    roots=['README.md','extensions/borrowed','extensions/sharded','report/final','output/pdf/wait-recv-final.pdf','output/pdf/wait-recv-presentation-final.pdf','handoff/INDEX.md','handoff/state.md','handoff/decisions.md','handoff/results.md','handoff/gotchas.md','handoff/procedures.md','handoff/open-questions.md','handoff/tasks/2026-12-02-original-final.md']
    roots += [str(ART/p) for p in ['README.md','sharded','portable-binaries','build','build-v2','correctness','stretch-light-dec02','stretch-frame-dec02','stretch-retention-dec02','stretch-smoke-dec02','placement.json','sharded-campaign.log','sharded-compare.log','sharded-second-ladder.log' ]]
    op=R/ART/'operations'; cutoff=(op/'original-physical-finished.json').stat().st_mtime_ns
    roots += [str(x.relative_to(R)) for x in op.rglob('*') if x.is_file() and x.stat().st_mtime_ns<=cutoff and x.name not in {'current-scheduler.json','followup-launch-review.md'}]
    independent=R/ART/'independent-checks'
    roots += [str(x.relative_to(R)) for x in independent.iterdir() if x.is_file() and not x.name.startswith('mc-') and x.name != 'delegate-b18b5d1499a03fde5263347f-managed-review.json']
    roots += [str(ART/'independent-checks/candidate/extensions')]
    roots += [str(d.relative_to(R)) for d in (R/ART/'managed').iterdir() if (d/'complete.patch').exists() and '+++ b/extensions/' in (d/'complete.patch').read_text()]
    files=set()
    for name in roots:
        p=R/name
        if not p.exists():raise FileNotFoundError(p)
        source=[p] if p.is_file() else (x for x in p.rglob('*') if x.is_file())
        for x in source:
            rel=x.relative_to(R);parts=rel.parts
            if TMP.intersection(parts) or x.suffix in ('.pyc','.aux','.nav','.fls','.snm','.fdb_latexmk','.toc','.out'):continue
            if x.is_symlink():raise ValueError('Unexpected symlink '+str(x))
            if any(t in x.name.lower() for t in ['private-key','id_ed25519','id_rsa']):raise ValueError('Unexpected key filename '+str(x))
            files.add(rel)
    return sorted(files,key=str)
def build(kind,dest):
    dest.mkdir(exist_ok=True,parents=True);archive=dest/(kind+'-supplement.tar.zst')
    if archive.exists():raise FileExistsError(archive)
    listed=selected(kind);want={str(p):sha(R/p) for p in listed}
    if any('\n' in s for s in want):raise ValueError('unexpected newline in filename')
    with archive.with_suffix('.pending').open('xb') as out:
        z=subprocess.Popen(['zstd','-q','-T2','-3','-c'],stdin=subprocess.PIPE,stdout=out)
        try:
            with tarfile.open(fileobj=z.stdin,mode='w|') as t:
                for name in listed:
                    info=t.gettarinfo(str(R/name),str(name));info.uid=info.gid=0;info.uname=info.gname='';info.mtime=int(info.mtime)
                    with (R/name).open('rb') as f:t.addfile(info,f)
            z.stdin.close();assert z.wait()==0
        finally:
            if z.poll() is None:z.terminate();z.wait()
    arc=archive.with_suffix('.pending');actual={}
    decomp=subprocess.Popen(['zstd','-q','-d','-c',str(arc)],stdout=subprocess.PIPE)
    try:
        with tarfile.open(fileobj=decomp.stdout,mode='r|') as t:
            for item in t:
                if not item.isfile() or item.name not in want or item.name in actual:raise ValueError(item.name)
                h=hashlib.sha256()
                with t.extractfile(item) as payload:
                    for part in iter(lambda:payload.read(1024*1024),b''):h.update(part)
                actual[item.name]=h.hexdigest()
        while decomp.stdout.read(65536):pass
        assert decomp.wait()==0
    finally:
        if decomp.poll() is None:decomp.terminate();decomp.wait()
    assert want==actual
    arc.rename(archive);d=sha(archive)
    (dest/'files.sha256').write_text(''.join(f'{h}  {p}\n' for p,h in want.items()))
    (dest/'ARCHIVES.sha256').write_text(f'{d}  {archive.name}\n')
    (dest/'archive-receipt.json').write_text(json.dumps(dict(kind=kind,files=len(want),source_bytes=sum((R/p).stat().st_size for p in listed),archive_bytes=archive.stat().st_size,archive_sha256=d,member_hashes_verified=len(actual)),indent=2)+'\n')
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('kind',choices=['junction']);p.add_argument('dest',type=Path);a=p.parse_args();build(a.kind,a.dest)
