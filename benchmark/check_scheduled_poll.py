"""Check both client poll treatments with real socket pairs and count their poll widths."""
import ctypes
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time

from check_fast_phase import Row, Stats, library, trial

ROOT = Path(__file__).resolve().parent
CC = ["cc","-std=c11","-Wall","-Wextra","-Werror","-O2","-fPIC"]


def idle_during_phase(fn):
    pairs = [socket.socketpair() for _ in range(9)]
    for client,_ in pairs:
        client.setblocking(False)
    def peer():
        # Close an idle stream after the active stream really transmitted a frame.
        if pairs[0][1].recv(64):
            pairs[-1][1].close()
    worker=threading.Thread(target=peer,daemon=True)
    worker.start()
    count=3000
    fds=(ctypes.c_int*len(pairs))(*(c.fileno() for c,_ in pairs))
    rows=(Row*count)()
    stats=Stats()
    try:
        rc=fn(fds,len(pairs),1,64,1000,0,count,4_000_000_000,rows,ctypes.byref(stats))
        assert rc!=0 and stats.error_connection==len(pairs)-1 and stats.error_status==5
        # The mid-phase idle failure must surface while this 3-second schedule is active.
        assert stats.elapsed_ns<3_000_000_000 and not rows[count-1].release_ns
    finally:
        for client,peer_end in pairs:
            client.close();peer_end.close()
        worker.join(3)
        assert not worker.is_alive()


with tempfile.TemporaryDirectory() as temp:
    tmp=Path(temp)
    shim=tmp/"count.c"
    shim.write_text("""
#include <poll.h>
static unsigned long narrow, full;
int wr_counted_poll(struct pollfd *fds, nfds_t n, int ms) {
    if (n == 2) narrow++;
    if (n == 3) full++;
    return poll(fds,n,ms);
}
unsigned long narrow_calls(void) {return narrow;}
unsigned long full_calls(void) {return full;}
""")
    # Intercept the call site so glibc's fortified poll wrapper cannot bypass the counter.
    text=(ROOT/"phase_engine.c").read_text()
    call="poll(phase->pollfds,"
    assert text.count(call)==1
    instrumented=tmp/"phase-counted.c"
    instrumented.write_text(text.replace("#include <poll.h>", "#include <poll.h>\nextern int wr_counted_poll(struct pollfd *, nfds_t, int);")
                            .replace(call,"wr_counted_poll(phase->pollfds,"))
    for enabled in (False,True):
        obj=tmp/f"phase-{int(enabled)}.o"
        shared=tmp/f"phase-{int(enabled)}.so"
        flags=["-DWR_PHASE_SCHEDULED_POLL=1"] if enabled else []
        subprocess.run([*CC,*flags,"-I",str(ROOT),"-c",str(instrumented),"-o",str(obj)],check=True)
        subprocess.run([*CC,"-shared",str(shim),str(obj),"-o",str(shared)],check=True)
        fn=library(shared)
        lib=ctypes.CDLL(str(shared))
        for size in (64,4096):
            trial(fn,size)
        for issue in ("idle","extra","corrupt"):
            trial(fn,64,issue)
        assert lib.full_calls()>0
        assert (lib.narrow_calls()>0)==enabled,(enabled,lib.narrow_calls(),lib.full_calls())
        idle_during_phase(fn)
print("Both poll treatments passed the socket, ABI, timestamp and idle-fault checks; only the scheduled treatment used active-prefix polls.")
