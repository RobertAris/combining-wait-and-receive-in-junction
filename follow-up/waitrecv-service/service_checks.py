"""Exercise the two Memcached worker modes with real TCP streams inside the private VM."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import signal
import socket
import struct
import subprocess
import tempfile
import time
from pathlib import Path

def exercise(ip,port):
    def conn():
        s=socket.create_connection((ip,port),timeout=5);s.settimeout(10);return s
    checks=[]
    with conn() as s,s.makefile('rb') as f:
        for fragment in (b's',b'et apple 0 0 5\r',b'\nh',b'ell',b'o\r',b'\n'):
            s.sendall(fragment);time.sleep(.001)
        assert f.readline()==b'STORED\r\n'
        for fragment in (b'get ap',b'ple\r',b'\nget apple\r\n'):
            s.sendall(fragment)
        unit=b'VALUE apple 0 5\r\nhello\r\nEND\r\n'
        assert f.read(2*len(unit))==unit*2
        checks+=['fragmented command and SET value','two pipelined GETs']
        val=b'0123456789abcdef'*6144
        s.sendall(f'set large 0 0 {len(val)}\r\n'.encode())
        for i in range(0,len(val),11711):s.sendall(val[i:i+11711])
        s.sendall(b'\r\n');assert f.readline()==b'STORED\r\n'
        s.sendall(b'get large\r\n'*20+b'get apple\r\n');time.sleep(.03)
        for _ in range(20):
            assert f.readline()==f'VALUE large 0 {len(val)}\r\n'.encode()
            assert f.read(len(val))==val and f.read(7)==b'\r\nEND\r\n'
        assert f.read(len(unit))==unit
        checks+=['96KiB staged SET followed by GET','twenty large responses and small trailing GET']
    def traffic(i):
        with conn() as s,s.makefile('rb') as f:
            s.sendall(b'get apple\r\n'*8)
            assert f.read(8*len(unit))==unit*8
    with ThreadPoolExecutor(max_workers=24) as pool:list(pool.map(traffic,range(144)))
    checks+=['verified commands across 144 short-lived connections']
    with conn() as s:
        s.sendall(b'get apple\r\n');s.shutdown(socket.SHUT_WR)
        with s.makefile('rb') as f:assert f.read(len(unit))==unit
    with conn() as s:
        s.sendall(b'get large\r\n'*4);s.setsockopt(socket.SOL_SOCKET,socket.SO_LINGER,struct.pack('ii',1,0))
    traffic(1);checks+=['GET followed by write half-close','new GET after another client resets']
    return checks

def main():
    p=argparse.ArgumentParser();p.add_argument('binary',type=Path);p.add_argument('--mode',choices=('stock','native'),required=True);p.add_argument('--ascii-listener',action='store_true');a=p.parse_args()
    with socket.socket() as s:s.bind(('127.0.0.1',0));port=s.getsockname()[1]
    env={**os.environ,'MEMCACHED_JUNCTION_WAIT_RECV':str(int(a.mode=='native'))}
    if a.mode=='native':env['MEMCACHED_JUNCTION_WAIT_RECV_TRACE']='2048'
    argv=[str(a.binary),'-u','nobody','-l',('proto[ascii]:127.0.0.1' if a.ascii_listener else '127.0.0.1'),'-p',str(port),'-U','0','-c','2048','-m','64','-t','1','-B','ascii','-W','-X']
    with tempfile.TemporaryFile() as l:
        proc=subprocess.Popen(argv,env=env,stdout=l,stderr=subprocess.STDOUT)
        try:
            until=time.monotonic()+15
            while proc.poll() is None and time.monotonic()<until:
                try:
                    with socket.create_connection(('127.0.0.1',port),timeout=.2):break
                except OSError:time.sleep(.03)
            checks=exercise('127.0.0.1',port)
            proc.send_signal(signal.SIGUSR1);rc=proc.wait(timeout=15)
            if rc!=0:raise ValueError(f'graceful shutdown exit {rc}')
        finally:
            if proc.poll() is None:proc.terminate()
            try:proc.wait(timeout=3)
            except subprocess.TimeoutExpired:proc.kill();proc.wait()
            l.seek(0);log=l.read().decode(errors='replace');print(log,flush=True)
    print(json.dumps(dict(mode=a.mode,binary_sha256=hashlib.sha256(a.binary.read_bytes()).hexdigest(),args=argv,
                          checks=checks,scope='VM functional validation',exit=rc)))
if __name__=='__main__':main()
