"""Validate both switch positions, unsupported listeners, and the native test adapter."""
import argparse
import json
from pathlib import Path
import subprocess
from vm_build import OUTPUT,VM
HERE=Path(__file__).resolve().parent
def main(digest):
    records=[]
    for flavor,mode,explicit in [('shim','stock',False),('shim','native',False),('shim','native',True),('production','stock',False)]:
        dest=OUTPUT/'vm-builds'/digest/(flavor+'-1');rec=json.loads((dest/'receipt.json').read_text())
        argv=VM+['python3','-',rec['container_path'],'--mode',mode]+(['--ascii-listener'] if explicit else [])
        path=dest/('check-'+mode+('-ascii' if explicit else '')+'.log')
        if not path.exists():
            with (HERE/'service_checks.py').open('rb') as src,path.open('xb') as out:subprocess.run(argv,stdin=src,stdout=out,stderr=subprocess.STDOUT,check=True,timeout=80)
        report=json.loads(path.read_text().splitlines()[-1]);assert report['binary_sha256']==rec['sha256'] and len(report['checks'])==7
        if mode=='native' and 'backend=linux-test' not in path.read_text():raise ValueError('shim diagnostics absent')
        records.append(dict(flavor=flavor,mode=mode,explicit_ascii=explicit,report=report,argv=argv))
    dest=OUTPUT/'vm-builds'/digest/'production-1';rec=json.loads((dest/'receipt.json').read_text())
    binary=json.loads((dest.parent/'shim-1/receipt.json').read_text())['container_path']
    for listener,threads in [('127.0.0.1','2'),('proto[binary]:127.0.0.1','1'),('proto[negotiating]:127.0.0.1','1')]:
        argv=VM+['env','MEMCACHED_JUNCTION_WAIT_RECV=1',binary,'-u','nobody','-B','ascii','-l',listener,'-U','0','-t',threads,'-W','-X']
        r=subprocess.run(argv,capture_output=True,text=True,timeout=8)
        records.append(dict(args=argv,stdout=r.stdout,stderr=r.stderr,code=r.returncode))
        if r.returncode==0 or 'MEMCACHED_JUNCTION_WAIT_RECV' not in r.stderr:raise ValueError('unsupported config failed without expected diagnostic: '+r.stderr)
    (dest.parent/'functional.json').write_text(json.dumps(records,indent=2)+'\n')
    print('four TCP suites and three startup rejections passed on Linux for',digest,flush=True)
if __name__=='__main__':
    ap=argparse.ArgumentParser();ap.add_argument('digest');main(ap.parse_args().digest)
