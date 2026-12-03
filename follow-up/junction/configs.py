"""Run existing IAS policies with a fixed foreground ELF and the owned scheduler lifecycle."""
import contextlib
import fcntl
import json
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE=Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent/'burst'))
from remote_trial import check_live,dump,get,ops,put,raw,server,sha,ssh,svcroot
from stack_period import guard_phase,inventory

OUT=raw/'junction-focus'
BASE_CFG='host_addr 10.10.1.1\nhost_netmask 255.255.255.0\nhost_gateway 10.10.1.2\nruntime_kthreads 1\nruntime_spinning_kthreads 0\nruntime_guaranteed_kthreads 1\nruntime_priority lc\nruntime_quantum_us 0\nenable_directpath qs\n'
MODES={'fast10':('fast',10), **{f'slow{delay}':('slow',delay) for delay in (10,20,50,65,80,90,100,120,150)}}
MODES.update({f'hw{delay}':('hw',delay) for delay in (50,65,80,90,100,120)})
if (OUT/'smt-operator/profile.json').exists():MODES['smt']=('smt',50)
SHARE_SPEC=OUT/'share-profile.json'
def share_spec():
    data=json.loads(SHARE_SPEC.read_text())
    if (data['relative']!='followup/shared-control/'+data['digest']+'/iokerneld'
            or len(data['digest'])!=64 or any(c not in '0123456789abcdef' for c in data['digest'])
            or data['cpu_ids']!=[2,3,4] or data['application_cpus']!=[2,4]
            or data['base_mode'] not in MODES or data['base_mode']=='shared'
            or MODES[data['base_mode']]!=(data['base_wake'],data['qdelay'])):
        raise ValueError('invalid shared-control profile')
    return data
if SHARE_SPEC.exists():MODES['shared']=('shared',share_spec()['qdelay'])
TWO_MODES=('twocore','stockmask')
def two_spec(mode):
    if mode not in TWO_MODES:raise ValueError('unknown two-core policy')
    d=json.loads((OUT/'two-core'/(mode+'-profile.json')).read_text())
    if (d['mode']!=mode or d['effective_cpus']!=[3,4] or d['app_cpus']!=[4] or
            d['base_mode']!='hw50' or d['be_delay']!=1 or d['relative']!='followup/shared-control/'+d['digest']+'/iokerneld'):
        raise ValueError('invalid two-core profile')
    return d

for _mode in TWO_MODES:
    if (OUT/'two-core'/(_mode+'-profile.json')).is_file():MODES[_mode]=(_mode,50)

def variant_spec(wake):
    return share_spec() if wake=='shared' else two_spec(wake)

def change(text,original,replacement):
    if text.count(original)!=1:raise ValueError('source anchor drift '+original)
    return text.replace(original,replacement)
def stage():
    check_live();out=OUT/'inputs';out.mkdir(parents=True,exist_ok=True)
    if get(server,['cat',server['root']+'/directpath-qs.config'])!=BASE_CFG:raise ValueError('foreground config drift')
    def publish(name,content):
        p=out/name
        if p.exists() and p.read_text()!=content:raise ValueError('immutable input drift '+name)
        p.write_text(content);put(server,p,svcroot+'/'+name)
        if get(server,['sha256sum',svcroot+'/'+name]).split()[0]!=sha(p):raise ValueError('deployment digest')
        return sha(p)
    life=ops/'host-tools/host-lifecycle.py';host=HERE.parent/'burst/host_service.py';worker=HERE.parent/'ias/guest_worker.py'
    for p,ref in [(life,'e6e92dadbaaa0a8fa5c5c30aaff4eefd8527c25f91ca1beed9fe4b96260741a5'),
                  (host,'b6f10224b4ed07795e8b077e7c009f1b46aaef3c3c9b7315b0e5759bb8c2fdc2')]:
        if sha(p)!=ref:raise ValueError('base script identity '+str(p))
    tag="'ias','nobw','noht','no_hw_qdel','numanode'"
    slow=change(life.read_text(),tag,tag.replace("'numanode'","'noidlefastwake','numanode'"))
    slow=change(slow,'args = ap.parse_args()',"""args = ap.parse_args()
if args.action != 'start' or args.role != 'server' or args.launch_token is None:
    raise ValueError('this existing-parameter variant only starts the owned IAS unit')""")
    cutoff="if time.time() >= 1796300100: raise RuntimeError('07:15 EST last launch cutoff')"
    slow=change(slow,"with (state_dir/'address-transfer').open('x') as marker:",cutoff+"\n            with (state_dir/'address-transfer').open('x') as marker:")
    slow=change(slow,'            run(*cmd)\n            for _ in range(160):','            '+cutoff+'\n            run(*cmd)\n            for _ in range(160):')
    data={'start_slow.py':publish('start_slow.py',slow)}
    hw=change(slow,"'no_hw_qdel','noidlefastwake','numanode'","'noidlefastwake','numanode'")
    data['start_hw.py']=publish('start_hw.py',hw)
    gh=change(worker.read_text(),"'no_hw_qdel', 'numanode'","'no_hw_qdel', 'noidlefastwake', 'numanode'")
    data['guest_slow.py']=publish('guest_slow.py',gh)
    for mode,(_,delay) in MODES.items():
        if mode in ('shared','smt') or mode in TWO_MODES:continue
        confname='foreground-'+mode+'.config';helper='host_'+mode+'.py'
        config=BASE_CFG.replace('enable_directpath qs',f'runtime_qdelay_us {delay}\nenable_directpath qs')
        data[confname]=publish(confname,config)
        altered=change(host.read_text(),"str(ROOT / 'directpath-qs.config')",f"str(ROOT / 'followup/{confname}')")
        old='phase = host_phase(a.stack, manifest, ROOT, PROC, MODULES)'
        altered=change(altered,old,old+f"""
        config_path = ROOT/'followup/{confname}'
        assert a.stack == 'junction' and config_path.read_text() == {config!r}
        assert a.cpu == 4 and a.threads == 1 and a.control_port == 42
        sched_pid = phase['iokernel']['pid']
        actual = (PROC/str(sched_pid)/'cmdline').read_bytes().rstrip(b'\\0').split(b'\\0')
        expected = {expected(MODES[mode][0])!r}
        assert actual == [os.fsencode(word) for word in expected]
        context.update(foreground_config=str(config_path), config_text={config!r}, scheduler_argv=expected)""")
        data[helper]=publish(helper,altered)
    dump(OUT/'config-input-digests.json',data)
