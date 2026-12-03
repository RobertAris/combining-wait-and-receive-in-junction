"""Stage and run a paired Memcached receive-path experiment on the private CloudLab link."""
import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import time

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[1]
sys.path.insert(0,str(HERE.parent/'junction'))
from configs import OUT,change,expected,phase
from remote_trial import check_live,client,clroot,dump,get,put,raw,server,service,sha,ssh,stop_owned,svcroot
from vm_build import OUTPUT
from metrics import analyze

PORT=44251
INSTALL=OUTPUT/'deployment'
RUNTIME='native/build/junction/junction_run'
NATIVE_SHA='e7517755043732bbfe35af584157035a6639b2c960f8a18e6e93b03eeda7635a'
def immutable(path,data):
    path.parent.mkdir(parents=True,exist_ok=True)
    if path.exists():
        if path.read_bytes()!=data:raise ValueError('immutable file differs '+str(path))
    else:
        with path.open('xb') as stream:stream.write(data)
def write(path,obj):
    immutable(path,(json.dumps(obj,indent=2)+'\n').encode())

def stage(binary,client_binary):
    check_live()
    receipt=json.loads((binary.parent/'receipt.json').read_text())
    if receipt['mode']!='production' or sha(binary)!=receipt['sha256'] or receipt['patch_sha256']!=sha(HERE/'memcached-waitrecv.patch'):
        raise ValueError('physical server needs the verified production build')
    exesha=sha(binary);binary_rel='waitrecv-service/'+exesha+'/memcached'
    target=svcroot+'/'+binary_rel
    runtime=server['root']+'/'+RUNTIME
    if get(server,['sha256sum',runtime]).split()[0]!=NATIVE_SHA:raise ValueError('native runtime differs')
    get(server,['mkdir','-p',str(Path(target).parent)]);put(server,binary,target);get(server,['chmod','755',target])
    manifest=json.loads((raw/'server-software.json').read_text())
    if manifest!=json.loads(get(server,['cat',svcroot+'/software.json'])):raise ValueError('stock software differs')
    ring_patch=sha(HERE/'memcached-waitrecv-trace-tail.patch')
    ring_build=OUTPUT/'vm-builds'/ring_patch/'production-1'
    ring_receipt=json.loads((ring_build/'receipt.json').read_text())
    ring_sha=sha(ring_build/'memcached')
    if ring_receipt['sha256']!=ring_sha or ring_receipt['patch_sha256']!=ring_patch:raise ValueError('diagnostic binary drift')
    ring_rel='waitrecv-service/'+ring_sha+'/memcached';ring_target=svcroot+'/'+ring_rel
    get(server,['mkdir','-p',str(Path(ring_target).parent)]);put(server,ring_build/'memcached',ring_target);get(server,['chmod','755',ring_target])
    manifest.update({target:exesha,ring_target:ring_sha,runtime:NATIVE_SHA})
    manifest_bytes=(json.dumps(manifest,indent=2)+'\n').encode()
    man=INSTALL/('usr-software-'+hashlib.sha256(manifest_bytes).hexdigest()[:16]+'.json')
    immutable(man,manifest_bytes);put(server,man,svcroot+'/'+man.name)
    template=(OUT/'inputs/host_fast10.py').read_text()
    if sha(OUT/'inputs/host_fast10.py')!=json.loads((OUT/'config-input-digests.json').read_text())['host_fast10.py']:raise ValueError('stock profile differs')
    profiles={};scripts={}
    for mode in ('stock','native','diagnostic'):
        script=change(template,"MEMCACHED = 'service-bin/usr/bin/memcached'","MEMCACHED = "+repr(ring_rel if mode=='diagnostic' else binary_rel))
        script=change(script,"RUNTIME = 'baseline/build/junction/junction_run'","RUNTIME = "+repr(RUNTIME))
        script=change(script,"manifest_path = base / 'software.json'","manifest_path = base / "+repr(man.name))
        script=change(script,"tree = ROOT / 'baseline'","tree = ROOT / 'native'")
        script=change(script,"'-c', '256', '-B', 'ascii'","'-c', '2048', '-B', 'ascii', '-W', '-X', '-A'")
        envargs=['--env','MEMCACHED_JUNCTION_WAIT_RECV='+('0' if mode=='stock' else '1')]
        if mode=='diagnostic':envargs.append('MEMCACHED_JUNCTION_WAIT_RECV_TRACE=65536')
        script=change(script,"'--ld_path=' + private_lib, f'--uid=", "'--ld_path=' + private_lib, *"+repr(envargs)+", f'--uid=")
        script=change(script,"context.update(argv=cmd,",f"assert a.port == {PORT} and a.stack == 'junction' and a.threads == 1 and a.cpu == 4\n        context.update(usr_mode={mode!r}, argv=cmd,")
        # The in-band graceful shutdown flushes the real guest's diagnostic counters.
        script=change(script,"if reason != 'requested' or verified is None or child.returncode is None:",
                      "if verified is not None and child.returncode == 0 and reason == 'child_exit' and error is None and (folder/'GRACEFUL').is_file() and (folder/'GRACEFUL').read_text() == a.launch_token:\n        return\n    if reason != 'requested' or verified is None or child.returncode is None:")
        suffix=hashlib.sha256(script.encode()).hexdigest()[:16];name=f'host_usr_{mode}_{suffix}.py';scripts[mode]=name;compile(script,name,'exec');path=INSTALL/name;immutable(path,script.encode())
        put(server,path,svcroot+'/'+name);profiles[mode]=sha(path)
    crec=json.loads((client_binary.parent/'receipt.json').read_text())
    if crec['elf']!=sha(client_binary) or crec['source']!=sha(HERE/'usr_client.c'):raise ValueError('Linux build differs from checked client')
    checklogs=list(client_binary.parent.glob('vm-functional-*.log'))
    if not any('"linux_functional": true' in x.read_text() and crec['elf'] in x.read_text() for x in checklogs):
        raise ValueError('Linux client functional validation missing')
    csha=sha(client_binary);cr=clroot+'/usr-bin/'+csha
    get(client,['mkdir','-p',cr,clroot+'/usr-plans',clroot+'/usr-runs'])
    put(client,client_binary,cr+'/usr_client');get(client,['chmod','755',cr+'/usr_client'])
    for f in ('group.py','service_checks.py'):
        out=('group_usr_' if f=='group.py' else 'usr_checks_')+sha(HERE/f)[:16]+'.py';put(client,HERE/f,clroot+'/'+out)
    write(INSTALL/'installed.json',dict(server_elf=exesha,diagnostic_elf=ring_sha,diagnostic_path=ring_target,diagnostic_patch=ring_patch,client_elf=csha,runtime=NATIVE_SHA,server_path=target,client_path=cr+'/usr_client',
            profiles=profiles,scripts=scripts,client_grouppath=clroot+'/group_usr_'+sha(HERE/'group.py')[:16]+'.py',client_checkmodule='usr_checks_'+sha(HERE/'service_checks.py')[:16],config_sha256=sha(OUT/'inputs/foreground-fast10.config'),client_code=sha(HERE/'usr_client.c'),
            client_group=sha(HERE/'group.py'),app_patch=receipt['patch_sha256'],client_checks=sha(HERE/'service_checks.py')))

