"""Regenerate the service manuscript's figures from verified per-block CSV files."""
import argparse
import csv
import math
from pathlib import Path
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.lines import Line2D
PAPER={'font.size':9,'font.family':'DejaVu Sans','axes.spines.top':False,'axes.spines.right':False,
       'axes.labelcolor':'#23282d','xtick.color':'#32383b','ytick.color':'#32383b','axes.axisbelow':True,
       'pdf.fonttype':42,'savefig.bbox':'tight','svg.hashsalt':'junction-memcached'}
BLUE='#1c5a8a';GREEN='#147d74';ORANGE='#bd652e';GREY='#626b76';BLACK='#263239'
def read(p):
    with p.open() as f:return list(csv.DictReader(f))
def publish(fig,out,name):
    fig.savefig(out/(name+'.pdf'),metadata={'Creator':'Junction service study','CreationDate':None,'ModDate':None})
    plt.close(fig)
def primary(root,out):
    eff=read(root/'analysis/effects.csv');fig,axs=plt.subplots(1,2,figsize=(7,2.65),sharey=True)
    names=['250 µs, timing','250 µs, socket','1 ms, timing','1 ms, socket']
    for ax,stack,col in zip(axs,['linux','junction'],[BLUE,GREEN]):
        ax.axvspan(-10,10,color='#eef3f2');ax.axvline(0,color=GREY,lw=.8)
        points=[r for r in eff if r['stack']==stack]
        points.sort(key=lambda r:(int(r['gap_us']),r['contrast']))
        for i,r in enumerate(points):
            y=3-i;x=float(r['intended_estimate_us']);lo=float(r['intended_simultaneous_low_us']);hi=float(r['intended_simultaneous_high_us'])
            ax.errorbar(x,y,xerr=[[x-lo],[hi-x]],fmt='o',color=col,capsize=3,lw=1.6,ms=5)
        ax.set(title=stack.capitalize(),xlim=(-11,11),xticks=[-10,-5,0,5,10],ylim=(-.55,3.55),yticks=range(4));ax.set_yticklabels(names[::-1])
        ax.grid(axis='x',color='white',lw=.7)
    fig.supxlabel('Change in first-GET p99 (µs)',fontsize=9);fig.tight_layout(rect=(0,.05,1,1));publish(fig,out,'first-probe')
def sharing(root,out):
    rows=read(root/'capacity-analysis-final/blocks.csv')
    fig,ax=plt.subplots(figsize=(6.8,3.0));ax.axhspan(1,200,color='#ecf5ee');ax.axhline(200,color=GREY,lw=.9,ls='--')
    colors={'one':BLUE,'four-sync':ORANGE,'four-stagger':GREEN}
    labels={'one':'One cache','four-sync':'Four, aligned','four-stagger':'Four, staggered'}
    for shape,col in colors.items():
        for level,mark in [('quiet','o'),('candidate','^')]:
            v=[r for r in rows if r['shape']==shape and r['level']==level and r['role']=='shared']
            ax.scatter([float(r['work_fraction']) for r in v],[float(r['all_p99_us']) for r in v],s=27,marker=mark,
                       alpha=.85,facecolor=col if level=='quiet' else 'none',edgecolor=col,lw=1.0)
    ax.set(xlim=(.47,1.0),ylim=(80,2000),yscale='log',xlabel='Verified batch work / matched dedicated throughput',
           ylabel='Worst cache’s whole-train p99 (µs)');ax.set_yticks([100,200,400,800,1600],labels=['100','200','400','800','1,600'])
    ax.grid(axis='y',alpha=.18);hs=[Line2D([],[],color=c,lw=2,label=labels[k]) for k,c in colors.items()]
    hs+= [Line2D([],[],marker=m,color=BLACK,lw=0,label=t,mfc=BLACK if m=='o' else 'none') for m,t in [('o','Quiet'),('^','Candidate')]]
    ax.legend(handles=hs,loc='lower left',fontsize=7,ncol=3,frameon=False)
    fig.tight_layout();publish(fig,out,'ordinary-sharing')
def wire(root,out):
    data=read(root/'wire/positions.csv');fig,axs=plt.subplots(1,2,figsize=(7,2.8),sharey=True)
    for ax,g in zip(axs,['250','1000']):
        vals=[r for r in data if r['block']=='captured' and r['stack']=='linux' and r['gap']==g];vals.sort(key=lambda r:int(r['pos']))
        for field,color,label,mark in [('app_p99_us',BLACK,'Application','o'),('client_p99_us',BLUE,'Client capture','s'),('server_p99_us',ORANGE,'Server capture','^')]:
            ax.plot(range(1,9),[float(v[field]) for v in vals],color=color,marker=mark,markersize=3,lw=1.4,label=label)
        ax.axhline(200,color=GREY,lw=.9,ls='--');ax.set(title=('250 µs quiet interval' if g=='250' else '1 ms quiet interval'),xticks=range(1,9),xlabel='GET position');ax.grid(axis='y',alpha=.16)
    axs[0].set_ylabel('p99 interval (µs)');axs[1].legend(frameon=False,fontsize=7,loc='upper right');fig.tight_layout();publish(fig,out,'packet-positions')
def field(root,out):
    rows=[r for r in read(root/'etc-analysis/blocks.csv') if r['stratum']=='all']
    fig,axes=plt.subplots(1,2,figsize=(7.2,2.7),gridspec_kw={'width_ratios':[1.8,1]})
    series=[('linux','isolated','Linux alone',BLUE),('linux','shared','Linux shared',ORANGE),('junction','isolated','Junction alone',GREEN)]
    for i,(stack,role,label,color) in enumerate(series):
        for j,scale in enumerate([1,4]):
            group=[r for r in rows if (r['stack'],r['role'],int(r['scale']))==(stack,role,scale)]
            x=j+(i-1)*.17
            ys=[float(r['p99_us']) for r in group]
            axes[0].scatter(x+np.linspace(-.025,.025,len(group)),ys,color=color,s=15,label=label if j==0 else None)
            axes[0].plot([x-.045,x+.045],[np.median(ys)]*2,color=color,lw=2)
            if role=='shared':
                ys=[float(r['work_fraction']) for r in group]
                axes[1].scatter(j+np.linspace(-.035,.035,len(group)),ys,color=color,s=19)
                axes[1].plot([j-.07,j+.07],[np.median(ys)]*2,color=color,lw=2)
    for ax in axes:
        ax.set(xticks=[0,1],xticklabels=['Original gaps','4× gaps'],xlim=(-.35,1.35));ax.grid(axis='y',alpha=.2)
    axes[0].set(ylabel='Whole-service p99 (µs)',ylim=(0,1550))
    axes[0].axhline(200,color=GREY,linestyle='--',lw=.8)
    axes[1].set(ylabel='Fraction of dedicated work',ylim=(0,1))
    axes[1].axhline(.5,color=GREY,linestyle='--',lw=.8)
    fig.legend(*axes[0].get_legend_handles_labels(),loc='upper center',ncol=3,frameon=False,fontsize=8)
    fig.tight_layout(rect=(0,0,1,.89));publish(fig,out,'field-model')

def main():
    p=argparse.ArgumentParser();p.add_argument('burst',type=Path);p.add_argument('out',type=Path);a=p.parse_args()
    a.out.mkdir(exist_ok=True,parents=True);plt.rcParams.update(PAPER)
    for fn in [primary,sharing,wire,field]:fn(a.burst,a.out)
if __name__=='__main__':main()
