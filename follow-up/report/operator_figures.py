"""Compare absolute verified throughput and burst latency across closed placements."""
import argparse
from pathlib import Path
from figures import BLUE, GREEN, GREY, ORANGE, PAPER, plt, publish, read


def draw(data, dest):
    stock = [row for row in read(data / 'hwf1-cells.csv') if row['co']=='True' and row['treatment']=='hw50be1']
    host = [row for row in read(data / 'native-control.csv') if row['co']=='True']
    if len(stock)!=3 or len(host)!=5 or any(row['qualifies']!='True' for row in host):
        raise ValueError('incomplete operator comparison')
    fig, ax = plt.subplots(figsize=(6.7, 2.6))
    ax.axhspan(0,200,color='#eff6f3',zorder=0)
    ax.axhline(200,color=GREY,ls='--',lw=.9)
    ax.text(.99,202,'200 µs target',ha='right',transform=ax.get_yaxis_transform(),fontsize=8,color=GREY)
    ax.scatter([float(r['worker_mib_s']) for r in stock],[float(r['all_p99_us']) for r in stock],
               color=BLUE,s=30,label='Stock IAS, guest (3 calibration blocks)')
    ax.scatter([float(r['worker_mib_s']) for r in host],[float(r['whole_us']) for r in host],
               marker='s',color=ORANGE,s=30,label='Stock IAS, host worker (5 fresh blocks)')
    ax.set(xlabel='Verified compressor input (MiB/s)',ylabel='Whole-burst p99 (µs)',ylim=(90,219),xlim=(157,228))
    ax.grid(axis='y',linewidth=.5,alpha=.35)
    ax.legend(loc='lower center',fontsize=8,frameon=False)
    fig.tight_layout()
    publish(fig,dest,'operator-placement')

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('data',type=Path);p.add_argument('out',type=Path)
    a=p.parse_args();plt.rcParams.update(PAPER);a.out.mkdir(parents=True,exist_ok=True);draw(a.data,a.out)
