"""Generate preregistered ETC-marginal timings for a held-out physical sensitivity check."""
import argparse,csv,math,random
from pathlib import Path
def make(path,seed,scale,count=200000):
    arrivals=random.Random(seed);keys=random.Random(seed+1_000_000);offset=0
    with path.open('x',newline='') as f:
        w=csv.writer(f,delimiter='\t',lineterminator='\n');w.writerow(['ordinal','cycle','arm','position','conn','offset_ns','key'])
        for i in range(count):
            if arrivals.random()<.1159:gap=0
            else:
                u=arrivals.random();gap=max(1,round(16.0292*math.expm1(-.154971*math.log1p(-u))/.154971))
            offset+=gap*scale*1000
            w.writerow([i,i,'A',1 if gap>=100 else 2,i%2,offset,keys.randrange(64)])
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('path',type=Path);p.add_argument('seed',type=int);p.add_argument('scale',type=int,choices=[1,4]);a=p.parse_args();make(a.path,a.seed,a.scale)
