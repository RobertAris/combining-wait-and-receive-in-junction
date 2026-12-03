"""Check that the application patch applies exactly to pinned, otherwise pristine source."""
import hashlib
import shutil
from pathlib import Path
import subprocess
import tarfile
import tempfile

root=Path(__file__).resolve().parents[2]
app=Path(__file__).resolve().parent
inputs=root/'artifacts/extension-2026-12-02/memcached-waitrecv/inputs'
import json
source=json.loads((inputs/'source.json').read_text())
archive=inputs/'memcached-1.6.24.tar.gz'
files=json.loads((inputs/'upstream-files.json').read_text())
with tempfile.TemporaryDirectory() as tmp:
    tree=Path(tmp)/'memcached-1.6.24'
    if archive.exists():
        assert hashlib.sha256(archive.read_bytes()).hexdigest()==source['sha256']
        with tarfile.open(archive) as tar:tar.extractall(tmp,filter='data')
    else:
        shutil.copytree(inputs/'upstream',tree)
    for name,digest in files.items():
        assert hashlib.sha256((tree/name).read_bytes()).hexdigest()==digest, name
    patch=app/'memcached-waitrecv.patch'
    subprocess.run(['git','apply','--check','--whitespace=nowarn',str(patch)],cwd=tree,check=True)
    subprocess.run(['git','apply','--whitespace=nowarn',str(patch)],cwd=tree,check=True)
    assert (tree/'junction_wait_recv.h').read_bytes()==(inputs/'junction_wait_recv.h').read_bytes(), 'Junction ABI drift'
    print('Pinned source archive, application patch reconstruction and native ABI match.')