def validate_epoch(ep,mode):
    cfg=json.loads((INSTALL/'installed.json').read_text())
    run=json.loads((ep/'verified-server.json').read_text())
    elf=cfg['diagnostic_elf'] if mode=='diagnostic' else cfg['server_elf']
    app=cfg['diagnostic_path'] if mode=='diagnostic' else cfg['server_path']
    argv=run['argv'];i=argv.index('--env');j=argv.index('--')
    wanted=['MEMCACHED_JUNCTION_WAIT_RECV='+('0' if mode=='stock' else '1')]
    if mode=='diagnostic':wanted.append('MEMCACHED_JUNCTION_WAIT_RECV_TRACE=65536')
    cmd=json.loads((ep/'command.json').read_text())
    if svcroot+'/'+cfg['scripts'][mode] not in cmd:raise ValueError('unregistered foreground supervisor')
    if (run['usr_mode']!=mode or run['runtime_sha256']!=cfg['runtime'] or run['server_elf_sha256']!=elf
        or run['mapped']['memcached']['sha256']!=elf or run['scheduler_argv']!=expected('fast')
        or run['threads']!=1 or not run['mapped']['libevent']['sha256'] or argv[i+1:i+1+len(wanted)]!=wanted
        or argv[j+1:]!=[app,'-l',server['ipv4'],'-p',str(PORT),'-U','0','-t','1','-m','64','-c','2048','-B','ascii','-W','-X','-A']
        or hashlib.sha256(run['config_text'].encode()).hexdigest()!=cfg['config_sha256']):
        raise ValueError('foreground identity, receive mode, or CPU allocation differs')
    return cfg

