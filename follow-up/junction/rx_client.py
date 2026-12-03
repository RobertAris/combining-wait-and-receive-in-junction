"""Observe the two cache connections from the client on diagnostic launches."""
import contextlib
import hashlib
import json
import re
import subprocess
import time
from collections import Counter, defaultdict

from configs import HERE, OUT, change
from capacity_trial import fetch
from remote_trial import check_live, client, clroot, dump, get, put, sha, ssh
from packet_timing import read_capture, read_rows, verify_flows


def stage_capture():
    check_live()
    source = (HERE.parent / 'burst/capture_epoch.py').read_text()
    for old, new in [("'20s'", "'60s'"), ("'120000'", "'600000'"), ('port 43091', 'port 44141'),
                     ('time.monotonic()+27', 'time.monotonic()+67')]:
        source = change(source, old, new)
    compile(source, 'capture-direct', 'exec')
    path = OUT / 'inputs/capture_direct.py'
    if path.exists() and path.read_text() != source:
        raise ValueError('capture helper changed')
    path.write_text(source)
    target = clroot+'/capture_direct.py'
    put(client, path, target)
    if sha(path) != get(client, ['sha256sum', target]).split()[0]:
        raise ValueError('client capture helper hash')


@contextlib.contextmanager
def observing(folder):
    check_live()
    tag = 'wire-' + folder.name
    if not re.fullmatch(r'wire-[a-z0-9-]{1,50}', tag):
        raise ValueError('capture ID')
    local = OUT/'rx-client'/folder.name
    local.mkdir(parents=True, exist_ok=False)
    remote = clroot+'/captures/'+tag
    argv = ['taskset','-c','0','python3',clroot+'/capture_direct.py','client',tag]
    dump(local/'launch.json', dict(argv=argv, boot=client['boot'], helper=sha(OUT/'inputs/capture_direct.py')))
    with (local/'controller.log').open('x') as log:
        p = subprocess.Popen(ssh(client, argv), stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic()+8
            while p.poll() is None and time.monotonic() < deadline:
                if subprocess.run(ssh(client,['test','-s',remote+'/ready.json']),timeout=4).returncode == 0:
                    break
                time.sleep(.10)
            else:
                raise RuntimeError('client capture failed before the service window')
            yield
        finally:
            try:
                code = p.wait(timeout=74)
            except subprocess.TimeoutExpired:
                p.terminate()
                try:
                    p.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=5)
                raise
            for name in ('receipt.json','tcpdump.log'):
                (local/name).write_text(get(client,['cat',remote+'/'+name]))
            receipt = json.loads((local/'receipt.json').read_text())
            digest = fetch(client,remote+'/data.pcap',local/'client.pcap')
            if (code or receipt['exit']!=124 or receipt['ident']!=tag or not receipt['ready']
                    or receipt['boot']!=client['boot'] or receipt['role']!='client' or digest!=receipt['sha256']):
                raise ValueError('capture acquisition')


def reconstruct(folder, trial):
    """Verify the actual GET and response byte streams, retaining ACKs by socket."""
    receipt = json.loads((folder/'receipt.json').read_text())
    pcap = folder/'client.pcap'
    if (receipt['sha256']!=sha(pcap) or receipt['role']!='client'
            or receipt['bytes']!=pcap.stat().st_size or not receipt['ready'] or receipt['exit']!=124):
        raise ValueError('capture receipt')
    log=(folder/'tcpdump.log').read_text()
    drops=re.findall(r'^([0-9]+) packets dropped by kernel$', log, re.M)
    if drops != ['0']:
        raise ValueError('missing or nonzero capture drops')
    # Keep only scalar metadata after packet bytes have been verified by the reassembler.
    sizes=defaultdict(Counter)
    def count(p, stamp, index):
        sizes[p.client_port][p.direction, p.flags, len(p.payload)] += 1
    flows=read_capture(pcap, service_port=44141, on_packet=count)
    rows=read_rows(trial/'0.csv')
    measured=verify_flows(flows, rows)
    output=[]
    for conn,(port,streams) in sorted(measured.items()):
        counts=sizes[port]
        output.append(dict(conn=conn,client_port=port,requests=sum(r.conn==conn for r in rows),
                           pure_client_acks=counts[0,16,0],
                           packet_counts=[dict(direction=d,flags=f,payload=n,count=c)
                                          for (d,f,n),c in sorted(counts.items())],
                           get_and_setup_bytes=len(streams[0].data),
                           reply_and_setup_bytes=len(streams[1].data)))
    return dict(pcap_sha256=receipt['sha256'],raw_csv_sha256=sha(trial/'0.csv'),
                endpoint='client',capture_clock='client pcap timestamps',connections=output)
