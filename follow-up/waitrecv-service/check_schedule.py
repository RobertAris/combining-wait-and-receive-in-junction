"""Check workload realization invariance under client CPU sharding and known seed."""
from pathlib import Path
import hashlib
import json
import math
import struct
import subprocess
import sys
import tempfile

HERE=Path(__file__).resolve().parent
HDR=struct.Struct('<8sIIIIQ');ROW=struct.Struct('<QIHHB7x')

def records(folder,shards):
    output=[]
    report=json.loads((folder/'schedule.json').read_text())
    for i in range(shards):
        file=folder/f'shard-{i}.bin';data=file.read_bytes()
        magic,ident,nsh,nsock,count,end=HDR.unpack_from(data)
        assert (magic,ident,nsh,nsock,end)==(b'MCUSR1\0\0',i,shards,60,1_000_000_000)
        assert len(data)==HDR.size+count*ROW.size
        assert report['files'][file.name]==hashlib.sha256(data).hexdigest()
        rows=list(ROW.iter_unpack(data[HDR.size:]))
        assert rows==sorted(rows) and all(0<=c<60 and c%shards==i and 0<=k<4096 and op in (0,1) and t<end for t,j,c,k,op in rows)
        output+=rows
    output.sort()
    assert 9000<len(output)<11000 and all(r[1]==i for i,r in enumerate(output))
    assert 3<sum(r[-1] for r in output)<45
    assert set(r[2] for r in output)==set(range(60))
    assert report['requests']==len(output)
    assert report['schedule_sha256']==hashlib.sha256(b''.join(ROW.pack(*row) for row in output)).hexdigest()
    return output

def main():
    with tempfile.TemporaryDirectory() as root:
        ref=None
        for shards,seed in ((3,77071),(5,77071),(5,77072)):
            d=Path(root)/f'{shards}-{seed}'
            argv=[sys.executable,str(HERE/'schedule.py'),str(d),'--rate','10000','--seconds','1','--sockets','60','--shards',str(shards),'--seed',str(seed)]
            subprocess.run(argv,check=True)
            rows=records(d,shards)
            if ref is None:ref=rows
            else:assert (ref==rows)==(seed==77071)
            assert subprocess.run(argv,capture_output=True).returncode!=0
    print('Poisson plans, CPU reshaping, independent seeds, immutable output and hashes passed')
if __name__=='__main__':main()
