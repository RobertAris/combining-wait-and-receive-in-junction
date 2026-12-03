"""Draw the within-block 4-KiB frame versus batch results from their verified CSV exports."""
import argparse,csv
from pathlib import Path
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np
p=argparse.ArgumentParser();p.add_argument('evidence',type=Path);p.add_argument('output',type=Path);args=p.parse_args()
def read(study):
    with (args.evidence/study/'analysis/paired.csv').open() as f:return list(csv.DictReader(f))
batch=read('stretch-light-dec02');frame=read('stretch-frame-dec02')
settings=[('Immediate\nrelease',[r for r in batch if int(r['size'])==4096 and int(r['hold_us'])==0]),('50 µs per\nreceive batch',[r for r in batch if int(r['size'])==4096 and int(r['hold_us'])==50]),('50 µs per\ncompleted echo',[r for r in frame if int(r['size'])==4096])]
fig,axes=plt.subplots(1,2,figsize=(7.6,2.55),layout='constrained')
for ax,key,mult,title in [(axes[0],'guest_cpu_us_per_completion',1,'Event-loop CPU (µs/echo)'),(axes[1],'intended_p99_ns',.001,'Intended-arrival p99 (µs)')]:
    ax.axhline(0,color='#88949b',lw=.8)
    for ix,(_,rows) in enumerate(settings):
        assert len(rows)==5
        col=key if key in rows[0] else 'delta_'+key
        ys=[float(r[col])*mult for r in sorted(rows,key=lambda r:int(r['block']))]
        xs=ix+np.linspace(-.11,.11,len(ys))
        ax.scatter(xs,ys,s=20,facecolors='white',edgecolors='#176e76',lw=1,zorder=3)
        ax.hlines(np.median(ys),ix-.21,ix+.21,colors='#973c16',lw=2,zorder=4)
    ax.set_xticks(range(len(settings)),[s[0] for s in settings],fontsize=8)
    ax.set_xlim(-.5,2.5);ax.set_ylabel(title,fontsize=9);ax.tick_params(axis='y',labelsize=8)
    ax.grid(axis='y',alpha=.18);ax.spines[['top','right']].set_visible(False)
fig.savefig(args.output,bbox_inches='tight',metadata={'CreationDate':None,'ModDate':None})
