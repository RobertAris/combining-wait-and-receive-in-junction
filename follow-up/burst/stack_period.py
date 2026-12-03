"""Manage nonoverlapping stack epochs and restore every Linux experiment policy."""
import contextlib,fcntl,json,os,subprocess,sys,time,uuid
from pathlib import Path
from remote_trial import check_live,client,dump,get,ops,raw,server,ssh,svcroot
BOOT=server['boot'];iface=server['logical_interface']
SCAN="""from pathlib import Path
import json,os,re,sys
base=Path(sys.argv[1]);prefix=os.fsencode(base)+b'/';matches=[]
for pc in Path('/proc').glob('[0-9]*/cmdline'):
 try:
  cmd=pc.read_bytes().split(b'\\x00')
  hashed_trace=any(re.fullmatch(rb'(?:trace|rx)_[a-z0-9]+_[0-9a-f]{16}[.]py', arg[len(prefix):]) for arg in cmd if arg.startswith(prefix))
  owned_usr=any(re.fullmatch(rb'(?:usr-bin/[0-9a-f]{64}/usr_client|waitrecv-service/[0-9a-f]{64}/memcached|group_usr_[0-9a-f]{16}[.]py|host_usr_(?:stock|native|diagnostic)_[0-9a-f]{16}[.]py)',arg[len(prefix):]) for arg in cmd if arg.startswith(prefix))
  owned_perf=(Path(os.fsdecode(cmd[0])).name=='perf' and any(
      arg.startswith(prefix+b'jtrace/') and arg.endswith(b'/perf.data') for arg in cmd))
  owned_capture=False
  if any(Path(os.fsdecode(arg)).name=='tcpdump' for arg in cmd if arg):
   try:target=os.readlink(pc.parent/'fd/1')
   except (FileNotFoundError,ProcessLookupError,PermissionError):target=''
   owned_capture=target.startswith(str(base/'captures')+'/wire-') and target.endswith('/data.pcap')
  if any(os.fsencode(base/name) in cmd for name in ('mc_probe','mc_coordinated','verified_compress','client_group.py','service-bin/usr/bin/memcached','host_service.py','host_policy.py','host_packed.py','guest_worker.py','guest_slow.py','guest_file_fast_10.py','guest_file_slow_10.py','guest_file_fast_1.py','guest_file_slow_1.py','host_fast10.py','host_slow10.py','host_slow20.py','host_slow50.py','host_slow65.py','host_slow80.py','host_slow90.py','host_slow100.py','host_slow120.py','host_slow150.py','core_trace.py','redis-bin/usr/bin/redis-server','host_redis.py','host_redis_rr.py','host_four.py','four_cache','redis_group.py','redis_coordinated','trace_group.py','trace_coordinated','trace_fast10.py','trace_slow10.py','trace_slow20.py','trace_slow50.py','trace_slow65.py','trace_slow80.py','trace_slow90.py','trace_slow100.py','trace_slow120.py','trace_slow150.py','capture_epoch.py','capture_dispatch.py','observe_host.py','occupancy.py','hold_qos.py','verified_compress_stream','background_dispatch.py','capture_direct.py','guest_file_hw_10.py','guest_file_hw_1.py','host_hw50.py','host_hw65.py','host_hw80.py','host_hw90.py','host_hw100.py','host_hw120.py','host_shared.py','host_smt.py','guest_file_smt_1.py','host_twocore.py','host_stockmask.py','guest_file_twocore_1.py','guest_file_stockmask_1.py','guest_file_shared_10.py','guest_file_shared_1.py','native_control.py','group_usr.py','usr_client','host_usr_stock.py','host_usr_native.py','host_usr_diagnostic.py')) or any(re.fullmatch(rb'(?:native_control_hostcmp|witness_(?:twocore|stockmask))_[0-9a-f]{16}[.]py',arg[len(prefix):]) for arg in cmd if arg.startswith(prefix)) or hashed_trace or owned_usr or owned_perf or owned_capture:matches.append(str(pc.parent))
 except (FileNotFoundError,ProcessLookupError):pass
for cg in Path('/sys/fs/cgroup/system.slice').glob('junction-echo-max-*.service'):
 if re.fullmatch(r'junction-echo-max-[a-f0-9]{32}[.]service',cg.name):
  try:
   if 'populated 1' in (cg/'cgroup.events').read_text().splitlines():matches.append(str(cg))
  except FileNotFoundError:pass
pending=[str(p) for run in ('junction-burst-policy-329924','junction-burst-queue-329924') for p in (Path('/run')/run).glob('*.json') if not json.loads(p.read_text()).get('complete')]
print(json.dumps({'processes':matches,'policies':pending}))"""
def inventory():
    return {role:json.loads(get(h,['sudo','-n','python3','-c',SCAN,h['root']+'/followup'])) for role,h in [('client',client),('server',server)]}
