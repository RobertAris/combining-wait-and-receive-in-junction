"""Plot all direct-Junction held blocks using their common stock dedicated reference."""
import argparse
import csv
import json
from pathlib import Path
from figures import plt,PAPER,BLUE,GREEN,ORANGE,GREY,publish

def direct(folder,out):
    lock=json.loads((folder/'plans/shareh1-selection.json').read_text())
    with (folder/'shareh1-cells.csv').open() as f:rows=list(csv.DictReader(f))
    if len(rows)!=40:raise ValueError('incomplete held block series')
    fig,(work,lat)=plt.subplots(1,2,figsize=(7.0,2.48))
    for role,label,color,marker in [('stock','Stock IAS',BLUE,'o'),('candidate','Shared control',GREEN,'s')]:
        name=lock[role]['label'];q=sorted((r for r in rows if r['co']=='True' and r['treatment']==name),key=lambda x:int(x['block']))
        if [int(v['block']) for v in q]!=list(range(1,11)):raise ValueError('unpaired held points')
        x=[int(v['block']) for v in q]
        work.plot(x,[float(v['common_work_fraction']) for v in q],color=color,marker=marker,ms=3,lw=.9,label=label)
        lat.plot(x,[float(v['all_p99_us']) for v in q],color=color,marker=marker,ms=3,lw=.9)
    work.set(ylabel='Fraction of dedicated work rate',xlabel='Paired block')
    lat.axhline(200,color=GREY,ls='--',lw=.9);lat.set(ylabel='All-position GET p99 (µs)',xlabel='Paired block')
    for a in (work,lat):a.set_xticks([1,3,5,7,9]);a.grid(axis='y',alpha=.25)
    fig.legend(*work.get_legend_handles_labels(),loc='upper center',ncol=2,fontsize=8,frameon=False)
    fig.tight_layout(rect=(0,0,1,.9));publish(fig,out,'junction-held')
def cache(folder,out):
    with (folder/'analysis/curves.csv').open() as f:rows=list(csv.DictReader(f))
    fig,(cal,held)=plt.subplots(1,2,figsize=(7.0,2.55))
    for arm,label,color,marker in [('stock','Libevent',BLUE,'o'),('native','Copied wait_recv',GREEN,'s')]:
        rr=sorted((r for r in rows if r['mode']==arm and r['stage']=='cal'),key=lambda r:int(r['rate']))
        x=[float(r['achieved'])/1000 for r in rr];y=[float(r['p99_us']) for r in rr]
        cal.plot(x,y,color=color,lw=.75,alpha=.7,label=label)
        for xx,yy,r in zip(x,y,rr,strict=True):
            cal.plot(xx,yy,marker,ms=4,color=color,mfc=color if r['clean']=='True' else 'white')
        for r in (r for r in rows if r['mode']==arm and r['stage']=='held'):
            held.plot(float(r['achieved'])/1000,float(r['p99_us']),marker,ms=3.2,color=color,mfc=color if r['clean']=='True' else 'white',alpha=.85)
    for a,title in [(cal,'Load calibration'),(held,'Held paired blocks')]:
        a.set(title=title,xlabel='Achieved thousands of ops/s',yscale='log')
        a.axhline(200,color=GREY,lw=.9,ls='--');a.grid(axis='y',alpha=.25)
    cal.set_ylabel('Intended-arrival p99 (µs)')
    fig.legend(*cal.get_legend_handles_labels(),loc='upper center',ncol=2,fontsize=8,frameon=False)
    fig.tight_layout(rect=(0,0,1,.9));publish(fig,out,'waitrecv-cache')
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('figure',choices=('direct','cache'));p.add_argument('data',type=Path);p.add_argument('out',type=Path)
    a=p.parse_args();plt.rcParams.update(PAPER);a.out.mkdir(parents=True,exist_ok=True);{'direct':direct,'cache':cache}[a.figure](a.data,a.out)
