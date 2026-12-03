"""A boot- and device-bound transient Linux coalescing/busy-poll treatment with a timed restore."""
import argparse,datetime,fcntl,json,os,re,subprocess,sys,time
from pathlib import Path
BOOT='55c9e9ad-ad82-4822-b0e4-807c6e312591'
NIC='enp65s0f0np0'
BASE=Path('/run/junction-burst-policy-329924')
SERVICE_ROOT=Path('/users/jahnke/junction-dec02-stretch-329924/server/followup')
BUSY=Path('/proc/sys/net/core/busy_poll')
def cmd(args):
    return subprocess.check_output(args,text=True,stderr=subprocess.STDOUT,timeout=25).strip()
def evidence(path,value):
    tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(value,indent=2)+'\n');tmp.replace(path)
def nic_state():
    text=cmd(['ethtool','-c',NIC])
    adaptive=re.search(r'Adaptive RX:\s*(on|off)',text,re.I)
    if not adaptive:raise ValueError('unsupported adaptive-rx report')
    values={}
    for key in ['rx-usecs','rx-frames']:
        m=re.search(r'^'+key+r':\s*(\d+)\s*$',text,re.M)
        if not m:raise ValueError('unsupported '+key)
        values[key]=int(m.group(1))
    return {'adaptive-rx':adaptive.group(1).lower(),**values}
def active_service():
    for p in Path('/proc').glob('[0-9]*/cmdline'):
        try:
            argv=p.read_bytes().split(b'\0')
        except (FileNotFoundError,PermissionError,ProcessLookupError):continue
        if os.fsencode(SERVICE_ROOT/'service-bin/usr/bin/memcached') in argv:return True
    return False
def main():
    p=argparse.ArgumentParser();p.add_argument('action',choices=['apply','restore']);p.add_argument('token');p.add_argument('--busy',type=int,choices=[0,25,50]);p.add_argument('--moderation',choices=['original','minimum'],default='original');p.add_argument('--lifetime',type=int,default=900);a=p.parse_args()
    assert os.geteuid()==0 and Path('/proc/sys/kernel/random/boot_id').read_text().strip()==BOOT and re.fullmatch('[a-f0-9]{12}',a.token)
    assert (Path('/sys/class/net')/NIC/'device').resolve().name=='0000:41:00.0'
    BASE.mkdir(mode=0o700,exist_ok=True);snap=BASE/(a.token+'.json');unit='junction-burst-policy-'+a.token
    with (BASE/'lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        if a.action=='restore':
            rec=json.loads(snap.read_text());assert rec['boot']==BOOT and rec['token']==a.token
            if rec.get('complete'):print(json.dumps(rec));return
            before=rec['before'];current=int(BUSY.read_text())
            if current not in (before['busy'],rec['desired']['busy']):raise RuntimeError('busy_poll changed outside treatment')
            BUSY.write_text(str(before['busy'])+'\n')
            if rec['changed_nic']:
                n=before['nic'];cmd(['ethtool','-C',NIC,'adaptive-rx',n['adaptive-rx'],'rx-usecs',str(n['rx-usecs']),'rx-frames',str(n['rx-frames'])])
                after=nic_state()
                if after!=n or cmd(['ethtool','-c',NIC])!=before['full_coalesce']:raise ValueError('coalescing restoration mismatch')
                if cmd(['ethtool','-x',NIC])!=before['rss']:raise ValueError('RSS restoration mismatch')
            assert int(BUSY.read_text())==before['busy']
            rec.update(complete=True,restored_at=time.time());evidence(snap,rec)
            evidence(SERVICE_ROOT/'policies'/(a.token+'-restored.json'),rec)
            subprocess.run(['systemctl','stop',unit+'.timer'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=8)
            print(json.dumps(rec));return
        assert 45<=a.lifetime<=1800 and time.time()<datetime.datetime.fromisoformat('2026-12-03T07:15:00-05:00').timestamp() and time.time()+a.lifetime<datetime.datetime.fromisoformat('2026-12-03T07:30:00-05:00').timestamp()
        assert not active_service() and not Path('/sys/module/ksched').exists() and not Path('/sys/module/fake_idle').exists()
        if any(not json.loads(p.read_text()).get('complete',False) for p in BASE.glob('*.json')):raise RuntimeError('prior treatment needs restoration')
        assert not snap.exists()
        need_nic=a.moderation=='minimum'
        before={'busy':int(BUSY.read_text()),'full_coalesce':cmd(['ethtool','-c',NIC]),'rss':cmd(['ethtool','-x',NIC]),'nic':nic_state() if need_nic else None}
        desired={'busy':a.busy if a.busy is not None else before['busy'],'moderation':a.moderation}
        rec=dict(boot=BOOT,token=a.token,unit=unit,started_at=time.time(),before=before,desired=desired,changed_nic=need_nic,complete=False)
        (SERVICE_ROOT/'policies').mkdir(exist_ok=True);evidence(snap,rec)
        recovery=BASE/(a.token+'-restore.py')
        with recovery.open('xb') as f:
            f.write(Path(__file__).read_bytes())
        recovery.chmod(0o500)
        cmd(['systemd-run','--unit='+unit,'--on-active='+str(a.lifetime)+'s','--timer-property=AccuracySec=1s','--property=Restart=on-failure','--property=RestartSec=10s','/usr/bin/python3',str(recovery),'restore',a.token])
        assert cmd(['systemctl','is-active',unit+'.timer'])=='active'
        BUSY.write_text(str(desired['busy'])+'\n')
        if need_nic:
            cmd(['ethtool','-C',NIC,'adaptive-rx','off','rx-usecs','0','rx-frames','1'])
            if nic_state()!={'adaptive-rx':'off','rx-usecs':0,'rx-frames':1}:raise RuntimeError('driver did not apply minimum moderation')
            if cmd(['ethtool','-x',NIC])!=before['rss']:raise RuntimeError('RSS changed with coalescing')
        assert int(BUSY.read_text())==desired['busy']
        rec.update(applied_at=time.time(),observed=cmd(['ethtool','-c',NIC]));evidence(snap,rec);evidence(SERVICE_ROOT/'policies'/(a.token+'-applied.json'),rec);print(json.dumps(rec))
if __name__=='__main__':main()
