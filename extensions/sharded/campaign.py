"""Drive the registered original-project saturation check in sequential stack periods."""
import json,subprocess,sys,time
from pathlib import Path
from run_case import repo,e,ops
from read_case import read
from stage import capture,firmware
base=e/'sharded'
def run(ident,mode,size,rate,port):
    folder=base/ident
    long_control=mode=='linux' and rate*30<=4_000_000 and rate*35<=5_000_000
    duration=['--warm-seconds','5','--measure-seconds','30'] if long_control else []
    if not folder.exists():subprocess.run([sys.executable,str(Path(__file__).with_name('run_case.py')),ident,mode,str(size),str(rate),str(port),*duration],check=True)
    result=read(folder);(folder/'analysis.json').write_text(json.dumps(result,indent=2)+'\n')
    print(ident,'valid',result['valid'],'RPS',result.get('achieved'),'p99',result.get('p99_us'),'pacing',result.get('timely'),flush=True)
    return result
def phase(stack):
    for action in (['undo-setup'] if stack=='linux' else ['setup','start']):
        subprocess.run([sys.executable,str(ops/'host-command.py'),action,'server'],check=True)
def main():
    capture();p=41500;actions={}
    run('smoke-4k-1', 'direct',4096,1000,41482)
    for size,low,high in [(4096,96000,128000),(64,128000,192000)]:
        runs={}
        for b in range(1,4):
            for rate in ([low,high] if b%2 else [high,low]):
                p+=1;r=run(f'direct-s{size}-r{rate}-b{b}','direct',size,rate,p)
                runs.setdefault(rate,[]).append(r)
        if all(r.get('sustainable') and r.get('timely') for r in runs[high]):
            high=high*5//4
            for b in range(1,4):
                p+=1;r=run(f'direct-s{size}-r{high}-b{b}','direct',size,high,p);runs.setdefault(high,[]).append(r)
        actions[size]={'upper':high,'tested':runs}
    (base/'direct-state.json').write_text(json.dumps(actions,indent=2)+'\n')
    phase('linux')
    for size,data in actions.items():
        high=data['upper'];reserve=high*5//4;refs=[]
        for b in range(1,4):
            p+=1;refs.append(run(f'linux-s{size}-r{reserve}-b{b}','linux',size,reserve,p))
        data['reference']=refs
    assert firmware()==json.loads((base/'client-stage.json').read_text())['firmware']
    (base/'boundary-state.json').write_text(json.dumps(actions,indent=2)+'\n')
if __name__=='__main__':main()