def close_guest(ep):
    verified=json.loads((ep/'verified-server.json').read_text());token=verified['launch_token']
    path=svcroot+'/services/'+ep.name
    get(server,['sudo','-n','python3','-c',stop_owned,path,token,server['boot'],'inspect'])
    mark="from pathlib import Path;import sys,json;d=Path(sys.argv[1]);t=sys.argv[2];assert json.loads((d/'verified-server.json').read_text())['launch_token']==t;f=(d/'GRACEFUL').open('x');f.write(t);f.close()"
    get(server,['sudo','-n','python3','-c',mark,path,token])
    code="import socket;s=socket.create_connection(('10.10.1.1',44251),2);s.settimeout(8);s.sendall(b'shutdown graceful\\r\\n');assert s.recv(128)==b'';s.close()"
    get(client,['python3','-c',code],timeout=10)
    deadline=time.monotonic()+30
    while not time.monotonic()>deadline:
        r=subprocess.run(ssh(server,['sudo','-n','cat',path+'/stop.json']),capture_output=True,timeout=5)
        if not r.returncode:
            stopped=json.loads(r.stdout)
            if stopped['reason']!='child_exit' or stopped['returncode']!=0 or not stopped['verified'] or stopped['error']:
                raise ValueError('incomplete in-band guest shutdown '+str(stopped))
            write(ep/'graceful.json',dict(token=token,stop=stopped));return
        time.sleep(.12)
    raise TimeoutError('guest did not finish the requested graceful shutdown')

def smoke(attempt,small=False,modes=('stock','native')):
    for mode in modes:
        tag=f'usr-{"small" if small else "smoke"}{attempt}-{mode}'
        with phase('fast10'),service('junction',tag,PORT,seconds=110,junction_profile='usr_'+mode) as ep:
            cfg=validate_epoch(ep,mode)
            code="import json,sys;sys.path.insert(0,sys.argv[1]);import importlib;m=importlib.import_module(sys.argv[2]);print(json.dumps(m.exercise('10.10.1.1',44251)))"
            if small:
                # Exercise the fixed two-byte workload and its four-command pipeline.
                code = """import socket,json
with socket.create_connection(('10.10.1.1',44251),timeout=4) as s,s.makefile('rb') as f:
    s.sendall(b'set k0000000000000000001 0 0 2\\r\\n01\\r\\n')
    assert f.readline()==b'STORED\\r\\n'
    s.sendall(b'get k0000000000000000001\\r\\n'*4)
    reply=b'VALUE k0000000000000000001 0 2\\r\\n01\\r\\nEND\\r\\n'
    assert f.read(len(reply)*4)==reply*4
print(json.dumps(['exact two-byte SET','four pipelined validated GETs']))"""
            try:
                value=json.loads(get(client,['python3','-c',code,clroot,cfg['client_checkmodule']],timeout=65))
            except subprocess.CalledProcessError as exc:
                (ep/'functional-client-error.log').write_text(str(exc.output))
                print(exc.output,flush=True)
                raise
            write(ep/'tcp-functional.json',value);close_guest(ep)
        print(tag,'TCP checks passed',flush=True)

def checked_manifest(folder,rate,seed,nsh):
    manifest=json.loads((folder/'schedule.json').read_text())
    expected_args=dict(rate=rate,seed=seed,shards=nsh,sockets=1200,seconds=12)
    if any(manifest['arguments'].get(k)!=v for k,v in expected_args.items()):
        raise ValueError('schedule manifest disagrees with requested workload')
    return manifest

def plan(rate,seed,nsh):
    name=f'r{rate}-s{seed}-n{nsh}';p=OUTPUT/'schedules'/name
    p.parent.mkdir(exist_ok=True)
    if not p.exists():subprocess.run([sys.executable,str(HERE/'schedule.py'),str(p),'--rate',str(rate),'--seconds','12','--sockets','1200','--shards',str(nsh),'--seed',str(seed)],check=True)
    manifest=checked_manifest(p,rate,seed,nsh);remote=clroot+'/usr-plans/'+name
    get(client,['mkdir','-p',remote])
    for n,h in manifest['files'].items():
        if sha(p/n)!=h:raise ValueError('plan digest differs')
    observed=get(client,['ls','-A',remote]).splitlines()
    if 'schedule.json' not in observed:
        for n in manifest['files']:put(client,p/n,remote+'/'+n)
        put(client,p/'schedule.json',remote+'/schedule.json')
    if get(client,['sha256sum',remote+'/schedule.json']).split()[0]!=sha(p/'schedule.json'):raise ValueError('remote schedule differs')
    return p,remote

