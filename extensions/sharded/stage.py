"""Stage and fingerprint the sharded generator on the original experiment client."""
import hashlib,json,subprocess,sys
from pathlib import Path
from run_case import hosts,repo,e,ssh,get

def sha(path):
    with path.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def capture():
    h=hosts['client'];assert get('client',['cat','/proc/sys/kernel/random/boot_id'])==h['boot']
    root=h['root']+'/sharded';get('client',['mkdir','-p','-m','0700',root+'/source'])
    results={}
    for path,remote in [(repo/'extensions/sharded'/n,root+'/'+n) for n in ['client.py','build_engine.py']]+[(repo/'benchmark'/n,root+'/source/'+n) for n in ['phase_engine.c','phase_engine.h']]:
        subprocess.run(['scp','-q','-oBatchMode=yes',str(path),h['ssh']+':'+remote],check=True,timeout=20)
        results[path.name]=get('client',['sha256sum',remote]).split()[0];assert results[path.name]==sha(path)
    for name in ['fast_client.py','echo_client.py']:
        results[name]=get('client',['sha256sum',h['root']+'/bench/'+name]).split()[0];assert results[name]==sha(repo/'benchmark'/name)
    so=root+'/libshard.so'
    if subprocess.run(ssh('client',['test','-e',so])).returncode:
        get('client',['python3',root+'/build_engine.py',root+'/source',so])
    results['library']=get('client',['sha256sum',so]).split()[0]
    results['placement']=get('client',['lscpu','-p=CPU,CORE,SOCKET,NODE'])
    results['firmware']=firmware()
    dest=e/'sharded';dest.mkdir(exist_ok=True)
    path=dest/'client-stage.json'
    if path.exists():assert json.loads(path.read_text())['library']==results['library']
    else:path.write_text(json.dumps(results,indent=2)+'\n')
    print(results['library'])
def firmware():
    snippet="""from pathlib import Path
import json,os
out={}
for i in range(2,10):
 p=Path(f'/sys/devices/system/cpu/cpu{i}')
 with open(f'/dev/cpu/{i}/msr','rb',buffering=0) as f:
  out[str(i)]={'policy':(p/'cpufreq').exists(),'siblings':(p/'topology/thread_siblings_list').read_text().strip(),'msr':{hex(k):int.from_bytes(os.pread(f.fileno(),8,k),'little') for k in [0xc0010015,*range(0xc0010064,0xc001006c)]}}
print(json.dumps(out))"""
    return json.loads(get('client',['sudo','-n','python3','-c',snippet]))
if __name__=='__main__':capture()
