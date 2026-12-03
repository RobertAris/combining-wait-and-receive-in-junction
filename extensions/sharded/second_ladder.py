"""Test the frozen second 4 KiB ladder and stop at its first adverse or unqualified point."""
import json
from campaign import base,phase,run
def main():
    size=4096;first=json.loads((base/'boundary-state.json').read_text())['4096']
    assert all(x.get('timely') and x.get('sustainable') for x in first['tested']['160000'])
    phase('junction')
    rungs={160000:first['tested']['160000']};prev=160000;port=41800;lower=prev
    for rate in [200000,240000,288000,345600,384000]:
        port+=1;r=run(f'ladder-s{size}-r{rate}-b1','direct',size,rate,port);rungs[rate]=[r];lower=prev
        if not (r.get('sustainable') and r.get('timely')):break
        prev=rate
    for rate2 in (lower,rate):
        for b in range(len(rungs[rate2])+1,4):
            port+=1;rungs[rate2].append(run(f'ladder-s{size}-r{rate2}-b{b}','direct',size,rate2,port))
    dest=base/'second-ladder-state.json';receipt=dict(lower=lower,upper=rate,direct=rungs,spec='extensions/sharded/second-ladder.md');dest.write_text(json.dumps(receipt,indent=2)+'\n')
    phase('linux')
    target=rate*5//4;refs=[]
    for b in range(1,4):
        port+=1;refs.append(run(f'ladder-reserve-s{size}-r{target}-b{b}','linux',size,target,port))
    receipt['reference']=refs;dest.write_text(json.dumps(receipt,indent=2)+'\n')
if __name__=='__main__':main()
