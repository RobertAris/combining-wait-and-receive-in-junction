"""Create and verify the stretch overlay against the exact original native Linux sources."""
import argparse,difflib,hashlib,json,shutil,subprocess,tempfile
from pathlib import Path

p=argparse.ArgumentParser();p.add_argument('native',type=Path,help='root of the extracted native-admission-final tree');args=p.parse_args()
here=Path(__file__).resolve().parent
old=json.loads((here/'baseline-sha256.json').read_text())
def sha(data):return hashlib.sha256(data).hexdigest()
hunks=[];new={}
with tempfile.TemporaryDirectory(prefix='verify-borrow-') as d:
    temp=Path(d)
    for name,expected in old.items():
        src=args.native/name;before=src.read_bytes();after=(here/'src'/name).read_bytes()
        if sha(before)!=expected:raise ValueError(name+' source baseline mismatch')
        out=temp/name;out.parent.mkdir(parents=True,exist_ok=True);out.write_bytes(before);new[name]=sha(after)
        if before!=after:
            hunks.append('diff --git a/'+name+' b/'+name+'\n')
            hunks.extend(difflib.unified_diff(before.decode().splitlines(keepends=True),after.decode().splitlines(keepends=True),'a/'+name,'b/'+name))
    patch=''.join(hunks).encode(); subprocess.run(['git','apply','--check','-'],input=patch,cwd=temp,check=True)
    subprocess.run(['git','apply','-'],input=patch,cwd=temp,check=True)
    for name,expected in new.items():
        if sha((temp/name).read_bytes())!=expected:raise ValueError('postimage '+name)
    (here/'borrowed-from-native.patch').write_bytes(patch)
    (here/'overlay-sha256.json').write_text(json.dumps(dict(source='native-admission-final.tar.zst',patch_sha256=sha(patch),files=new,changed=[n for n in new if new[n]!=old[n]]),indent=2)+'\n')
    print(len(new),'verified inputs and outputs;',sum(v!=old[k] for k,v in new.items()),'changed;',sha(patch))
