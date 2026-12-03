"""Render the two predeclared operator outcomes at all 36 physical grid settings."""
import argparse,json,sys
from pathlib import Path
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
p=argparse.ArgumentParser();p.add_argument('study',type=Path);p.add_argument('output',type=Path);a=p.parse_args()
sys.path.insert(0,str(Path(__file__).resolve().parents[1]));from joint_cpu_latency import analyze
info=analyze(a.study);assert info==json.loads((a.study/'joint-cpu-latency.json').read_text())
rows=info['settings'];assert len(rows)==36
fig,axes=plt.subplots(1,2,figsize=(7.5,3.55),layout='constrained')
for ax,size in zip(axes,[64,4096]):
    rates=sorted(set(x['rate'] for x in rows if x['size']==size))
    for r in [x for x in rows if x['size']==size]:
        x=rates.index(r['rate']);y=([64,256].index(r['registered'])*3+[1,16,64].index(r['active']))
        m=r['contrasts']['native-direct']['runtime'];c,l=m['median_cpu'],m['median_p99'];win=c<0 and l<=0
        bg='#c1e1ce' if win else '#f0f1f2'
        ax.add_patch(Rectangle((x-.5,y-.5),1,1,facecolor=bg,edgecolor='white',lw=1.8))
        def fmt(n):return '0' if n==0 else f'{n:+.3f}'.rstrip('0').rstrip('.')
        ax.text(x,y,fmt(c)+'\n'+fmt(l),ha='center',va='center',fontsize=7.4,color='#14252c',linespacing=1.25)
    ax.set(xlim=(-.5,2.5),ylim=(5.5,-.5));ax.set_xticks(range(3),[f'{n:,}' for n in rates],fontsize=8);ax.set_yticks(range(6),['64 / 1','64 / 16','64 / 64','256 / 1','256 / 16','256 / 64'],fontsize=8)
    ax.axhline(2.5,color='#92a2a7',lw=1);ax.tick_params(length=0);ax.set_xlabel('Offered echoes/s',fontsize=9);ax.set_title('64-byte echoes' if size==64 else '4-KiB echoes',loc='left',fontsize=11)
    for sp in ax.spines.values():sp.set_visible(False)
axes[0].set_ylabel('Registered / active sockets',fontsize=9)
fig.savefig(a.output,metadata={'CreationDate':None,'ModDate':None},bbox_inches='tight')
