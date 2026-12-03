"""Enclose a separate cache and compressor diagnostic in a bounded CPU-4 recording."""
import contextlib
import hashlib
import json
import subprocess
import time
from pathlib import Path
from configs import HERE,MODES,OUT,BASE_CFG,change
from remote_trial import capture_role,check_live,dump,get,put,raw,server,sha,ssh,svcroot
from compare_capacity import read

TCP_BASE_PIN='97261a5b8a2278a9caa81c5f8246a96df9c7feb4d3a93d1e81643445277e38d7'
REVIEWED_EXIT_SENTINEL='993bd787bc73b9d849f80c5540fcb327168777169a2837bab2cf11ac81cc00fe'

def publish_trace(dest, stem, data):
    digest=hashlib.sha256(data.encode()).hexdigest()
    name=stem+'_'+digest[:16]+'.py'
    path=dest/name
    if path.exists() and path.read_text()!=data:raise ValueError('trace input hash collision')
    compile(data,name,'exec');path.write_text(data);put(server,path,svcroot+'/'+name)
    if get(server,['sha256sum',svcroot+'/'+name]).split()[0]!=digest:raise ValueError('collector staging identity')
    return dict(path=name,digest=digest)


def stage_traces(tcp=False, modes=None):
    check_live();source=HERE/'core_trace.py';dest=OUT/'trace-helpers';dest.mkdir(exist_ok=True)
    files={}
    for mode in modes or MODES:
        _,delay=MODES[mode]
        # The frozen base collector checks the original argv and config. Bind its two
        # config reads to one immutable experimental config and preserve all hardware checks.
        name='trace_'+mode+'.py';s=source.read_text()
        if s.count("ROOT / 'directpath-qs.config'")!=2:raise ValueError('review collector config checks before specialization')
        s=s.replace("ROOT / 'directpath-qs.config'",f"ROOT / 'followup/foreground-{mode}.config'")
        anchor="    expected = {'host_addr': ['10.10.1.1']"
        verified=BASE_CFG.replace('enable_directpath qs',f'runtime_qdelay_us {delay}\nenable_directpath qs')
        s=change(s,anchor,f"    require(config == {verified!r}, 'unexpected trial configuration')\n"+anchor)
        s=change(s,"'enable_directpath': ['qs']}","'enable_directpath': ['qs'], 'runtime_qdelay_us': ["+repr(str(delay))+"]}")
        if MODES[mode][0]=='hw':
            s=change(s,"IAS = ['ias', 'nobw', 'noht', 'no_hw_qdel', 'numanode'",
                     "IAS = ['ias', 'nobw', 'noht', 'numanode'")
        base=publish_trace(dest,'trace_'+mode,s)
        if tcp:
            adapter=HERE/'tcp_event.py'
            prefix="CORE_SHA256 = '"
            matches=[v for v in adapter.read_text().splitlines() if v.startswith(prefix)]
            if matches!=[prefix+TCP_BASE_PIN+"'"] or sha(source)!=REVIEWED_EXIT_SENTINEL:
                raise ValueError('unreviewed combination of TCP adapter and base collector')
            adapted=change(adapter.read_text(),matches[0],prefix+base['digest']+"'")
            leaf=publish_trace(dest,'tcp_'+mode,adapted)
            entry=("import "+base['path'][:-3]+" as core\nimport "+leaf['path'][:-3]+" as adapter\n"
                   "adapter.install(core)\na=core.arguments()\n"
                   "core.run(a.id,a.lc_pid,a.lc_start_ticks,a.seconds,a.mode)\n")
            launcher=publish_trace(dest,'rx_'+mode,entry)
            files[mode]=dict(**launcher,base=base,adapter=leaf,adapter_source=sha(adapter),source=sha(source))
        else:
            files[mode]=dict(**base,source=sha(source))
    dump(dest/('tcp-digests.json' if tcp else 'current-digests.json'),files)

def epoch_ticks(snapshot, ready, pid):
    if snapshot['pid'] != pid or ready['pid'] != pid:
        raise ValueError('epoch PID does not match the observed server')
    value = snapshot['stat']
    if int(value.split(' ', 1)[0]) != pid:
        raise ValueError('epoch stat PID mismatch')
    return int(value.rsplit(')', 1)[1].split()[19])


