"""Check deployed executables against the immutable portable packages and probe source."""
import argparse,hashlib,json,subprocess,sys,time
from pathlib import Path
from stage import firmware
from run_case import get,hosts,repo,e
def collect(label):
    base=repo/'artifacts/cloudlab-2026-12-01/morning/evening';sr='/users/jahnke/junction-329924/server/'
    names=['baseline/build/junction/junction_run','native/build/junction/junction_run','bench/echo-server']
    remote={p:get('server',['sha256sum',sr+p]).split()[0] for p in names};expect={}
    for n in names[:2]:
        expect[n]={}
        for kit in ['runtime-portable-v2','runtime-admission']:
            out=subprocess.check_output(['tar','-xOf',str(base/(kit+'.tar.zst')),n])
            expect[n][kit]=hashlib.sha256(out).hexdigest()
    expect[names[-1]]={}
    for n in ['study-tools-final','study-tools-evening-v2']:
        out=subprocess.check_output(['tar','-xOf',str(base/(n+'.tar.gz')),'bench/echo-server'])
        expect[names[-1]][n]=hashlib.sha256(out).hexdigest()
    assert all(remote[k] in values.values() for k,values in expect.items()),(remote,expect)
    peer=get('server',['sha256sum',hosts['server']['root']+'/bench/calibration_peer.py']).split()[0]
    assert peer==hashlib.sha256((repo/'benchmark/calibration_peer.py').read_bytes()).hexdigest()
    extra=firmware();assert extra==json.loads((e/'sharded/client-stage.json').read_text())['firmware']
    result=dict(timestamp=time.time(),label=label,host=hosts['server']['boot'],original_elfs=remote,portable_packages=expect,calibration_peer=peer,client_firmware=extra)
    (e/'sharded'/('identity-'+label+'.json')).write_text(json.dumps(result,indent=2)+'\n')
if __name__=='__main__':collect(sys.argv[1])
