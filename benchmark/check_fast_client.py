"""Test the Python CLI, raw schema and barriers independently of the C hot loop."""
import csv
import json
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
from unittest.mock import patch

import echo_client
import fast_client

STUB=r"""
#include "phase_engine.h"
int wr_run_phase(const int *fds, uint32_t reg, uint32_t active, uint32_t size,
                 uint32_t rate, uint64_t first, uint32_t n, uint64_t drain,
                 struct wr_row *rows, struct wr_phase_stats *stats) {
  (void)fds; (void)reg; (void)active; (void)drain;
  stats->start_ns = 1000000000ULL + first*2000000000ULL;
  stats->high_water=n?1:0; stats->thread_cpu_ns=n*7; stats->error_connection=-1;
  for (uint32_t i=0;i<n;i++) {
    uint64_t t=stats->start_ns+(uint64_t)i*1000000000ULL/rate;
    rows[i]=(struct wr_row){t+3,t+5,t+10,size,WR_OK};
  }
  stats->elapsed_ns=n?20+(uint64_t)(n-1)*1000000000ULL/rate:0;
  return 0;
}
"""

def exercise(out,lib,good):
    pairs=[socket.socketpair() for _ in range(3)]
    errors=[]
    def peer():
        try:
            for _,sock in pairs:
                sock.settimeout(3)
                assert sock.recv(1)==b'H'
            pairs[0][1].sendall(b'R')
            for _,sock in pairs:
                assert sock.recv(1)==b'Q'
            for index,(_,sock) in enumerate(pairs):
                sock.sendall(b'X' if not good and index==2 else b'K')
                sock.close()
        except Exception as e:
            errors.append(str(e))
    t=threading.Thread(target=peer,daemon=True)
    t.start()
    endpoints=iter(pairs)
    def connect(_addr,_deadline,stack):
        sock,_=next(endpoints)
        return stack.enter_context(sock)
    args=['--host','127.0.0.1','--port','1','--registered','3','--active','2','--size','64',
          '--rate','137','--warmup','2','--count','5','--drain-seconds','1','--output',str(out),
          '--library',str(lib)]
    try:
        with patch.object(echo_client,'_connect',connect):
            rc=fast_client.main(args)
        t.join(3)
        assert not errors and not t.is_alive(),errors
        d=json.loads((out/'summary.json').read_text())
        assert d['complete'] is good and (rc==0) is good
        assert d['config']['generator']=='c-poll-v1' and d['config']['pacing']=='spin'
        assert d['phases']['measure']['validated']==5 and d['phases']['measure']['latency_p99_ns']==10
        if not good:assert d['errors']
        with (out/'requests.csv').open() as source:
            records=csv.DictReader(source)
            assert set(records.fieldnames)==set(echo_client.REQUEST_FIELDS)
            rows=list(records)
        assert [int(r['index']) for r in rows]==list(range(7))
        assert [int(r['connection']) for r in rows]==[0,1,0,1,0,1,0]
        for group,n in [(rows[:2],2),(rows[2:],5)]:
            origin=int(group[0]['intended_ns'])
            for i,r in enumerate(group):
                assert int(r['intended_ns'])==origin+i*10**9//137
                assert int(r['complete_ns'])-int(r['intended_ns'])==10 and int(r['bytes_sent'])==64 and r['status']=='ok'
    finally:
        for a,b in pairs:a.close();b.close()

if __name__=='__main__':
    with tempfile.TemporaryDirectory() as path:
        temp=Path(path)
        src=temp/'stub.c';src.write_text(STUB)
        lib=temp/'stub.so'
        subprocess.run(['cc','-std=c11','-Wall','-Wextra','-Werror','-shared','-fPIC',
                        '-I',str(Path(__file__).resolve().parent),str(src),'-o',str(lib)],check=True)
        exercise(temp/'good',lib,True)
        exercise(temp/'bad',lib,False)
    print('Bound CLI, integer arrival grid, phase reset, raw timestamps, valid and invalid all-fd teardown passed.')
