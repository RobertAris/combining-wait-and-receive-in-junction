"""Rebuild the final figures, numerical text, paper and slides in a new directory."""
import argparse,hashlib,json,os,shutil,subprocess,sys
from pathlib import Path
HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[1];A=ROOT/'artifacts';E=A/'extension-2026-12-02';OLD=A/'cloudlab-2026-12-01'
def cmd(args,cwd=None):
    subprocess.run([str(a) for a in args],cwd=cwd,env={**os.environ,'SOURCE_DATE_EPOCH':'1796256000','TZ':'UTC'},check=True)
def compare(a,b):
    if a.read_bytes()!=b.read_bytes():raise ValueError(f'Replayed bytes differ: {a} vs {b}')
def main():
    p=argparse.ArgumentParser();p.add_argument('new_output',type=Path);o=p.parse_args().new_output.resolve();o.mkdir(parents=True,exist_ok=False)
    f=o/'figures';cmd([sys.executable,ROOT/'report/regenerate_figures.py','--data-root',OLD,'--output',f])
    oldgrid=OLD/'pair-329924/studies/qs-grid';grid=o/'joint-replay';grid.mkdir();(grid/'analysis').mkdir()
    for name in ('runs.csv','paired.csv'):
        reproduced=f/'qs-grid'/name;compare(reproduced,oldgrid/'analysis'/name);shutil.copy2(reproduced,grid/'analysis'/name)
    for name in ('study.json','joint-cpu-latency.json'):shutil.copy2(oldgrid/name,grid/name)
    cmd([sys.executable,HERE/'plot_joint.py',grid,f/'joint-grid.pdf'])
    output=o/'stretch-replay';output.mkdir()
    scripts={'stretch-light-dec02':'analyze_trials.py','stretch-retention-dec02':'analyze_diagnostics.py','stretch-frame-dec02':'analyze_frame.py'}
    for name,script in scripts.items():
        dest=output/name/'analysis';dest.parent.mkdir()
        cmd([sys.executable,ROOT/'extensions/borrowed'/script,E/name,dest])
        for csv in dest.glob('*.csv'):compare(csv,E/name/'analysis'/csv.name)
    cmd([sys.executable,HERE/'plot_stretch.py',output,f/'borrowed-frame.pdf'])
    cmd([sys.executable,HERE/'results_text.py',output,o])
    cmd([sys.executable,HERE/'saturation_text.py',E/'sharded',o])
    for name in ('wait-recv-final.tex','presentation-final.tex'):shutil.copy2(HERE/name,o/name)
    for name in ('wait-recv-final','presentation-final'):
        cmd(['latexmk','-pdf','-interaction=nonstopmode','-halt-on-error',name+'.tex'],cwd=o)
    receipt={}
    for file in sorted(list(f.glob('*.pdf'))+[o/'wait-recv-final.pdf',o/'presentation-final.pdf']):
        receipt[str(file.relative_to(o))]=hashlib.sha256(file.read_bytes()).hexdigest()
    (o/'receipt.json').write_text(json.dumps(receipt,indent=2)+'\n')
if __name__=='__main__':main()
