"""Hash-bound, real IPv4 and optional stream checks of the exact staged borrowed receive candidate."""
from pathlib import Path
import argparse,concurrent.futures,hashlib,json,os,platform,subprocess,time
p=argparse.ArgumentParser();p.add_argument('role',choices=['peer']);a=p.parse_args()
out=Path(__file__).resolve().parents[1]/'independent-checks';base=out/'candidate'
role=a.role
path=base/'extensions/borrowed/check_peer.py'
names=['test_guest.c','test_peer.py','check_peer.py','src/junction/net/wait_recv.h']
envname='PEER_CHECK_FORCE_SOCKETPAIR'
def run(net):
    cmd=['python3','-Bu',path.name];env=dict(os.environ);env.pop(envname,None)
    if net=='pair':env[envname]='1'
    start=time.time();r=subprocess.run(cmd,cwd=path.parent,env=env,text=True,capture_output=True,timeout=80)
    ident=role+'-'+net+'-'+str(time.time_ns());log=out/(ident+'.log');log.write_text(r.stdout+r.stderr)
    sha=lambda path:hashlib.sha256(path.read_bytes()).hexdigest()
    info=dict(command=cmd,transport=net,extra_env={envname:'1'} if net=='pair' else {},host=platform.platform(),start=start,finish=time.time(),exit=r.returncode,sources={n:sha(path.parent/n) for n in names},output=log.name,output_sha256=sha(log))
    (out/(ident+'.json')).write_text(json.dumps(info,indent=2)+'\n')
    print(ident,r.returncode,flush=True);return r.returncode
with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
    checks=list(ex.map(run,['IPv4','pair']))
if any(checks):raise SystemExit(1)
