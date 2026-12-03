"""Plot complete block-level direct Junction measurements with matched dedicated references."""
import argparse
from pathlib import Path

from figures import plt, PAPER, BLUE, GREEN, ORANGE, GREY, read, publish


def calibration(root, out):
    rows=read(root/'junction-focus/cal-hi2.csv')
    modes=['fast10','slow50','slow100','slow120','slow150']
    fig,(latency,work)=plt.subplots(1,2,figsize=(7.0,2.50),sharex=True)
    latency.axhspan(0,200,color='#eff6f3');latency.axhline(200,lw=1,ls='--',color=GREY)
    for index,mode in enumerate(modes):
        runs=sorted([r for r in rows if r['mode']==mode and r['co']=='True'],key=lambda r:int(r['block']))
        if len(runs)!=3:raise ValueError('three co-running calibration blocks required')
        for shift,r in zip((-.13,0,.13),runs,strict=True):
            x=index+shift
            qualifies=r['fixed_gate']=='True'
            color=GREEN if qualifies else ORANGE
            latency.plot(x,float(r['all_p99_us']),'o',ms=4,color=color)
            latency.plot(x,float(r['subset_all_p99_us']),'_',ms=7,color=color)
            work.plot(x,100*float(r['common_work_fraction']),'o',ms=4,color=color)
    for ax in (latency,work):
        ax.set_xticks(range(len(modes)),['Fast\n10','Slow\n50','Slow\n100','Slow\n120','Slow\n150'])
        ax.set_xlim(-.50,4.5);ax.grid(axis='y',color='#dfe4e6',lw=.5);ax.tick_params(length=3)
        ax.set_xlabel('Wake policy and queue-delay setting (µs)')
    latency.set_ylim(0,320);latency.set_ylabel('Whole-burst p99 (µs)')
    work.set_ylim(68,94);work.set_ylabel('Verified work (% of dedicated)')
    fig.tight_layout(w_pad=1.5)
    publish(fig,out,'junction-stock')


if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('burst_root',type=Path);p.add_argument('out',type=Path);a=p.parse_args()
    plt.rcParams.update(PAPER);a.out.mkdir(parents=True,exist_ok=True);calibration(a.burst_root,a.out)
