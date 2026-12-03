"""Use a small synthetic physical matrix to check figure coverage and refusal paths."""
import csv
import itertools
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

plot=Path(__file__).with_name('plot_physical_grid.py')
with tempfile.TemporaryDirectory() as d:
    tmp=Path(d);target=tmp/'grid.pdf';table=tmp/'summary.csv'
    env=os.environ|{'MPLCONFIGDIR':str(tmp/'mpl'),'SOURCE_DATE_EPOCH':'0'}
    rows=[]
    for size,reg,active in itertools.product((64,4096),(64,256),(1,16,64)):
        for rate,mode in itertools.product((1000,4000,16000) if size==64 else (1000,2000,8000),
                                           ('direct','wrapper','native')):
            n=0 if (size,reg,active,rate)==(4096,256,64,8000) else (3 if active==16 else 5)
            row=dict(purpose='performance',analysis_scope='performance',backend='dpdk',seed=1112026,
                     registered=reg,active=active,size=size,rate=rate,count=rate*30,warmup=rate*5,
                     generator='c-poll-v1',pacing='spin',instrumentation='release_ns',library_sha256='a'*64,
                     variant=mode,planned_blocks=5,valid_blocks=n,paired_blocks=n)
            for metric,values in (('p99_us',(18.0,20.5,24.0)),('runtime_cpu_us_per_request',(0.0,3.2,7.0))):
                for end,v in zip(('min','median','max'),values):row[metric+'_'+end]=v if n else ''
            rows.append(row)
    def write(data):
        with table.open('w',newline='') as f:
            w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(data)
    def call(path):
        return subprocess.run([sys.executable,str(plot),str(table),str(path)],env=env,capture_output=True,text=True)
    write(rows);p=call(target);assert p.returncode==0,p.stderr
    blob=target.read_bytes();assert blob.startswith(b'%PDF-') and len(re.findall(rb'/Type\s*/Page\b',blob))==4
    assert call(target).returncode!=0 and target.read_bytes()==blob
    for i,invalid in enumerate((rows[:-1],rows+[rows[0]], [rows[0]|{'backend':'tap'},*rows[1:]],
                               [rows[0]|{'p99_us_min':210.0},*rows[1:]],
                               [rows[0]|{'paired_blocks':4},*rows[1:]],
                               [r|{'valid_blocks':5} for r in rows],
                               [r|{'warmup':0} for r in rows])):
        write(invalid);bad=tmp/f'bad{i}.pdf';assert call(bad).returncode!=0 and not bad.exists()
print('Four physical matrix pages, incomplete and zero-cell coverage, no overwrite, and five invalid inputs checked.')
