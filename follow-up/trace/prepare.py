"""Materialize deterministic, anonymized object catalogs and access order from the pinned public sample."""
import argparse
import collections
import csv
import hashlib
import io
import json
import subprocess
from pathlib import Path

RAW_SHA='a7f0377b9e35af8ed72fb74df79408cae85700138e289f277d63e9bacc771ae1'

def base36(n):
    digits='0123456789abcdefghijklmnopqrstuvwxyz'
    out=''
    while n or not out:
        n,last=divmod(n,36);out=digits[last]+out
    return out

def build(source,destination):
    data=subprocess.check_output(['zstd','-qd','-c',str(source)])
    if len(data)!=37468997 or hashlib.sha256(data).hexdigest()!=RAW_SHA:
        raise ValueError('source bytes differ from the pinned Twitter sample')
    destination.mkdir(parents=True,exist_ok=False)
    reader=csv.reader(io.StringIO(data.decode('ascii')))
    for block in range(1,6):
        d=destination/str(block);d.mkdir()
        variants={};sequence=[];excluded=collections.Counter();nscan=0
        for i in range(200000):
            stamp,key,ks,vs,tenant,op,ttl=next(reader)
            if len(sequence)==100000:continue
            nscan+=1;length=int(ks);size=int(vs)
            if op not in ('get','gets') or size<=0:
                excluded[op+('-empty' if size<=0 else '')]+=1;continue
            if not 1<=length<=250 or not 1<=size<=2048:raise ValueError('unexpected object dimensions')
            v=(key,length,size)
            idx=variants.setdefault(v,len(variants));sequence.append(idx)
        if len(sequence)!=100000:raise ValueError('insufficient eligible reads')
        with (d/'catalog.tsv').open('x',newline='') as f:
            w=csv.writer(f,delimiter='\t',lineterminator='\n');w.writerow(['id','key','bytes'])
            used=set()
            for (_,length,size),idx in variants.items():
                s='k'+base36(idx).rjust(length-1,'0')
                if len(s)!=length or s in used:raise ValueError('wire-key collision')
                w.writerow([idx,s,size]);used.add(s)
        (d/'sequence.txt').write_text(''.join(str(i)+'\n' for i in sequence))
        report=dict(raw_start=(block-1)*200000,raw_consumed=nscan,qualifying=len(sequence),
                    excluded=dict(excluded),unique_original_keys=len({v[0] for v in variants}),
                    unique_variants=len(variants),catalog_payload_bytes=sum(v[2] for v in variants))
        sizes=[k[2] for k in variants]
        report['total_returned_payload_bytes']=sum(sizes[i] for i in sequence)
        for name in ('catalog.tsv','sequence.txt'):
            report[name+'_sha256']=hashlib.sha256((d/name).read_bytes()).hexdigest()
        (d/'selection.json').write_text(json.dumps(report,indent=2)+'\n')
    if next(reader,None) is not None:raise ValueError('extra source records')

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('source',type=Path);p.add_argument('new_dir',type=Path)
    a=p.parse_args();build(a.source,a.new_dir)