def download(remote,folder):
    archive=folder/'client.tar.gz'
    with archive.open('xb') as out:
        subprocess.run(ssh(client,['tar','czf','-','-C',remote,'.']),stdout=out,timeout=200,check=True)
    extracted=folder/'client';extracted.mkdir()
    with tarfile.open(archive) as tf:
        for entry in tf:
            if entry.name=='.':continue
            name=entry.name.removeprefix('./')
            if not entry.isfile() or Path(name).name!=name:raise ValueError('unexpected client archive path')
            with (extracted/name).open('xb') as dst:
                import shutil
                shutil.copyfileobj(tf.extractfile(entry),dst)
    return extracted

def trial(tag,mode,rate,seed,nsh,*,sender=None):
    check_live();p,remoteplan=plan(rate,seed,nsh)
    folder=OUTPUT/'runs'/tag;folder.mkdir(parents=True,exist_ok=False)
    remote=clroot+'/usr-runs/'+tag
    with phase('fast10'),service('junction',tag,PORT,seconds=160,junction_profile='usr_'+mode) as ep:
        cfg=validate_epoch(ep,mode)
        binary=cfg['client_path']
        if sender is not None:
            if not tag.startswith('cache-async-') or sender['group_sha256']!=cfg['client_group']:
                raise ValueError('alternate sender scope or group differs')
            binary=clroot+'/usr-bin/'+sender['elf']+'/usr_client'
            if get(client,['sha256sum',binary]).split()[0]!=sender['elf']:
                raise ValueError('alternate sender ELF differs')
        args=['python3',cfg['client_grouppath'],remoteplan,remote,binary,server['ipv4'],str(PORT),'--cpus',','.join(map(str,range(16-nsh,16)))]
        if mode=='diagnostic':args.append('--diagnostic')
        lock=OUTPUT/'held-plan.json'
        held_hash=sha(lock) if '-held-' in tag else None
        write(folder/'launch.json',dict(mode=mode,rate=rate,seed=seed,shards=nsh,argv=args,plan_sha256=sha(p/'schedule.json'),epoch=ep.name,
                                       dispatched_local_ns=time.time_ns(),held_plan_sha256=held_hash))
        with (folder/'transport.log').open('xb') as log:
            try:
                observation=contextlib.nullcontext()
                if mode!='diagnostic':
                    from cpu_accounting import observe
                    from capacity_trial import clocks
                    from remote_trial import ops
                    receipt=json.loads((ep/'verified-server.json').read_text())
                    scheduler=json.loads((ops/'current-scheduler.json').read_text())
                    observation=observe(folder,receipt,scheduler,ssh,server,clocks)
                with observation:
                    rc=subprocess.run(ssh(client,args),stdout=log,stderr=subprocess.STDOUT,timeout=110).returncode
                close_guest(ep)
            finally:
                if not subprocess.run(ssh(client,['test','-d',remote]),timeout=10).returncode:download(remote,folder)
    if (folder/'client/group.json').exists():
        try:res=analyze(p,folder/'client',async_tx_completion=sender is not None)
        except (OSError,KeyError,ValueError) as exc:res=dict(qualifies=False,raw_error=str(exc))
    else:res=dict(qualifies=False,raw_error='group never recorded')
    if rc:res.update(qualifies=False,client_exit=rc)
    if mode!='diagnostic' and (folder/'client/group.json').is_file():
        from cpu_accounting import reduce as cpu_reduce
        try:
            write(folder/'server-cpu.json',cpu_reduce(folder))
        except (ValueError,KeyError,OSError) as exc:
            res['cpu_unavailable']=str(exc)
    write(folder/'score.json',res);print(tag,json.dumps({k:res.get(k) for k in ('qualifies','latency_us','write_within_20us','achieved_ops_s','raw_error')}),flush=True)
    return res
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('action',choices=('stage','smoke','small','trial'));p.add_argument('--binary',type=Path);p.add_argument('--client',type=Path);p.add_argument('--attempt',type=int,default=1);p.add_argument('--mode',choices=('stock','native','diagnostic'));p.add_argument('--rate',type=int);p.add_argument('--seed',type=int);p.add_argument('--tag');p.add_argument('--shards',type=int,choices=(4,8,12),default=8);a=p.parse_args()
    if a.action=='stage':stage(a.binary,a.client)
    elif a.action in ('smoke','small'):
        if a.mode=='diagnostic':p.error('functional checks use the ordinary stock or native binary')
        smoke(a.attempt,small=a.action=='small',modes=(a.mode,) if a.mode else ('stock','native'))
    else:trial(a.tag,a.mode,a.rate,a.seed,a.shards)
