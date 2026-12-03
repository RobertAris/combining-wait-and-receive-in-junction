"""Seed one private Memcached instance with deterministic, verified catalog values."""
import argparse
import csv
import hashlib
import json
import socket
import time
from pathlib import Path

def preload(port,path,digest):
    if port!=44395 or hashlib.sha256(path.read_bytes()).hexdigest()!=digest:
        raise ValueError('unexpected dataset or service port')
    data=path.read_text('ascii').splitlines()
    rows=list(csv.DictReader(data,delimiter='\t'))
    if not 1<=len(rows)<=100000:raise ValueError('catalog size')
    deadline=time.monotonic()+100
    with socket.create_connection(('10.10.1.1',port),3) as con:
        con.settimeout(3);con.setsockopt(socket.IPPROTO_TCP,socket.TCP_NODELAY,1)
        for start in range(0,len(rows),64):
            chunk=rows[start:start+64];frames=bytearray()
            if time.monotonic()>deadline:raise TimeoutError('preload deadline')
            for i,row in enumerate(chunk,start):
                key=row['key'].encode('ascii');n=int(row['bytes'])
                if int(row['id'])!=i or not key.isalnum() or not 1<=len(key)<=250 or not 1<=n<=2048:
                    raise ValueError('catalog row')
                tile=bytes(33+(i*17+j*13)%90 for j in range(90))
                value=(tile*((n+89)//90))[:n]
                frames.extend(b'set '+key+b' 0 0 '+str(n).encode()+b'\r\n'+value+b'\r\n')
            con.sendall(frames)
            expected=b'STORED\r\n'*len(chunk);replies=bytearray()
            while len(replies)<len(expected):
                part=con.recv(len(expected)-len(replies))
                if not part:raise EOFError('server ended the preload connection')
                replies.extend(part)
            if replies!=expected:raise ValueError('server rejected a preloaded object')
    print(json.dumps(dict(stored=len(rows),catalog_sha256=digest)))
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('port',type=int);p.add_argument('catalog',type=Path);p.add_argument('digest');a=p.parse_args();preload(a.port,a.catalog,a.digest)
