"""Derive the Redis or catalog GET group supervisor while retaining its original watchdog."""
import argparse
import hashlib
from pathlib import Path

BASE_HASH='59dc7d1d2a35166c803c4d1e8e4423fd18377aa792752fbde9661f4307cd5e54'
def generate(source,target,mode):
    data=source.read_bytes()
    if hashlib.sha256(data).hexdigest()!=BASE_HASH:raise ValueError('coordinated supervisor source changed')
    s=data.decode()
    if s.count("BASE / 'mc_coordinated'")!=2:raise ValueError('unexpected client references')
    s=s.replace("BASE / 'mc_coordinated'",f"BASE / '{mode}_coordinated'")
    if mode=='trace':
        where="    for item in items:\n";assert where in s
        s=s.replace(where,"""    catalog_sha = cfg['catalog_sha256']
    if not isinstance(catalog_sha, str) or len(catalog_sha)!=64 or any(c not in '0123456789abcdef' for c in catalog_sha):
        raise ValueError('unexpected catalog digest')
    catalog = BASE / 'catalogs' / (catalog_sha + '.tsv')
    if catalog.resolve()!=catalog or sha(catalog)!=catalog_sha:
        raise ValueError('catalog verification failed')
"""+where,1)
        old="env = {**os.environ, 'MC_COMMON_EPOCH_NS': str(origin)}";assert old in s
        s=s.replace(old,"env = {**os.environ, 'MC_COMMON_EPOCH_NS': str(origin), 'MC_CATALOG': str(catalog)}")
    elif mode!='redis':raise ValueError(mode)
    with target.open('x') as f:f.write(s)
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('source',type=Path);p.add_argument('target',type=Path);p.add_argument('mode',choices=['trace','redis'])
    a=p.parse_args();generate(a.source,a.target,a.mode)
