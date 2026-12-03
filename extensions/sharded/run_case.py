"""Run one guarded multicore-generator Junction or Linux reference trial and mirror complete raw files."""
import argparse,datetime,hashlib,json,os,re,shlex,subprocess,time
from pathlib import Path

repo=Path(__file__).resolve().parents[2];e=repo/'artifacts/extension-2026-12-02';ops=e/'operations'
hosts=json.loads((ops/'current-placement.json').read_text())
def ssh(role,argv):return ['ssh','-oBatchMode=yes','-oConnectTimeout=8','-oServerAliveInterval=5','-oServerAliveCountMax=2',hosts[role]['ssh'],shlex.join(list(map(str,argv)))]
def get(role,argv):return subprocess.check_output(ssh(role,argv),text=True,stderr=subprocess.STDOUT,timeout=20).strip()
def save(d,j):
    p=d/'trial.tmp';p.write_text(json.dumps(j,indent=2)+'\n');p.replace(d/'trial.json')
def mirror(role,remote,d):
    archive=d/(role+'.tar.gz');cmd=ssh(role,['sudo','-n','tar','czf','-','-C',remote,'.'])
    with archive.open('xb') as f:r=subprocess.run(cmd,stdout=f,timeout=140)
    if r.returncode:raise RuntimeError('remote archive '+role)
    import tarfile
    with tarfile.open(archive) as t:
        for m in t.getmembers():
            if not (m.isfile() or m.isdir()) or Path(m.name).is_absolute() or '..' in Path(m.name).parts:raise ValueError(m.name)
        t.extractall(d/role,filter='data')
    return hashlib.sha256(archive.read_bytes()).hexdigest()
def main():
    p=argparse.ArgumentParser();p.add_argument('ident');p.add_argument('mode',choices=['direct','wrapper','native','linux']);p.add_argument('size',type=int,choices=[64,4096]);p.add_argument('rate',type=int);p.add_argument('port',type=int);p.add_argument('--warm-seconds',type=int,default=2);p.add_argument('--measure-seconds',type=int,default=5);a=p.parse_args()
    assert time.time()<datetime.datetime.fromisoformat('2026-12-02T20:25:00-05:00').timestamp() and re.fullmatch('[a-z0-9-]{1,65}',a.ident) and 41480<=a.port<=41999 and 1000<=a.rate<=480000
    for r in hosts:assert get(r,['cat','/proc/sys/kernel/random/boot_id'])==hosts[r]['boot']
    d=e/'sharded'/a.ident;d.mkdir(parents=True,exist_ok=False);server,client=hosts['server'],hosts['client']
    sr=server['root'];cr=client['root'];rd={role:h['root']+'/shard-trials/'+a.ident for role,h in hosts.items()}
    for role in rd:get(role,['mkdir','-p',str(Path(rd[role]).parent)]);get(role,['mkdir','-m','0700',rd[role]])
    warm=a.rate*a.warm_seconds;count=a.rate*a.measure_seconds;port=str(a.port);params=['--port',port,'--registered','256','--size',str(a.size),'--warmup',str(warm),'--count',str(count)]
    if a.mode=='linux':
        assert '10.10.1.1/24' in get('server',['ip','-br','-4','addr','show',server['logical_interface']])
        server_args=['timeout','-k','3s',str(max(60,a.measure_seconds+a.warm_seconds+45))+'s','python3',sr+'/bench/calibration_peer.py','--bind',server['ipv4'],*params,'--active','64','--timeout',str(max(22,a.measure_seconds+a.warm_seconds+23)),'--worker-cpus','2,3,4,5,6,7,8,9','--output',rd['server']+'/peer']
    else:
        sched=json.loads((ops/'current-scheduler.json').read_text());pid=sched['pid'];assert get('server',['sudo','-n','readlink','/proc/'+str(pid)+'/exe'])==sr+'/baseline/lib/caladan/iokerneld'
        original='/users/jahnke/junction-329924/server';tree=original+('/native' if a.mode=='native' else '/baseline')
        uid=get('server',['id','-u'])
        server_args=['sudo','-n','env','DROP_PRIV_UID='+uid,'python3',sr+'/bench/observe_server.py','--output',rd['server']+'/server','--network-pid',str(pid),'--network-exe',sr+'/baseline/lib/caladan/iokerneld','--timeout','52','--',tree+'/build/junction/junction_run',sr+'/directpath-qs.config','--interpreter_path='+tree+'/install/bin/ld.so','--glibc_path='+tree+'/install/lib/','--',original+'/bench/echo-server','--bind',server['ipv4'],*params,'--mode',a.mode]
    client_args=['timeout','-k','4s','85s','python3',cr+'/sharded/client.py','--host',server['ipv4'],*params,'--active','64','--rate',str(a.rate),'--cpus','2,3,4,5,6,7,8,9','--drain-seconds','4','--library',cr+'/sharded/libshard.so','--output',rd['client']+'/raw','--bench-dir',cr+'/bench']
    receipt=dict(**vars(a),warmup=warm,count=count,started=time.time(),server_argv=server_args,client_argv=client_args,remote=rd,server_exit=None,client_exit=None);save(d,receipt)
    with (d/'server-controller.log').open('x') as log:
        server_proc=subprocess.Popen(ssh('server',server_args),stdout=log,stderr=subprocess.STDOUT)
        try:
            deadline=time.monotonic()+20
            while time.monotonic()<deadline and server_proc.poll() is None:
                if a.mode=='linux':ready='LISTENING '+port in (d/'server-controller.log').read_text(errors='replace')
                else:ready=subprocess.run(ssh('server',['sudo','-n','grep','-Fxq','LISTENING '+port,rd['server']+'/server/server.log']),stderr=subprocess.DEVNULL).returncode==0
                if ready:break
                time.sleep(.1)
            else:raise RuntimeError('no valid listening witness')
            with (d/'client-controller.log').open('x') as client_log:
                receipt['client_exit']=subprocess.run(ssh('client',client_args),stdout=client_log,stderr=subprocess.STDOUT,timeout=100).returncode
        finally:
            receipt['server_exit']=server_proc.wait(timeout=65);receipt['finished']=time.time();save(d,receipt)
            receipt['mirrors']={r:mirror(r,rd[r],d) for r in ['server','client']};save(d,receipt)
    print(a.ident,receipt['client_exit'],receipt['server_exit'],flush=True)
if __name__=='__main__':main()
