"""Reconstruct a physical trace's connection-level batch evidence and its actual scope."""
import argparse
import json
from pathlib import Path
import re
import tarfile
from physical import OUTPUT,raw,sha,validate_epoch,checked_manifest
from metrics import analyze
from peer_mapping import decode as mapping
from batch_decode import decode
def main(tag):
    f=OUTPUT/'runs'/tag;g=json.loads((f/'client/group.json').read_text());l=json.loads((f/'launch.json').read_text())
    p=OUTPUT/'schedules'/f"r{l['rate']}-s{l['seed']}-n{l['shards']}"
    checked_manifest(p,l['rate'],l['seed'],l['shards'])
    if l['mode']!='diagnostic' or g['vm'] or not g['complete'] or g['binary_sha256']!=json.loads((OUTPUT/'deployment/installed.json').read_text())['client_elf']:
        raise ValueError('invalid physical diagnostic')
    cfg=validate_epoch(raw/'services'/tag,'diagnostic')
    service_end=json.loads((raw/'services'/tag/'controller-end.json').read_text())
    score=analyze(p,f/'client')
    if (not service_end['ready'] or service_end['issues'] or service_end['exit'] or service_end['error']
            or not score['external_ok'] or score['total_scheduled']!=score['total_validated']
            or not score['fixed_shape'] or g['plan_sha256']!=l['plan_sha256']
            or cfg['diagnostic_elf']==cfg['server_elf'] or not (raw/'services'/tag/'graceful.json').is_file()):
        raise ValueError('diagnostic workload or software does not match')
    peers=mapping(g,1200)
    archive=raw/'services'/tag/'host.tar.gz'
    with tarfile.open(archive) as t:log=t.extractfile('./service.log').read().decode(errors='replace')
    trace=[s[s.index('junction_wait_recv trace '):] for s in log.splitlines() if 'junction_wait_recv trace ' in s]
    summaries=[v for v in log.splitlines() if 'positive_sockets_0_to_8=' in v]
    if len(summaries)!=1 or not trace:raise ValueError('checked guest diagnostic missing')
    fields=dict(re.findall(r'(\w+)=([\d,]+)',summaries[0]))
    if len(trace)!=int(fields['trace_records']):raise ValueError('incomplete diagnostic transfer')
    # The ring contains the most recent records. Its first retained wait may be partial.
    if int(fields['trace_dropped']):
        partial=re.search(r'\bwait=(\d+)',trace[0])[1]
        trace=[r for r in trace if re.search(r'\bwait=(\d+)',r)[1]!=partial]
    result=decode(p,peers,'\n'.join(trace),4_000_000_000)
    result.update(physical=True,all_epoch=fields,archive_sha256=sha(archive),client_sha256=sha(f/'client/group.json'),cpu_layout=g['cpus'])
    (f/'peers.json').write_text(json.dumps(peers,indent=2)+'\n')
    (f/'diagnostic.json').write_text(json.dumps(result,indent=2)+'\n')
if __name__=='__main__':
    a=argparse.ArgumentParser();a.add_argument('tag');main(a.parse_args().tag)