def guard_phase(stack,scheduler='baseline/lib/caladan/iokerneld'):
    addr=get(server,['ip','-br','-4','addr','show',iface])
    modules=get(server,['python3','-c',"import json,pathlib;print(json.dumps([pathlib.Path('/sys/module',n).exists() for n in ('ksched','fake_idle')]))"])
    installed=json.loads(modules)
    if stack=='linux':
        assert '10.10.1.1/24' in addr and not any(installed),(addr,installed)
    else:
        curr=json.loads((ops/'current-scheduler.json').read_text());pid=curr['pid']
        assert '10.10.1.1/24' not in addr and installed[0] and get(server,['sudo','-n','readlink','/proc/'+str(pid)+'/exe']).strip()==server['root']+'/'+scheduler
    return dict(stack=stack,addr=addr,modules=installed)
def transition(stack):
    check_live();raw.mkdir(exist_ok=True,parents=True)
    with (raw/'period.lock').open('a') as l:
        fcntl.flock(l,fcntl.LOCK_EX|fcntl.LOCK_NB)
        active=inventory();assert all(not s['processes'] and not s['policies'] for s in active.values()),active
        try:verified=guard_phase(stack)
        except (AssertionError,OSError,subprocess.SubprocessError):
            for action in (['undo-setup'] if stack=='linux' else ['setup','start']):
                subprocess.run([sys.executable,str(ops/'host-command.py'),action,'server'],check=True,timeout=145)
            verified=guard_phase(stack)
        dump(raw/('stack-'+stack+'-'+str(time.time_ns())+'.json'),dict(verified=verified,preflight=active))
@contextlib.contextmanager
def period(stack):
    transition(stack)
    with (raw/'period.lock').open('a') as l:
        fcntl.flock(l,fcntl.LOCK_SH|fcntl.LOCK_NB)
        guard_phase(stack);yield
@contextlib.contextmanager
def policy(moderation,busy,lifetime=900):
    check_live();guard_phase('linux');token=uuid.uuid4().hex[:12];dest=raw/'policies'/token
    dest.mkdir(parents=True,exist_ok=False)
    if moderation=='original' and busy==0:
        # An installed zero setting (or an unsupported busy-poll sysctl) needs no write.
        query=['python3','-c',"from pathlib import Path;p=Path('/proc/sys/net/core/busy_poll');print(p.read_text().strip() if p.exists() else 'unavailable')"]
        before=get(server,query).strip()
        if before in ('0','unavailable'):
            dump(dest/'request.json',dict(moderation=moderation,busy=0,observed=before,mode='existing Linux configuration'))
            try:yield token
            finally:
                after=get(server,query).strip()
                assert after==before
                dump(dest/'closed.json',dict(time=time.time(),before=before,after=after,changed=False))
            return
    args=['sudo','-n','python3',svcroot+'/linux_policy.py']
    def execute(tail,name):
        with (dest/(name+'.log')).open('x') as f:
            r=subprocess.run(ssh(server,args+tail),stdout=f,stderr=subprocess.STDOUT,timeout=130)
        return r.returncode
    apply={'moderation':moderation,'busy':busy,'lifetime':lifetime,'token':token};dump(dest/'request.json',apply)
    try:
        if execute(['apply',token,'--moderation',moderation,'--busy',str(busy),'--lifetime',str(lifetime)],'apply'):
            raise ValueError('policy application failed '+str(dest))
        yield token
    finally:
        present=subprocess.run(ssh(server,['sudo','-n','test','-f','/run/junction-burst-policy-329924/'+token+'.json']),timeout=20)
        if present.returncode==0:
            code=execute(['restore',token],'restore')
            if code:raise RuntimeError('policy requires restoration '+str(dest))
        elif present.returncode!=1:raise RuntimeError('policy state unknown '+str(dest))
        pending=inventory()['server']['policies']
        if pending:raise RuntimeError('pending restoration '+str(pending))
        dump(dest/'closed.json',dict(time=time.time(),pending=pending))
