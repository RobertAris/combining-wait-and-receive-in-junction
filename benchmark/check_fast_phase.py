"""Exercise the native client phase ABI using real nonblocking stream socketpairs."""
import ctypes as c
import errno
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading

BASE = Path(__file__).parent
class Row(c.Structure):
    _fields_ = [('release_ns',c.c_uint64),('send_ns',c.c_uint64),('complete_ns',c.c_uint64),
                ('bytes_sent',c.c_uint32),('status',c.c_uint32)]
class Stats(c.Structure):
    _fields_ = [('start_ns',c.c_uint64),('elapsed_ns',c.c_uint64),('thread_cpu_ns',c.c_uint64),
                ('high_water',c.c_uint32),('error_connection',c.c_int32),
                ('error_status',c.c_int32),('system_errno',c.c_int32)]

def library(path):
    so=c.CDLL(str(path))
    fn=so.wr_run_phase
    fn.argtypes=[c.POINTER(c.c_int),c.c_uint32,c.c_uint32,c.c_uint32,c.c_uint32,
                 c.c_uint64,c.c_uint32,c.c_uint64,c.POINTER(Row),c.POINTER(Stats)]
    fn.restype=c.c_int
    return fn

def trial(fn,size,fault=None):
    pairs=[socket.socketpair() for _ in range(3)]
    first,count,rate=17,25,2701
    errors=[]
    def serve(sock,ids,flip):
        try:
            wanted=b''.join(i.to_bytes(8,'big')+bytes([i&255])*(size-8) for i in ids)
            done=0
            while done<len(wanted):
                chunk=sock.recv(min(len(wanted)-done, 37 if size==64 else 4093))
                if not chunk: return
                assert chunk==wanted[done:done+len(chunk)]
                if flip and fault=='corrupt' and not done:
                    chunk=bytes([chunk[0]^1])+chunk[1:]
                sock.sendall(chunk)
                done+=len(chunk)
        except (BrokenPipeError,ConnectionResetError): pass
        except OSError as exc:
            # Darwin can report ENOTCONN when the main thread closes a socket after a fault.
            if not fault or exc.errno!=errno.ENOTCONN:errors.append(str(exc))
        except BaseException as exc: errors.append(str(exc))
    threads=[]
    for i,(client,peer) in enumerate(pairs):
        client.setblocking(False)
        if i<2:
            t=threading.Thread(target=serve,args=(peer,list(range(first+i,first+count,2)),i==0),daemon=True)
            t.start();threads.append(t)
    if fault=='idle': pairs[2][1].close()
    if fault=='extra': pairs[2][1].sendall(b'x')
    try:
        fds=(c.c_int*3)(*[a.fileno() for a,_ in pairs])
        rows=(Row*count)()
        info=Stats()
        assert fn(fds,3,2,size,rate,first,0,500_000_000,rows,c.byref(info))==0
        assert fn(fds,3,4,size,rate,first,count,500_000_000,rows,c.byref(info))!=0
        rc=fn(fds,3,2,size,rate,first,count,750_000_000,rows,c.byref(info))
        if fault:
            assert rc!=0 and info.error_status in ({'idle':{5},'extra':{6},'corrupt':{4}}[fault]),(rc,info.error_status)
        else:
            assert rc==0 and info.start_ns>0 and info.elapsed_ns>0 and info.thread_cpu_ns>0
            assert 1<=info.high_water<=count and info.error_connection==-1
            for i,row in enumerate(rows):
                intended=info.start_ns+i*1_000_000_000//rate
                assert 0<intended<=row.release_ns<=row.send_ns<=row.complete_ns<=info.start_ns+info.elapsed_ns
                assert row.bytes_sent==size and row.status==1
    finally:
        for a,_ in pairs:a.close()
        for t in threads:t.join(2)
        for _,b in pairs:b.close()
    assert not errors,errors

if __name__=='__main__':
    with tempfile.TemporaryDirectory() as tmp:
        out=Path(tmp)/'phase.so'
        subprocess.run(['cc','-std=c11','-Wall','-Wextra','-Werror','-O2','-fPIC','-shared',
                        str(BASE/'phase_engine.c'),'-o',str(out)],check=True)
        fn=library(out)
        for size in (64,4096):
            trial(fn,size)
        for issue in ('idle','extra','corrupt'):
            trial(fn,64,issue)
    print('Compiled phase ABI: two frame sizes, independent global IDs, exact timing, idle EOF, surplus, corruption.')
