"""Generate and verify matched stock best-effort configurations for direct experiments."""
import hashlib
import io
import json
import os
import tarfile
from configs import HERE, MODES, OUT, change
from remote_trial import check_live, dump, get, put, raw, server, sha, svcroot
from worker_capture import generate


def profile(wake, output, delay):
    if wake not in ('fast','slow','hw','shared','smt','twocore','stockmask') or output not in ('pipe','file') or delay not in (1,10):
        raise ValueError('unsupported worker configuration')
    if output == 'pipe':
        if delay != 10 or wake in ('hw','shared','smt','twocore','stockmask'):
            raise ValueError('pipe replay is only qualified for stock worker settings')
        return 'guest_worker.py' if wake=='fast' else 'guest_slow.py'
    return f'guest_file_{wake}_{delay}.py'


def settings():
    return os.environ.get('JUNCTION_WORKER_OUTPUT','pipe'), int(os.environ.get('JUNCTION_BE_QDELAY','10'))


def publish():
    check_live()
    source=HERE.parent/'ias/guest_worker.py'
    original=generate(source.read_bytes()).decode()
    manifest={}
    for wake in ('fast','slow','hw'):
        for delay in (1,10):
            name=profile(wake,'file',delay)
            data=original
            if wake=='slow':
                data=change(data,"'no_hw_qdel', 'numanode'","'no_hw_qdel', 'noidlefastwake', 'numanode'")
            elif wake=='hw':
                data=change(data,"'no_hw_qdel', 'numanode'","'noidlefastwake', 'numanode'")
            if delay!=10:
                data=change(data,'runtime_priority be\nruntime_quantum_us 0',f'runtime_priority be\nruntime_qdelay_us {delay}\nruntime_quantum_us 0')
            path=OUT/'inputs'/name
            if path.exists() and path.read_text()!=data:raise ValueError('worker input drift '+name)
            compile(data,name,'exec')
            path.write_text(data)
            put(server,path,svcroot+'/'+name)
            if sha(path)!=get(server,['sha256sum',svcroot+'/'+name]).split()[0]:raise ValueError('worker deploy hash')
            manifest[name]=sha(path)
    dump(OUT/'file-worker-inputs.json',manifest)


def verify_config(name,mode,output,delay):
    folder=raw/'ias/guests'/name
    cmd=json.loads((folder/'command.json').read_text())
    if cmd[-3]!=svcroot+'/'+profile(MODES[mode][0],output,delay):
        raise ValueError(f'{name} used an unexpected worker supervisor')
    expected=('host_addr 10.10.1.3\nhost_netmask 255.255.255.0\nhost_gateway 10.10.1.2\n'
              'runtime_kthreads 1\nruntime_spinning_kthreads 0\nruntime_guaranteed_kthreads 0\nruntime_priority be\n'
              + (f'runtime_qdelay_us {delay}\n' if delay!=10 else '') + 'runtime_quantum_us 0\nenable_directpath qs\n')
    with tarfile.open(folder/'evidence.tar.gz') as archive:
        config=archive.extractfile('./runtime.config').read()
        rec=json.load(archive.extractfile('./receipt.json'))
    if config!=expected.encode() or hashlib.sha256(config).hexdigest()!=rec['runtime_config_sha256']:
        raise ValueError('worker configuration witness mismatch')


if __name__=='__main__':
    publish()