def check_trace_epoch(rec, proof, ident, ticks, kind):
    if (rec['id'] != ident or rec['boot'] != proof['boot'] or rec['tgid'] != proof['pid']
            or rec['start_ticks'] != ticks or rec['mode'] != kind):
        raise ValueError('trace identity differs from selected cache epoch')
    for suffix in ('start', 'end'):
        ias = rec['ias_' + suffix]
        lc = rec['lc_' + suffix]
        if (ias['tgid'] != proof['phase']['iokernel']['pid'] or ias['argv'] != proof['scheduler_argv']
                or lc['tgid'] != proof['pid'] or lc['process']['start_ticks'] != ticks
                or lc['argv'] != proof['argv'] or lc['config'] != proof['config_text']):
            raise ValueError('trace admission or terminal epoch differs from selection')


def finish_transport(proc, wait_seconds):
    try:
        return proc.wait(timeout=wait_seconds), False
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            code = proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            code = proc.wait(timeout=5)
        return code, True
    finally:
        proc.stdin.close()


@contextlib.contextmanager
def observation(d,identity,kind):
    if kind not in ('switches','sample','tcp'):raise ValueError('unknown observation type')
    proof=read(raw/identity['epoch']/'verified-server.json')
    if sha(raw/identity['epoch']/'verified-server.json')!=identity['receipt_sha256'] or proof['pid']!=identity['pid']:raise ValueError('pid custody')
    mode=next((m for m in MODES if proof.get('foreground_config')==svcroot+'/foreground-'+m+'.config'),None)
    if mode is None:raise ValueError('foreground config must be verified')
    collector=read(OUT/'trace-helpers'/('tcp-digests.json' if kind=='tcp' else 'current-digests.json'))[mode]
    out=OUT/'traces'/d.name;out.mkdir(parents=True,exist_ok=False);remote=svcroot+'/jtrace/'+d.name
    code="""import json,os,sys,time
from pathlib import Path
p=Path('/proc')/sys.argv[1];a=(p/'stat').read_text().rsplit(')',1)[1].split()[19]
assert (p/'cmdline').read_bytes().rstrip(b'\\0').decode().split('\\0')==json.loads(sys.argv[2])
assert a==(p/'stat').read_text().rsplit(')',1)[1].split()[19]
print(a)"""
    origin=svcroot+'/services/'+proof['instance']
    ready_before=json.loads(get(server,['sudo','-n','cat',origin+'/verified-server.json']))
    if ready_before!=proof:raise ValueError('changed startup receipt')
    snapshot=json.loads(get(server,['sudo','-n','cat',origin+'/process-maps.json']))
    original=epoch_ticks(snapshot,proof,identity['pid'])
    ticks=get(server,['sudo','-n','python3','-c',code,str(identity['pid']),json.dumps(proof['argv'])]).strip()
    if int(ticks)!=original:raise ValueError('replacement foreground process')
    dump(out/'startup-identity.json',dict(pid=identity['pid'],start_ticks=original,stat=snapshot['stat'],
                                           receipt_sha256=identity['receipt_sha256'],observed_ns=snapshot['monotonic_ns']))
    args=['sudo','-n','taskset','-c','0','python3',svcroot+'/'+collector['path'],d.name,str(identity['pid']),ticks,'38',kind]
    dump(out/'command.json',dict(args=args,collector=collector,foreground=identity,mode=mode,boot=server['boot']))
    with (out/'supervisor.log').open('x') as log:
        proc=subprocess.Popen(ssh(server,args),stdin=subprocess.PIPE,stdout=log,stderr=subprocess.STDOUT)
        try:
            deadline=time.monotonic()+20
            while proc.poll() is None and time.monotonic()<deadline:
                try:
                    data=json.loads(get(server,['sudo','-n','cat',remote+'/window.json'],timeout=4))
                    now=int(get(server,['python3','-c','import time;print(time.monotonic_ns())']))
                    if now>=data['start_ns'] and data['end_ns']-now>=30_000_000_000:break
                except (ValueError,subprocess.SubprocessError):pass
                time.sleep(.06)
            else:raise RuntimeError('CPU trace did not open the diagnostic window '+d.name)
            yield
        finally:
            rc,timed_out=finish_transport(proc,105)
            dump(out/'exit.json',dict(exit=rc,transport_timed_out=timed_out))
            if subprocess.run(ssh(server,['sudo','-n','test','-d',remote]),timeout=8).returncode==0:
                capture_role(server,remote,out/'host.tar.gz')
                rec=json.loads(get(server,['sudo','-n','cat',remote+'/receipt.json']))
                dump(out/'receipt.json',rec)
                if timed_out or rc or not rec['ok']:raise RuntimeError('invalid CPU trace '+d.name+': '+str(rec.get('errors')))
                check_trace_epoch(rec,proof,d.name,original,kind)
            else:raise ValueError('missing trace directory '+d.name)
