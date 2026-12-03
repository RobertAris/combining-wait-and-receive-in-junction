"""Drive co-scheduled real Memcached services and measure verified background work."""
import argparse,concurrent.futures,contextlib,csv,gzip,hashlib,json,math,os,random,select,shutil,subprocess,sys,time
from contextvars import ContextVar
from pathlib import Path
from remote_trial import raw,clroot,svcroot,client,server,ssh,get,put,sha,dump,check_live,service
from stack_period import period,policy
ACTIVE_EPOCHS=ContextVar('service_epochs',default=())

def schedule(path,rate,seconds,index,total,phase,seed):
    # A global cycle on each service is 8/rate seconds. Intra-burst slots occupy 7/20 of the cycle.
    rng=random.Random(seed+index*917);n=max(2,round(rate*seconds/8))
    with path.open('x',newline='') as f:
        w=csv.writer(f,delimiter='\t',lineterminator='\n');w.writerow(['ordinal','cycle','arm','position','conn','offset_ns','key'])
        for cyc in range(n):
            for pos in range(8):
                numerator=8*10**9*((cyc*20+pos)*total+(20*index if phase=='stagger' else 0))
                offset=numerator//(rate*20*total)
                w.writerow([cyc*8+pos,cyc,'A',pos+1,cyc%2,offset,rng.randrange(64)])
    return n*8
def bridge(h):
    args=['python3','-u','-c',"import sys,time;print('ready',flush=True);[(print(time.monotonic_ns(),flush=True)) for _ in sys.stdin]"]
    proc=subprocess.Popen(ssh(h,args),stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,bufsize=0)
    def read():
        if not select.select([proc.stdout],[],[],4)[0]:raise TimeoutError('clock bridge')
        return proc.stdout.readline().strip()
    try:
        assert read()==b'ready';rows=[]
        for _ in range(7):
            start=time.monotonic_ns();proc.stdin.write(b'?\n');remote=int(read());end=time.monotonic_ns()
            rows.append(dict(mac_before=start,remote=remote,mac_after=end))
        return rows
    finally:
        proc.stdin.close()
        try:proc.wait(timeout=5)
        except subprocess.TimeoutExpired:proc.kill();proc.wait()
def clocks():
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        jobs={k:ex.submit(bridge,h) for k,h in [('client',client),('server',server)]}
        return {k:f.result() for k,f in jobs.items()}
def fetch(h,remote,dest):
    value=get(h,['sha256sum',remote],timeout=90).split()[0]
    with dest.open('xb') as out:
        p=subprocess.Popen(ssh(h,['gzip','-1','-c',remote]),stdout=subprocess.PIPE)
        try:
            with gzip.GzipFile(fileobj=p.stdout) as data:shutil.copyfileobj(data,out,1024*1024)
            assert p.wait(timeout=45)==0
        finally:
            if p.poll() is None:p.terminate();p.wait(timeout=10)
    assert sha(dest)==value
    return value
