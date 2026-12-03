"""A quiescent registered stream receives an extra frame between full health checks."""
import ctypes as c
from pathlib import Path
import re
import socket
import subprocess
import tempfile
from check_fast_phase import Row,Stats,library

root=Path(__file__).resolve().parent
with tempfile.TemporaryDirectory() as directory:
    d=Path(directory)
    txt=re.sub(r'\bpoll\s*\(', 'observed_poll(', (root/'phase_engine.c').read_text())
    txt=txt.replace('#include <poll.h>','#include <poll.h>\nextern int observed_poll(struct pollfd *, nfds_t, int);')
    hook="if (!wait_sparse(phase, compact, (nfds_t)width, wake_ns, &ready))\n                return false;"
    assert txt.count(hook)==1
    txt=txt.replace(hook,hook+"\n            if (ready==0 && phase->active==1 && phase->next_arrival==1 && phase->connections[0].sent==1) pending_reply();")
    txt=txt.replace("#include <poll.h>","#include <poll.h>\nextern void pending_reply(void);")
    (d/'phase.c').write_text(txt)
    (d/'witness.c').write_text("""
#include <poll.h>
#include <unistd.h>
#include <string.h>
static int peer = -1, pending = -1;
void inject_pending(int fd) { pending=fd; }
void pending_reply(void) {
    unsigned char frames[128]={0};
    if (pending < 0) return;
    frames[71]=1; memset(frames+72,1,56);
    if (write(pending,frames,sizeof(frames)) != sizeof(frames)) _exit(57);
    pending=-1;
}
void inject_after_scan(int fd) { peer = fd; }
int observed_poll(struct pollfd *fds,nfds_t n,int ms) {
    int ready = poll(fds,n,ms);
    if (n == 3 && peer >= 0 && ready >= 0) {
        unsigned char frame[64];
        memset(frame,0,8); frame[7]=1; memset(frame+8,1,56);
        if (write(peer,frame,sizeof(frame)) != sizeof(frame)) _exit(56);
        peer=-1;
    }
    return ready;
}
""")
    so=d/'phase.so'
    subprocess.run(['cc','-std=c11','-Wall','-Wextra','-Werror','-O2','-fPIC','-shared','-DWR_PHASE_SPARSE_POLL=1',
                    '-I',str(root),str(d/'phase.c'),str(d/'witness.c'),'-o',str(so)],check=True)
    lib=c.CDLL(str(so));fn=library(so)
    for i in range(16):
        pairs=[socket.socketpair() for _ in range(3)]
        try:
            for client,_ in pairs:client.setblocking(False)
            active=2 if i<8 else 1
            target=active-1
            if active==2:lib.inject_after_scan(pairs[target][1].fileno())
            else:lib.inject_pending(pairs[target][1].fileno())
            fds=(c.c_int*3)(*(client.fileno() for client,_ in pairs))
            rows=(Row*2)();stats=Stats()
            rc=fn(fds,3,active,64,1000,0,2,500_000_000,rows,c.byref(stats))
            assert rc!=0 and stats.error_status==6 and stats.error_connection==target and rows[1].bytes_sent==0,(rc,stats.error_status,stats.error_connection,rows[1].bytes_sent)
        finally:
            for client,peer in pairs:client.close();peer.close()
print('Sixteen socketpair trials rejected unsolicited frames before writing the second request, on quiescent or already active connections.')
