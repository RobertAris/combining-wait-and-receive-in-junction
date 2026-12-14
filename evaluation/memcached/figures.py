"""Create the print figures from verified trial-level rows and the original echo grid."""
import argparse
from collections import defaultdict
import csv
import json
from pathlib import Path
from statistics import median

import matplotlib as mpl
mpl.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
import numpy as np

from replay_case import STUDY, REPO, require
from load_curves import render

COLORS={'ordinary':'#315574','native':'#bf522e','epoll':'#508265','stock':'#72669b'}
NAMES={'ordinary':'Ordinary libevent','native':'Native wait + receive','epoll':'Staged epoll','stock':'Stock runtime'}
MARKS={'ordinary':'o','native':'D','epoll':'s','stock':'^'}
plt.rcParams.update({'font.size':9,'axes.spines.top':False,'axes.spines.right':False,
                     'axes.titlelocation':'left','axes.titleweight':'semibold','pdf.fonttype':42,
                     'svg.fonttype':'none','svg.hashsalt':'junction-receive-331446'})

def save(fig,path):
    fig.savefig(path.with_suffix('.pdf'),bbox_inches='tight',metadata={'CreationDate':None,'ModDate':None})
    fig.savefig(path.with_suffix('.svg'),bbox_inches='tight',metadata={'Date':None})
    plt.close(fig)

def rows_at(path):
    with path.open(newline='') as f:return list(csv.DictReader(f))

def echo(out):
    source=REPO/'artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-grid/analysis/runs.csv'
    raw=rows_at(source)
    require(len(raw)==540 and all(r['valid']=='True' for r in raw),'echo grid validity')
    g=defaultdict(dict)
    for r in raw:
        cell=tuple(int(r[k]) for k in ('size','registered','active','rate','block'))
        trial=source.parents[1]/'runs'/r['id']
        case=json.loads((trial/'case.json').read_text())
        lines=(trial/'server/server.log').read_text(errors='replace').splitlines()
        record=json.loads(next(line for line in reversed(lines) if line.startswith('{"mode":')))
        require(record['mode']==r['variant'] and record['errors']==0 and
                record['measured_completed']==case['count'],'echo raw completion')
        cost=(record['cpu_end_ns']-record['cpu_start_ns'])/(1000*case['count'])
        require(cost==float(r['guest_cpu_us_per_request']),'echo raw CPU mismatch')
        g[cell][r['variant']]=cost
    fig,axes=plt.subplots(1,2,figsize=(6.8,3.3),layout='constrained',sharey=True)
    counts=[(reg,active) for reg in (64,256) for active in (1,16,64)]
    for ax,size,rates in zip(axes,(64,4096),((1000,1750,3000),(1000,6000,32000))):
        matrix=[]
        for reg,active in counts:
            row=[]
            for rate in rates:
                paired=[g[size,reg,active,rate,b] for b in range(1,6)]
                require(all(set(p)=={'native','direct','wrapper'} for p in paired),'echo missing pair')
                row.append(median(100*(1-p['native']/p['direct']) for p in paired))
            matrix.append(row)
        im=ax.imshow(matrix,vmin=0,vmax=6,cmap='Blues',aspect='auto')
        ax.set_xticks(range(3),[f'{r/1000:g}k' for r in rates])
        ax.set_yticks(range(6),[f'{r}/{a}' for r,a in counts])
        ax.set_xlabel('Offered echoes/s')
        ax.set_title('64 bytes' if size==64 else '4 KiB')
        for i,line in enumerate(matrix):
            for j,value in enumerate(line):
                ax.text(j,i,f'{value:.1f}',ha='center',va='center',color='white' if value>3.5 else '#132b48')
    axes[0].set_ylabel('Registered / active sockets')
    fig.colorbar(im,ax=axes,shrink=.84,label='Loop CPU saved (%)')
    save(fig,out/'echo-loop')

def series(ax,rows,metric,units,arms=tuple(COLORS)):
    for arm in arms:
        cells=defaultdict(list)
        for r in rows:
            if r['arm']==arm and r[metric]!='':cells[int(r['offered_ops_s'])].append(float(r[metric]))
        xs=sorted(cells)
        if not xs:continue
        vals=[cells[x] for x in xs]
        x=np.array(xs)/1000
        y=np.array([median(v) for v in vals])
        ax.errorbar(x,y,yerr=[y-[min(v) for v in vals],[max(v) for v in vals]-y],
                    marker=MARKS[arm],linestyle='-' if arm in ('ordinary','native') else 'none',
                    color=COLORS[arm],label=NAMES[arm],ms=5,markerfacecolor='white',capsize=2,lw=1.4)
    ax.set(xlabel='Offered load (thousand ops/s)',ylabel=units)
    ax.grid(axis='y',alpha=.22)

