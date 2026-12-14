"""Render the Memcached transmit subtree from the complete folded hardware profiles."""
import argparse
from collections import Counter,defaultdict
from pathlib import Path

import matplotlib.pyplot as plt
from matplotlib.patches import Patch,Rectangle

from figures import NAMES,save
from replay_case import STUDY,require

COLORS={'memcached':'#dfa66b','guest-libc':'#86b6ae','junction_run':'#8db0ce'}
DEPTH=6

def subtree(path):
    nodes=Counter()
    children=defaultdict(set)
    total=0
    for line in path.read_text().splitlines():
        chain,weight=line.rsplit(' ',1)
        n=int(weight)
        require(n>0,'invalid folded weight')
        total+=n
        frames=chain.split(';')
        if 'memcached!transmit' not in frames:continue
        start=frames.index('memcached!transmit')
        selected=frames[start:start+DEPTH]
        for i in range(1,len(selected)+1):
            key=tuple(selected[:i]);nodes[key]+=n;children[key[:-1]].add(key)
    root=('memcached!transmit',)
    require(0<nodes[root]<=total,'no recognized transmit samples')
    return nodes,children,total

def draw(ax,path,label):
    nodes,children,total=subtree(path)
    transmit=nodes[('memcached!transmit',)]
    # The ordering is lexical for both arms. Parent widths include descendants.
    def visit(parent,start):
        pos=start
        for key in sorted(children[parent]):
            width=100*nodes[key]/transmit
            obj,name=key[-1].split('!',1)
            y=len(key)-1
            ax.add_patch(Rectangle((pos,y),width,.91,fc=COLORS.get(obj,'#b2b3b1'),
                                   ec='white',lw=.4,clip_on=True))
            name=name.split('@@',1)[0].split('(',1)[0].split('::')[-1]
            if width>=max(3.5,len(name)*.68):
                ax.text(pos+width/2,y+.45,name,ha='center',va='center',fontsize=7.5,clip_on=True)
            visit(key,pos)
            pos+=width
    visit((),0)
    ax.set(xlim=(0,100),ylim=(0,DEPTH),yticks=[],xticks=[])
    ax.set_title(f'{label}   ·   {transmit:,} of {total:,} samples ({100*transmit/total:.1f}%)',fontsize=10,loc='left')
    for spine in ax.spines.values():spine.set_visible(False)

def render(out,pilot=False):
    src=STUDY/'analysis/flames'
    arms=['ordinary'] if pilot else ['ordinary','native']
    fig,axes=plt.subplots(len(arms),1,figsize=(7.35,2.45*len(arms)),squeeze=False,layout='constrained')
    for ax,arm in zip(axes[:,0],arms):
        path=src/(f'{arm}-650000-pilot.folded' if pilot else f'{arm}-850000.folded')
        draw(ax,path,NAMES[arm])
    axes[-1,0].set_xlabel('Width is the share of observed transmit stacks within each arm')
    fig.legend(handles=[Patch(facecolor=v,label={'memcached':'Memcached','guest-libc':'Guest libc','junction_run':'Junction runtime'}[k]) for k,v in COLORS.items()],
               loc='outside lower center',ncols=3,frameon=False,fontsize=8)
    save(fig,out/('memcached-transmit-pilot' if pilot else 'memcached-transmit-stacks'))

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--pilot',action='store_true')
    p.add_argument('--output',type=Path,default=STUDY/'figures')
    args=p.parse_args();args.output.mkdir(parents=True,exist_ok=True);render(args.output,args.pilot)
