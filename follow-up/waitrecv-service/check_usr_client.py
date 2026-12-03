"""Validate partial and coalesced ASCII responses and retained failure rows on loopback."""
import os
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import threading
import time

ROOT=Path(__file__).resolve().parent
PLAN=struct.Struct('<8sIIIIQ')
ROW=struct.Struct('<QIHHB7x')
RESULT=struct.Struct('<QQQB7x')

def run(binary, fault):
    with tempfile.TemporaryDirectory() as temp,socket.socket() as listener:
        p=Path(temp)
        listener.bind(('127.0.0.1',0));listener.listen()
        def serve():
            with listener.accept()[0] as s:
                b=b''
                for i in range(5):
                    key=f'k{i:019}'.encode()
                    command=b'get '+key+b'\r\n' if i!=1 else b'set '+key+b' 0 0 2\r\n01\r\n'
                    while len(b)<len(command):
                        chunk=s.recv(4096)
                        if not chunk:return
                        b+=chunk
                    assert b.startswith(command)
                    b=b[len(command):]
                    reply=b'VALUE '+key+b' 0 2\r\n'+f'{i:02x}'.encode()+b'\r\nEND\r\n' if i!=1 else b'STORED\r\n'
                    if fault and i==2:
                        s.sendall(b'END\r\n');return
                    s.sendall(reply[:3]);s.sendall(reply[3:])
        th=threading.Thread(target=serve,daemon=True);th.start()
        (p/'plan').write_bytes(PLAN.pack(b'MCUSR1',0,1,1,5,100_000_000)+b''.join(ROW.pack(i*100_000,i,0,i,int(i==1)) for i in range(5)))
        with subprocess.Popen([str(binary),'127.0.0.1',str(listener.getsockname()[1]),*[str(p/n) for n in ['plan','result','ready','start']]]) as proc:
            until=time.monotonic()+5
            while not (p/'ready').exists() and proc.poll() is None and time.monotonic()<until:time.sleep(.005)
            assert (p/'ready').is_file()
            start=time.clock_gettime_ns(time.CLOCK_MONOTONIC)+350_000_000
            (p/'part').write_text(str(start)+'\n');os.rename(p/'part',p/'start')
            rc=proc.wait(timeout=7)
        th.join(timeout=1)
        data=(p/'result').read_bytes()
        assert len(data)==16+5*32 and struct.unpack_from('<8sQ',data)==(b'MCRES1\0\0',start)
        rows=list(RESULT.iter_unpack(data[16:]))
        if fault:assert rc!=0 and any(v[3] for v in rows)
        else:
            assert rc==0 and all(start+i*100_000<=a<=b<=c and status==0 for i,(a,b,c,status) in enumerate(rows))

if __name__=='__main__':
    with tempfile.TemporaryDirectory() as temp:
        binary=Path(temp)/'usr'
        subprocess.run([os.environ.get('CC','cc'),'-O2','-std=c11','-Wall','-Wextra','-Werror',str(ROOT/'usr_client.c'),'-o',str(binary)],check=True)
        for bad in (False,True):run(binary,bad)
    print('loopback GET/SET framing, timing, and failure preservation passed')