def utilization(out,rows):
    fig,(fg,pol)=plt.subplots(2,1,figsize=(6.6,4.65),layout='constrained',sharex=True,
                             gridspec_kw={'height_ratios':[3,1]})
    series(fg,rows,'worker_pct','Foreground occupancy (%)')
    series(pol,rows,'poller_pct','Poller (%)')
    fg.set_ylim(0,106);pol.set_ylim(0,108);pol.set_yticks([0,100])
    fg.set_xlabel('');fg.axhline(100,lw=.8,ls=':',color='.35')
    fg.set_title('Memcached CPU utilization');fg.legend(frameon=False,ncol=2,fontsize=8)
    save(fig,out/'memcached-utilization')

def effects(out,rows):
    fig,axes=plt.subplots(3,1,figsize=(7,5.7),layout='constrained',sharex=True)
    specs=[('goodput_ops_s','Goodput change (%)'),('foreground_us_per_reply','CPU cost change (%)'),
           ('p50_us','Median latency change (%)')]
    by={(int(r['block']),r['arm'],int(r['offered_ops_s'])):r for r in rows}
    rates=sorted({int(r['offered_ops_s']) for r in rows})
    for ax,(metric,label) in zip(axes,specs):
        for rate in rates:
            pairs=[]
            for b in range(1,6):
                a,c=by[b,'native',rate],by[b,'ordinary',rate]
                if a[metric] and c[metric]:
                    change=100*(float(a[metric])/float(c[metric])-1)
                    pairs.append(change)
                    ax.scatter(rate/1000+(b-3)*2.8,change,s=13,color='#879bad',alpha=.9)
            if pairs:ax.scatter(rate/1000,median(pairs),marker='_',s=120,lw=2.2,color='#a84425',zorder=3)
        ax.axhline(0,color='.32',ls=':',lw=.9);ax.set_ylabel(label);ax.grid(axis='y',alpha=.18)
    axes[0].set_title('Native change relative to ordinary libevent')
    axes[0].legend(handles=[Line2D([0],[0],marker='o',ls='none',color='#879bad',label='Matched block'),
                            Line2D([0],[0],marker='_',ls='none',ms=12,color='#a84425',label='Median')],frameon=False,ncol=2)
    axes[-1].set_xlabel('Offered load (thousand ops/s)')
    save(fig,out/'memcached-paired')

def progress(out,rows):
    fig,(co,late)=plt.subplots(1,2,figsize=(7.3,3.1),layout='constrained')
    for r in rows:
        r['by_end_pct']=str(100*int(r['by_end'])/int(r['planned']))
        r['timeout_pct']=str(100*int(r['timeout'])/int(r['planned']))
    series(co,rows,'by_end_pct','Measured arrivals completed (%)',('ordinary','native'))
    series(late,rows,'timeout_pct','Timed out by drain (%)',('ordinary','native'))
    co.set_title('By the measurement end');late.set_title('After the two-second drain')
    co.legend(frameon=False,fontsize=8)
    save(fig,out/'memcached-completions')

def profile(out,source):
    rows=rows_at(source)
    labels=['readiness','mutex primitives','cache lookup and LRU','packet I/O','scheduling','TCP control','byte copy','other or unresolved']
    fig,axes=plt.subplots(1,2,figsize=(8,3.7),sharey=True,layout='constrained')
    for ax,rate in zip(axes,(300000,850000)):
        for i,arm in enumerate(('ordinary','native','epoll')):
            for j,cat in enumerate(labels):
                values=[(float(r['cycles_low'])+float(r['cycles_high']))/2 for r in rows
                        if r['arm']==arm and int(r['rate'])==rate and r['category']==cat]
                require(len(values)==3,'profile block count')
                y=j+(i-1)*.21
                ax.plot([min(values),max(values)],[y,y],color=COLORS[arm],lw=1.5)
                ax.scatter(median(values),y,color=COLORS[arm],marker=MARKS[arm],s=15)
        ax.set_yticks(range(len(labels)),labels);ax.set_xlabel('Sampled cycles / reply')
        ax.set_title(f'{rate//1000:,}k offered ops/s');ax.grid(axis='x',alpha=.22)
    axes[0].invert_yaxis()
    axes[1].legend(handles=[Line2D([0],[0],ls='none',marker=MARKS[a],color=COLORS[a],label=NAMES[a]) for a in ('ordinary','native','epoll')],frameon=False,fontsize=8)
    save(fig,out/'memcached-profile-cost')

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--echo-only',action='store_true')
    parser.add_argument('--skip-profiles',action='store_true')
    parser.add_argument('--output',type=Path,default=STUDY/'figures')
    args=parser.parse_args();args.output.mkdir(parents=True,exist_ok=True)
    echo(args.output)
    if args.echo_only:return
    path=STUDY/'analysis/held-runs.csv'; rows=rows_at(path)
    require(len(rows)==90,'all held epochs required')
    for fmt in ('pdf','svg'):render(path,args.output/('memcached-load-curves.'+fmt))
    utilization(args.output,rows);effects(args.output,rows);progress(args.output,rows)
    if not args.skip_profiles:profile(args.output,STUDY/'analysis/flames/costs.csv')

if __name__=='__main__':main()
