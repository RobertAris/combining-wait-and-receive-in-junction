"""Compare real socket behavior and poll widths for the opt-in sparse client."""
import ctypes
from pathlib import Path
import re
import subprocess
import tempfile

from check_fast_phase import library, trial

root=Path(__file__).resolve().parent
with tempfile.TemporaryDirectory() as temporary:
    tmp=Path(temporary)
    # Interpose only the call sites, including with glibc's fortified headers.
    source=(root/'phase_engine.c').read_text()
    source=re.sub(r'\bpoll\s*\(', 'observed_poll(', source)
    source=source.replace('#include <poll.h>','#include <poll.h>\nextern int observed_poll(struct pollfd *, nfds_t, int);')
    (tmp/'phase.c').write_text(source)
    (tmp/'witness.c').write_text("""
#include <poll.h>
static unsigned long calls[4], writes;
int observed_poll(struct pollfd *fds, nfds_t n, int ms) {
    if (n < 4) ++calls[n];
    for (nfds_t i = 0; i < n; ++i)
        if (fds[i].events & POLLOUT) ++writes;
    return poll(fds, n, ms);
}
unsigned long width(unsigned n) { return calls[n]; }
unsigned long write_interests(void) { return writes; }
""")
    for name,flags in [('original',[]),('scheduled',['-DWR_PHASE_SCHEDULED_POLL=1']),('sparse',['-DWR_PHASE_SPARSE_POLL=1'])]:
        shared=tmp/(name+'.so')
        subprocess.run(['cc','-std=c11','-O2','-Wall','-Wextra','-Werror','-fPIC','-shared',*flags,
                        '-I',str(root),str(tmp/'phase.c'),str(tmp/'witness.c'),'-o',str(shared)],check=True)
        probe=ctypes.CDLL(str(shared));fn=library(shared)
        for size in (64,4096):trial(fn,size)
        assert probe.width(3)>0
        if name=='sparse':
            assert probe.width(1)>0,'no poll of the actual outstanding subset'
            assert probe.write_interests()==0,'unblocked new sends went through a writable wait'
        else:
            assert probe.width(1)==0 and probe.write_interests()>0
        for fault in ('idle','extra','corrupt'):trial(fn,64,fault)
print('Three client treatments checked for real socket timing/order, fault handling, observed poll widths and immediate new sends.')
