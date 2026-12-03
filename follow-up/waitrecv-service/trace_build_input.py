"""Recreate the diagnostic-only tail-retention change against the exact release tarball."""
import hashlib
from pathlib import Path
import subprocess
import tarfile
import tempfile
from vm_build import HERE,OUTPUT,TAR

def main():
    tgz=OUTPUT/'inputs/memcached-1.6.24.tar.gz'
    if hashlib.sha256(tgz.read_bytes()).hexdigest()!=TAR:raise ValueError('upstream archive identity')
    with tempfile.TemporaryDirectory() as scratch:
        root=Path(scratch)
        with tarfile.open(tgz) as tf:tf.extractall(root,filter='data')
        d=root/'memcached-1.6.24'
        def git(*args):return subprocess.check_output(['git',*args],cwd=d)
        git('init','-q');git('add','-f','--','.');tree=git('write-tree').decode().strip()
        git('apply','--index',str(HERE/'memcached-waitrecv.patch'))
        target=d/'memcached.c';s=target.read_text()
        old="""    if (worker->trace_count == junction_recv_trace_limit) {
        worker->trace_dropped++;
        return;
    }
    struct junction_recv_trace *record = &worker->trace[worker->trace_count++];"""
        new="""    size_t index;
    if (worker->trace_count == junction_recv_trace_limit) {
        index = worker->trace_dropped++ % junction_recv_trace_limit;
    } else {
        index = worker->trace_count++;
    }
    struct junction_recv_trace *record = &worker->trace[index];"""
        if s.count(old)!=1:raise ValueError('trace capture anchor')
        s=s.replace(old,new)
        a='struct junction_recv_trace *record = &worker->trace[i];'
        b='size_t first = worker->trace_dropped % worker->trace_count;\n        struct junction_recv_trace *record = &worker->trace[(first + i) % worker->trace_count];'
        if s.count(a)!=1:raise ValueError('trace export anchor')
        target.write_text(s.replace(a,b))
        for name,data in [('trace-tail-only.patch',git('diff','--full-index','--','memcached.c')),
                          ('memcached-waitrecv-trace-tail.patch',git('diff','--full-index',tree))]:
            path=HERE/name
            if path.exists() and path.read_bytes()!=data:raise ValueError('diagnostic source drift')
            path.write_bytes(data)
if __name__=='__main__':main()
