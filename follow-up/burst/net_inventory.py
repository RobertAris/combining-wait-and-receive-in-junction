"""Capture read-only IRQ, RSS, coalescing, topology and power state on either experiment host."""
import json,os,subprocess,sys,time
from pathlib import Path
h=sys.argv[1];out=Path(sys.argv[2])
boots={'server':'55c9e9ad-ad82-4822-b0e4-807c6e312591','client':'02ba7db3-2e78-4005-91de-e9711f73217c'}
assert Path('/proc/sys/kernel/random/boot_id').read_text().strip()==boots[h]
nic='enp65s0f0np0';dev=Path('/sys/class/net',nic,'device').resolve();assert dev.name=='0000:41:00.0'
def text(path):
    try:return Path(path).read_text().strip()
    except OSError as error:return str(error)
def cmd(argv):
    try:
        r=subprocess.run(argv,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,timeout=8);return dict(argv=argv,status=r.returncode,text=r.stdout)
    except (OSError,subprocess.SubprocessError) as err:return dict(argv=argv,error=str(err))
ports={name:cmd(['ethtool',flag,nic]) for name,flag in [('channels','-l'),('features','-k'),('rss','-x'),('coalesce','-c'),('driver','-i'),('filters','-u'),('nicstats','-S')]}
irqs={p.name:{name:text(Path('/proc/irq')/p.name/name) for name in ['smp_affinity_list','effective_affinity_list','node','spurious']} for p in (dev/'msi_irqs').glob('*')}
queues={str(p.relative_to(Path('/sys/class/net')/nic)):text(p) for pattern in ['rx-*/rps_cpus','rx-*/rps_flow_cnt','tx-*/xps_cpus'] for p in (Path('/sys/class/net')/nic/'queues').glob(pattern)}
result=dict(boot=boots[h],host=h,netdev=nic,monotonic_ns=time.monotonic_ns(),wall_ns=time.time_ns(),ports=ports,irqs=irqs,queues=queues,interrupts=text('/proc/interrupts'),softirqs=text('/proc/softirqs'),stat=text('/proc/stat'),cpuidle=text('/sys/devices/system/cpu/cpuidle/current_driver'),topology=cmd(['lscpu','-p=cpu,core,socket,node']),irqbalance=cmd(['systemctl','is-active','irqbalance']),napi_defer=text('/sys/class/net/'+nic+'/napi_defer_hard_irqs'),gro_flush=text('/sys/class/net/'+nic+'/gro_flush_timeout'),kernel=cmd(['uname','-a']),cmdline=text('/proc/cmdline'))
out.parent.mkdir(exist_ok=True,parents=True)
with out.open('x') as f:json.dump(result,f,indent=2);f.write('\n')
