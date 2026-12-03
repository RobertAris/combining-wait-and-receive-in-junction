"""Write and byte-verify private portable archives, plus a manifest for clean restoration."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile

ROOT=Path(__file__).resolve().parents[2]
EXT=Path('artifacts/extension-2026-12-02')
M=EXT/'memcached-waitrecv'
B=EXT/'burst'
GROUPS=('research','burst','echo','cache-inputs','cache-trials')
PUBLICATION=('dec03-junction-operator-talk','dec03-junction-paper','dec03-wait-recv-talk','dec03-wait-recv-paper')
def sha(path):
    with path.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def selected(group):
    choices={
        'research':[Path('follow-up'),Path('extensions/sharded'),Path('benchmark'),Path('report/dec03'),Path('report/final'),Path('report/figures'),Path('handoff'),Path('AGENTS.md'),Path('README.md'),Path('docs/project-brief.md'),Path('docs/wait-recv-v1.md'),EXT/'placement.json',EXT/'operations',EXT/'managed',EXT/'independent-checks',EXT/'portable-binaries','junction.lock.json','patches/junction/wait-recv-v1.patch','docs/experiment-plan.md','handoff/tasks/2026-12-03-service-study.md','handoff/tasks/2026-12-03-course-and-publication.md','output/decks/dec03-junction-operator-talk.pptx','output/pdf/junction-service-study.pdf','output/pdf/waitrecv-memcached.pdf','output/pdf/junction-service-slides.pdf',*[Path('output/pdf')/(name+'.pdf') for name in PUBLICATION]],
        'burst':[B],
        'echo':[EXT/'echo-max-private',EXT/'sharded/client-stage.json',EXT/'sharded/identity-final.json'],
        'cache-inputs':[M/'async-sender', M/'layout-probe', M/'inputs',M/'vm-builds',M/'vm-patch-fixes',M/'client-builds',M/'deployment',M/'review',M/'analysis',M/'schedules',M/'held-plan.json'],
        'cache-trials':[M/'runs'],
    }
    files=set()
    if group=='research':
        choices[group].extend([Path('.ai-lab/project.json'), Path('ONBOARD.md'),
                               Path('scripts'), Path('patches/junction')])
    for rel in choices[group]:
        p=ROOT/rel
        if not p.exists():continue
        for x in p.rglob('*') if p.is_dir() else [p]:
            if any(v in {'.git','__pycache__','.DS_Store','remote-archives'} for v in x.parts) or x.name.endswith('.pyc') or x.name in ('.operator.lock','controller.lock','absolute-release.lock'):continue
            if x.is_symlink():raise ValueError('declare symlink explicitly: '+str(x))
            if x.is_file():files.add(x.relative_to(ROOT))
    if group=='cache-inputs':
        files.update(x.relative_to(ROOT) for x in (ROOT/M).iterdir() if x.is_file())
    if not files:raise ValueError('empty archive group '+group)
    return sorted(files)
def verify(archive,wanted):
    actual={}
    proc=subprocess.Popen(['zstd','-q','-dc',str(archive)],stdout=subprocess.PIPE)
    try:
        with tarfile.open(fileobj=proc.stdout,mode='r|') as tf:
            for entry in tf:
                if not entry.isfile() or entry.name in actual or entry.name not in wanted:raise ValueError('unexpected member '+entry.name)
                actual[entry.name]=hashlib.file_digest(tf.extractfile(entry),'sha256').hexdigest()
    finally:
        proc.stdout.close();status=proc.wait()
    if status or actual!=wanted:raise ValueError('verification failed '+str(archive))
def build(group,dest):
    dest.mkdir(parents=True,exist_ok=True)
    archive=dest/(group+'.tar.zst');manifest=dest/(group+'-files.json')
    if archive.exists() or manifest.exists():raise ValueError('existing package '+group)
    files=selected(group);wanted={};tmp=dest/(group+'.pending.tar.zst')
    with tmp.open('xb') as of:
        proc=subprocess.Popen(['zstd','-q','-3','-T2','-c'],stdin=subprocess.PIPE,stdout=of)
        try:
            with tarfile.open(fileobj=proc.stdin,mode='w|',format=tarfile.PAX_FORMAT,dereference=True) as tf:
                for f in files:
                    path=ROOT/f;name=str(f);wanted[name]=sha(path)
                    info=tf.gettarinfo(str(path),arcname=name);info.uid=info.gid=0;info.uname=info.gname=''
                    with path.open('rb') as src:tf.addfile(info,src)
        finally:
            proc.stdin.close();status=proc.wait()
        if status:raise ValueError('compression failed')
    verify(tmp,wanted);tmp.rename(archive)
    manifest.write_text(json.dumps(wanted,indent=2)+'\n')
    receipt=dict(group=group,members=len(wanted),archive_bytes=archive.stat().st_size,sha256=sha(archive),manifest_sha256=sha(manifest))
    (dest/(group+'-receipt.json')).write_text(json.dumps(receipt,indent=2)+'\n');print(json.dumps(receipt),flush=True)
def seal(dest):
    receipts = {}
    for group in GROUPS:
        receipt = dest / (group+'-receipt.json')
        r = json.loads(receipt.read_text())
        if r['group'] != group or sha(dest/(group+'.tar.zst')) != r['sha256'] or sha(dest/(group+'-files.json')) != r['manifest_sha256']:
            raise ValueError('group identity or contents differ: '+group)
        receipts[group] = sha(receipt)
    with (dest/'release.json').open('x') as f:
        json.dump(dict(version=2,receipts=receipts),f,indent=2)
        f.write('\n')

def restore(dest,target):
    release = dest/'release.json'
    if release.exists():
        expected = json.loads(release.read_text())
        if expected['version'] != 2 or set(expected['receipts']) != set(GROUPS):
            raise ValueError('incomplete private release')
        for group, digest in expected['receipts'].items():
            if sha(dest/(group+'-receipt.json')) != digest:
                raise ValueError('receipt changed: '+group)
        groups = GROUPS
    else:
        if any(dest.glob('echo*')):
            raise ValueError('new five-group release requires its seal')
        groups = ('research','burst','cache-inputs','cache-trials')
    target.mkdir(parents=True,exist_ok=False)
    for group in groups:
        p=dest/(group+'.tar.zst');m=dest/(group+'-files.json');r=json.loads((dest/(group+'-receipt.json')).read_text())
        if sha(p)!=r['sha256'] or sha(m)!=r['manifest_sha256']:raise ValueError('distribution digest')
        expected=json.loads(m.read_text());observed={}
        proc=subprocess.Popen(['zstd','-q','-dc',str(p)],stdout=subprocess.PIPE)
        try:
            with tarfile.open(fileobj=proc.stdout,mode='r|') as tf:
                for entry in tf:
                    n=entry.name;f=target/n
                    if n not in expected or not entry.isfile() or n in observed or not f.resolve().is_relative_to(target.resolve()):raise ValueError('archive path')
                    f.parent.mkdir(parents=True,exist_ok=True)
                    with f.open('xb') as out:shutil.copyfileobj(tf.extractfile(entry),out)
                    os.chmod(f,entry.mode&0o777)
                    observed[n]=sha(f)
        finally:proc.stdout.close();status=proc.wait()
        if status or expected!=observed:raise ValueError('restoration differs')
        print(group,'restored',len(observed),flush=True)
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('action',choices=(*GROUPS,'seal','restore'));p.add_argument('dest',type=Path);p.add_argument('--target',type=Path)
    a=p.parse_args()
    if a.action=='restore':restore(a.dest,a.target)
    elif a.action=='seal':seal(a.dest)
    else:build(a.action,a.dest)