def expected(wake):
    if wake=='smt':
        argv=expected('hw');argv[argv.index('2,3,4')]='2,3,4,18'
        return argv
    if wake=='shared' or wake in TWO_MODES:
        spec=variant_spec(wake)
        actual=[server['root']+'/'+spec['relative'],*expected(spec['base_wake'])[1:]]
        if wake=='twocore':actual[actual.index('2,3,4')]='3,4'
        if spec['argv']!=actual:raise ValueError('candidate and stock scheduler parameters differ')
        return actual
    if wake not in ('fast','slow','hw'):raise ValueError('unknown scheduler mode')
    args=[server['root']+'/baseline/lib/caladan/iokerneld','ias','nobw','noht']
    if wake!='hw':args.append('no_hw_qdel')
    if wake!='fast':args.append('noidlefastwake')
    return args+['numanode','-1','2,3,4','nicpci',server['bdf']]
def lifecycle(action):
    subprocess.run([sys.executable,str(ops/'host-command.py'),action,'server'],check=True,timeout=140)
def live():
    c=json.loads((ops/'current-scheduler.json').read_text());p='/proc/'+str(c['pid'])
    if not c['boot']==server['boot']:raise ValueError('scheduler boot')
    return get(server,['sudo','-n','python3','-c',"import json,sys;from pathlib import Path;p=Path(sys.argv[1]);assert (p/'stat').read_text().rsplit(')',1)[1].split()[19]==sys.argv[2];print(json.dumps((p/'cmdline').read_bytes().rstrip(b'\\0').decode().split('\\0')))",p,str(c['start_ticks'])])
def idle():
    seen=inventory()
    if any(v['processes'] or v['policies'] for v in seen.values()):raise RuntimeError('another campaign owns the pair '+str(seen))
@contextlib.contextmanager
def phase(mode):
    check_live();wake=MODES[mode][0]
    with (raw/'period.lock').open('a') as fd:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);idle()
        wanted=expected(wake)
        variant=wake=='shared' or wake in TWO_MODES
        relative=variant_spec(wake)['relative'] if variant else 'baseline/lib/caladan/iokerneld'
        try:
            guard_phase('junction',relative);same=json.loads(live())==wanted
        except (AssertionError,ValueError,FileNotFoundError,subprocess.SubprocessError):same=False
        try:
            if not same:
                try:guard_phase('linux')
                except (AssertionError,ValueError,subprocess.SubprocessError):lifecycle('undo-setup')
                lifecycle('setup')
                if wake=='fast':lifecycle('start')
                else:
                    token=uuid.uuid4().hex;rec=OUT/('slow-start-'+token+'.json')
                    args=['sudo','-n','python3',svcroot+'/start_'+wake+'.py','start',server['root']+'/current-placement.json','server','--launch-token',token]
                    dump(rec,dict(args=args,status='starting'))
                    try:
                        output=get(server,args,timeout=130);s=json.loads(output.strip().splitlines()[-1])
                        if s['boot']!=server['boot'] or s['argv'][-len(wanted):]!=wanted:raise ValueError('wrong slow wake start')
                        dump(ops/'current-scheduler.json',s);dump(rec,dict(args=args,output=output))
                    except BaseException:
                        subprocess.run([sys.executable,str(ops/'host-command.py'),'return-address','server','--token',token],timeout=140,check=True)
                        raise
            guard_phase('junction',relative)
            if json.loads(live())!=wanted:raise ValueError('unexpected live scheduler')
            proof_files={}
            try:
                yield proof_files
            finally:
                if variant:
                    idle()
                    state=json.loads((ops/'current-scheduler.json').read_text())
                    proof=get(server,['sudo','-n','python3',svcroot+'/record_'+wake+'.py',server['boot'],str(state['pid']),str(state['start_ticks'])])
                    mapping=OUT/(wake+'-live-mapping-'+str(time.time_ns())+'.json')
                    dump(mapping,json.loads(proof))
                    proof_files['mapping']=mapping.name
                    lifecycle('undo-setup');guard_phase('linux')
            idle()
        except BaseException:
            # Parent lifecycle owns the boot journal for both stock policies.
            # Only restore after every verified foreground/background process has exited.
            try:
                idle()
                try:guard_phase('linux')
                except (AssertionError,ValueError,subprocess.SubprocessError):lifecycle('undo-setup')
                guard_phase('linux')
            except BaseException as cleanup_error:
                dump(OUT/('restore-required-'+str(time.time_ns())+'.json'),dict(mode=mode,error=str(cleanup_error)))
                raise
            raise
if __name__=='__main__':stage()