def case(ident,role,ports,rate,phase,seed,seconds,make_schedule=schedule,epochs=None,group_program='client_group.py',background_cpu=4,catalog_digest=None,observer=None,dispatch_worker=False):
    check_live()
    folder=raw/'capacity'/ident;folder.mkdir(mode=0o700,parents=True,exist_ok=False)
    m=dict(role=role,rate=rate if ports else None,services=[],compressor=None,clock={},phase=phase,seed=seed)
    def save():dump(folder/'trial.json',m)
    if dispatch_worker and (not ident.startswith('dsp-') or not observer or seconds!=10):raise ValueError('invalid diagnostic duration')
    if group_program not in ('client_group.py','redis_group.py','trace_group.py') or background_cpu not in (3,4):
        raise ValueError('invalid client or background placement')
    epochs=tuple(ACTIVE_EPOCHS.get() if epochs is None else epochs)
    if len(epochs)!=len(ports):raise ValueError('service epoch count mismatch')
    identities=[]
    for port,epoch in zip(ports,epochs,strict=True):
        receipt=Path(epoch)/'verified-server.json'
        observed=json.loads(receipt.read_text())
        if int(observed['port'])!=port:raise ValueError('service port mismatch')
        identities.append(dict(port=port,epoch=str(epoch.relative_to(raw)),pid=observed['pid'],
                               receipt_sha256=sha(receipt)))
    dump(folder/'provenance.json',dict(services=identities,client=group_program,
                                       background_cpu=background_cpu,start_unix=time.time()))
    save()
    digests={}
    items=[];remote=clroot+'/runs/'+ident;bg=svcroot+'/background/'+ident
    get(client,['mkdir','-p',clroot+'/schedules']);get(client,['mkdir','-p',clroot+'/runs'])
    for i,port in enumerate(ports):
        path=folder/f'{i}.tsv';make_schedule(path,rate,seconds,i,len(ports),phase,seed)
        dg=sha(path);digests[path.name]=dg;rs=clroot+'/schedules/'+dg+'.tsv'
        put(client,path,rs);assert get(client,['sha256sum',rs]).split()[0]==dg
        items.append(dict(cpu=8+i,port=port,schedule=rs,schedule_sha256=dg))
        m['services'].append(dict(port=port,schedule=path.name,raw=f'{i}.csv'))
    if items:
        group=dict(items=items,ip=server['ipv4'],timeout=seconds+25)
        if group_program=='trace_group.py':group['catalog_sha256']=catalog_digest
        cfg=folder/'group.json';dump(cfg,group);put(client,cfg,clroot+'/schedules/'+ident+'.json')
        m['clock']['before']=clocks()
    save()
    with (folder/'background.log').open('x') as bglog:
        proc=None
        try:
            if role in ('shared','dedicated'):
                bgsec=58 if dispatch_worker else seconds+11 if items else seconds
                proc=subprocess.Popen(ssh(server,['python3',svcroot+('/background_dispatch.py' if dispatch_worker else '/background.py'),ident,str(bgsec),'--cpu',str(background_cpu)]),stdout=bglog,stderr=subprocess.STDOUT)
                end=time.monotonic()+10
                while time.monotonic()<end and proc.poll() is None:
                    if subprocess.run(ssh(server,['test','-s',bg+'/verified.json']),timeout=8).returncode==0:break
                    time.sleep(.1)
                else:raise RuntimeError('background failed to start')
            if items:
                argv=['timeout','-k','3s',str(seconds+35)+'s','python3',clroot+'/'+group_program,clroot+'/schedules/'+ident+'.json',remote]
                extra=observer(folder,identities,bg if proc is not None else None) if observer else contextlib.nullcontext()
                with extra, (folder/'client.log').open('x') as log:
                    rc=subprocess.run(ssh(client,argv),stdout=log,stderr=subprocess.STDOUT,timeout=seconds+50).returncode
                m['clock']['after']=clocks();save()
                (folder/'group-result.json').write_text(get(client,['cat',remote+'/client-group.json']))
                for i in range(len(items)):
                    digests[f'{i}.csv']=fetch(client,remote+f'/{i}.csv',folder/f'{i}.csv')
                m['client_exit']=rc;save()
        finally:
            if proc is not None:
                m['background_exit']=proc.wait(timeout=bgsec+10 if dispatch_worker else seconds+20)
                if m['background_exit']==0:
                    digests['work.csv']=fetch(server,bg+'/work.csv',folder/'work.csv');m['compressor']='work.csv'
                for name,local in [('verified.json','background-identity.json'),('complete.json','background-complete.json'),('worker.log','worker.log')]:
                    copied=subprocess.run(ssh(server,['cat',bg+'/'+name]),capture_output=True,timeout=20)
                    if copied.returncode==0:(folder/local).write_bytes(copied.stdout)
                save()
                if m['background_exit']==0:
                    identity=json.loads((folder/'background-identity.json').read_text())
                    complete=json.loads((folder/'background-complete.json').read_text())
                    sw=json.loads((raw/'server-software.json').read_text())
                    if (identity['cpu']!=[background_cpu] or identity['policy']!=5 or
                        identity['elf_sha256']!=sw[svcroot+'/verified_compress'] or
                        complete['exit']!=0 or complete['work_bytes']!=(folder/'work.csv').stat().st_size):
                        raise ValueError('compressor evidence mismatch')
    dump(folder/'digests.json',digests);m['finished']=time.time();save();return folder
