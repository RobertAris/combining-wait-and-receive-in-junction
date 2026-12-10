"""Plot both cache ladders, including measured requests and late warmup replies at overload."""
import argparse
import json
from pathlib import Path

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.ticker import LogLocator


def figure(result, output):
    fig,axes=plt.subplots(1,3,figsize=(7,2.75),layout='constrained')
    latency,scored,wall=axes
    colors={'libevent':'#995000','native':'#176485'}
    styles={'original':('--','s'),'buffered':('-','o')}
    for label,rows in result['cases'].items():
        line,marker=styles[label]
        for arm,color in colors.items():
            selected=sorted((r for r in rows if r['arm']==arm and 'vm_sha256' in r),key=lambda r:r['rate'])
            for ax,key,scale in ((latency,'all_offered_p99_us',1000),(scored,'scored_cohort_ops_s',1000),(wall,'all_replies_ops_s',1000)):
                x=[r['offered']/1000 for r in selected]
                y=[r[key]/scale if r[key] is not None else float('nan') for r in selected]
                ax.plot(x,y,ls=line,color=color,lw=1.1,zorder=2)
                for offered,value,r in zip(x,y,selected,strict=True):
                    if r[key] is not None:
                        ax.plot(offered,value,ls='none',marker=marker,ms=4.7,markeredgecolor=color,
                                markerfacecolor=color if r['qualified'] and r['reserve'] else 'white',zorder=3)
    latency.set_yscale('log')
    latency.yaxis.set_major_locator(LogLocator(base=10,numticks=7))
    latency.axhline(.2,color='.4',ls=':',lw=.9)
    latency.set_title('Intended-arrival p99',fontsize=9)
    latency.set_ylabel('Latency (ms, log scale)',fontsize=8)
    scored.set_title('Requests due in window',fontsize=9)
    wall.set_title('All replies received in window',fontsize=9)
    for ax in (scored,wall):
        ax.axline((0,0),(1,1),ls=':',color='.5',lw=.9,zorder=1)
        ax.set_ylabel('Validated replies/s (thousands)',fontsize=8)
    complete=[r for rows in result['cases'].values() for r in rows if 'vm_sha256' in r]
    missing={}
    for r in complete:
        if r['all_offered_p99_us'] is None:
            missing.setdefault(r['rate'], []).append(r['offered']/1000)
    for observed in missing.values():
        # This marker identifies a censored group; its height has no latency units.
        xy=(sum(observed)/len(observed),.98)
        latency.plot(*xy,transform=latency.get_xaxis_transform(),marker='^',ls='none',
                     color='.22',ms=4,clip_on=False,zorder=4)
        latency.annotate(f'{len(observed)} runs',xy,xycoords=latency.get_xaxis_transform(),
                         xytext=(-4,0),textcoords='offset points',ha='right',va='center',fontsize=6.5)
    if complete:
        offered=[r['offered']/1000 for r in complete]
        delivery=[r[k]/1000 for r in complete for k in ('scored_cohort_ops_s','all_replies_ops_s')]
        pad_x=max((max(offered)-min(offered))*.055,10)
        pad_y=max((max(delivery)-min(delivery))*.10,10)
        for ax in axes:ax.set_xlim(min(offered)-pad_x,max(offered)+pad_x)
        for ax in (scored,wall):ax.set_ylim(min(delivery)-pad_y,max(delivery)+pad_y)
    for ax in axes:
        ax.set_xlabel('Offered load (thousand ops/s)',fontsize=8)
        ax.tick_params(labelsize=7)
        ax.spines[['top','right']].set_visible(False)
    latency.legend(handles=[Line2D([],[],color=c,label=n,lw=1.5) for n,c in colors.items()],
                   fontsize=7,frameon=False,loc='upper left')
    wall.legend(handles=[Line2D([],[],color='.3',marker=m,ls=s,ms=4,markerfacecolor='white',
                                label='Original clock' if name=='original' else 'Buffered clock')
                         for name,(s,m) in styles.items()],fontsize=6.8,frameon=False,loc='lower right')
    fig.savefig(output,metadata={'CreationDate':None})
    plt.close(fig)


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('input',type=Path);p.add_argument('output',type=Path)
    a=p.parse_args();figure(json.loads(a.input.read_bytes()),a.output)
