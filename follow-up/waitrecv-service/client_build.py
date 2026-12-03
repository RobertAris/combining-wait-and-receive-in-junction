"""Compile a hash-named x86 client in the same private Linux build environment."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
from vm_build import OUTPUT,VM

def build(source):
    digest=hashlib.sha256(source.read_bytes()).hexdigest()
    out=OUTPUT/'client-builds'/digest;out.mkdir(parents=True,exist_ok=True)
    if (out/'receipt.json').exists():
        rec=json.loads((out/'receipt.json').read_text())
        if hashlib.sha256((out/'usr_client').read_bytes()).hexdigest()!=rec['elf']:raise ValueError('changed client')
        return out/'usr_client'
    (out/'usr_client.c').write_bytes(source.read_bytes())
    script="""set -eu
dir=/work/usr-client-$1
mkdir -p "$dir"
cd "$dir"
cat > usr_client.c
echo "$1  usr_client.c" | sha256sum -c -
gcc-13 -O3 -g -std=c11 -Wall -Wextra -Werror usr_client.c -o usr_client
gcc-13 --version
file usr_client
readelf -n usr_client
ldd usr_client
sha256sum usr_client
"""
    args=VM+['sh','-c',script,'build',digest]
    (out/'command.json').write_text(json.dumps(args,indent=2))
    with source.open('rb') as f,(out/'build.log').open('xb') as logs:subprocess.run(args,stdin=f,stdout=logs,stderr=subprocess.STDOUT,check=True,timeout=60)
    path=f'/work/usr-client-{digest}/usr_client'
    with (out/'usr_client').open('xb') as f:subprocess.run(VM+['cat',path],stdout=f,check=True,timeout=30)
    elf=hashlib.sha256((out/'usr_client').read_bytes()).hexdigest()
    if subprocess.check_output(VM+['sha256sum',path],text=True).split()[0]!=elf:raise ValueError('transfer differs')
    (out/'receipt.json').write_text(json.dumps(dict(source=digest,elf=elf,container_path=path),indent=2)+'\n')
    return out/'usr_client'
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('source',type=Path);print(build(p.parse_args().source))
