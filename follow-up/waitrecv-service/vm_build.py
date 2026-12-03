"""Build a hash-named patch snapshot in the private x86 Linux development container."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile

HERE=Path(__file__).resolve().parent
OUTPUT=HERE.parents[1]/'artifacts/extension-2026-12-02/memcached-waitrecv'
VM=['/private/tmp/junction-private-builder-20261202/lima-command','shell','junction-dev-20261202','sudo','nerdctl','exec','-i','junction-memcached-vm']
TAR='f905ec0b38432a8a80bccd04e90e74d5ecba98b8f647e5d61e4bb54085a7a422'
BUILD="""set -eu
umask 077
dest=/work/wr-$1-$2-$4
mkdir "$dest"
cd "$dest"
tar xzf -
echo "$1  change.patch" | sha256sum -c -
echo "$3  upstream.tgz" | sha256sum -c -
mkdir src
tar xzf upstream.tgz --strip-components=1 -C src
cd src
patch -s -p1 < ../change.patch
export CC=gcc-13
if [ "$2" = shim ]; then export CPPFLAGS=-DMEMCACHED_JUNCTION_WAIT_RECV_TEST; fi
./configure
make -j2 memcached
./memcached -V
sha256sum memcached junction_wait_recv.h
ldd memcached
"""
def main():
    ap=argparse.ArgumentParser();ap.add_argument('patch',type=Path);ap.add_argument('mode',choices=['shim','production']);ap.add_argument('--attempt',type=int,default=1);a=ap.parse_args()
    if not 1<=a.attempt<=9:raise ValueError('invalid attempt')
    data=a.patch.read_bytes();digest=hashlib.sha256(data).hexdigest()
    dest=OUTPUT/'vm-builds'/digest/(a.mode+'-'+str(a.attempt))
    dest.mkdir(parents=True,exist_ok=False)
    (dest/'input.patch').write_bytes(data)
    with (dest/'input.tar.gz').open('xb') as stream,tarfile.open(fileobj=stream,mode='w:gz') as t:
        t.add(OUTPUT/'inputs/memcached-1.6.24.tar.gz',arcname='upstream.tgz')
        t.add(dest/'input.patch',arcname='change.patch')
    args=VM+['sh','-c',BUILD,'builder',digest,a.mode,TAR,str(a.attempt)]
    (dest/'command.json').write_text(json.dumps(args,indent=2)+'\n')
    with (dest/'input.tar.gz').open('rb') as stream,(dest/'build.log').open('xb') as log:
        subprocess.run(args,stdin=stream,stdout=log,stderr=subprocess.STDOUT,check=True,timeout=420)
    source=f'/work/wr-{digest}-{a.mode}-{a.attempt}/src/memcached'
    with (dest/'memcached').open('xb') as out:subprocess.run(VM+['cat',source],stdout=out,check=True,timeout=60)
    sha=hashlib.sha256((dest/'memcached').read_bytes()).hexdigest()
    remote=subprocess.check_output(VM+['sha256sum',source],text=True).split()[0]
    if remote!=sha:raise ValueError('VM binary transfer differs')
    (dest/'receipt.json').write_text(json.dumps(dict(sha256=sha,patch_sha256=digest,upstream_sha256=TAR,mode=a.mode,container_path=source),indent=2)+'\n')
    print(a.mode,digest,sha,flush=True)
if __name__=='__main__':main()
