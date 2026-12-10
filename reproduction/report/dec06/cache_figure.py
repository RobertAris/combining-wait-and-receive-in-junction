"""Draw held and calibration Memcached outcomes, preserving sender qualification."""
import argparse
import json
from pathlib import Path
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D

def figure(rows, output):
    fig,(lat,rate)=plt.subplots(1,2,figsize=(7.0,2.65),layout='constrained')
    for ax in (lat,rate):
        ax.spines[['top','right']].set_visible(False)
        ax.tick_params(labelsize=8)
        ax.set_xlabel('Offered load (thousand ops/s)',fontsize=9)
    lat.set_ylabel('Intended-arrival p99 (µs)',fontsize=9)
    rate.set_ylabel('In-window throughput (thousand ops/s)',fontsize=9)
    lat.axhline(200,color='.45',lw=.9,ls='--')
    rate.axline((0,0),(1,1),lw=.9,color='.5',ls='--')
    calibration=[r for r in rows if r['phase']=='calibration']
    legend=[]
    for arm,color,mark in [('libevent','#995000','s'),('native','#176485','o')]:
        points=sorted((r for r in calibration if r['arm']==arm),key=lambda r:r['rate'])
        if len({r['rate'] for r in points})!=len(points):raise ValueError('duplicate calibration rate for '+arm)
        for ax,key,scale in [(lat,'p99',1),(rate,'achieved',1000)]:
            valid=[r for r in points if r[key] is not None]
            ax.plot([r['rate']/1000 for r in valid],[r[key]/scale for r in valid],
                    color=color,lw=1,alpha=.65,zorder=1)
            for r in valid:
                ax.scatter(r['rate']/1000,r[key]/scale,marker=mark,s=18,edgecolor=color,lw=.9,
                           facecolor=color if r['classification']!='unqualified' else 'white',zorder=3)
            for r in rows:
                if r['phase'] in ('held','outer') and r['arm']==arm and r[key] is not None:
                    glyph='|' if r['phase']=='held' else '+'
                    if r['classification']=='unqualified':glyph='x'
                    ax.plot(r['rate']/1000,r[key]/scale,marker=glyph,color=color,ms=5,alpha=.7,zorder=2)
        legend.append(Line2D([],[],color=color,marker=mark,ms=4,lw=.8,label=arm))
    lat.legend(handles=legend,fontsize=8,loc='upper left',frameon=False)
    rate.legend(handles=[Line2D([],[],linestyle='none',color='.25',marker=m,ms=5,label=label)
                         for m,label in [('|','Primary pairs'),('+','Outer pairs'),('x','Timing or integrity failed')]],
                fontsize=7,loc='upper left',frameon=False)
    rate.set_xlim(left=0);rate.set_ylim(bottom=0)
    fig.savefig(output,metadata={'CreationDate':None})
    plt.close(fig)
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('results',type=Path);p.add_argument('output',type=Path)
    a=p.parse_args();figure(json.loads(a.results.read_bytes())['all_trials'],a.output)
