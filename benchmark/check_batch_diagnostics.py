"""Exercise the diagnostic wrappers with deterministic native and epoll return values."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

source = r'''
#include <stdint.h>
#include <inttypes.h>
#include <stddef.h>
#include <sys/types.h>
#include <errno.h>
#include <stdlib.h>
#include <stdio.h>
#include <unistd.h>
#include <assert.h>
enum { MSG_DONTWAIT = 32, JUNCTION_WAIT_RECV_MAX_RESULTS = 8 };
struct epoll_event { int unused; };
struct junction_wait_recv_result { uint64_t user_data; int64_t result; };
static long outcome;
static int error_code, calls;
static int epoll_wait(int fd, struct epoll_event *e, int max, int timeout) {
    assert(fd==1 && e && max==8 && timeout==-1); ++calls; errno=error_code; return (int)outcome;
}
static ssize_t recv(int fd, void *p, size_t n, int flags) {
    assert(fd==2 && p && n==64 && (flags==0 || flags==32)); ++calls; errno=error_code; return outcome;
}
static long junction_wait_recv(int fd, struct junction_wait_recv_result *r, size_t n, int64_t t) {
    assert(fd==3 && r && n==8 && t==-1); ++calls; return outcome;
}
#include "batch_diagnostics.h"
int main(void) {
    struct epoll_event events[8];
    struct junction_wait_recv_result records[8] = {{0, 17}, {0, 0}, {0, -104}};
    char buf[64];
    outcome=-1; error_code=EINTR; assert(epoll_wait(1,events,8,-1)==-1 && errno==EINTR);
    outcome=2; assert(epoll_wait(1,events,8,-1)==2);
    outcome=64; assert(recv(2,buf,64,0)==64);
    outcome=6; assert(recv(2,buf,64,MSG_DONTWAIT)==6);
    outcome=-1; error_code=EAGAIN; assert(recv(2,buf,64,MSG_DONTWAIT)==-1 && errno==EAGAIN);
    error_code=EINTR; assert(recv(2,buf,64,MSG_DONTWAIT)==-1 && errno==EINTR);
    error_code=EINVAL; assert(recv(2,buf,64,MSG_DONTWAIT)==-1 && errno==EINVAL);
    outcome=0; assert(recv(2,buf,64,MSG_DONTWAIT)==0);
    outcome=-EINTR; assert(junction_wait_recv(3,records,8,-1)==-EINTR);
    outcome=-EINVAL; assert(junction_wait_recv(3,records,8,-1)==-EINVAL);
    outcome=0; assert(junction_wait_recv(3,records,8,-1)==0);
    outcome=3; assert(junction_wait_recv(3,records,8,-1)==3);
    assert(calls==12);
    assert(batch_diagnostics_report());
}
'''
with tempfile.TemporaryDirectory() as tmp:
    work = Path(tmp)
    c = work / 'fixture.c'
    c.write_text(source)
    program = work / 'fixture'
    subprocess.run([os.environ.get('CC','cc'), '-Wall','-Wextra','-Werror','-std=c11',
                    '-I',str(Path(__file__).resolve().parent),str(c),'-o',str(program)],check=True)
    result = subprocess.run([program],capture_output=True,text=True,check=True)
    assert result.stdout == ''
    line, = result.stderr.splitlines()
    assert line.startswith('BATCH_ACTIVITY ')
    data = json.loads(line.removeprefix('BATCH_ACTIVITY '))
    assert data['scope']=='whole_echo_loop'
    for key, value in dict(wait_calls=6,wait_eintr=2,wait_other_errors=1,explicit_recv_calls=5,
                           explicit_recv_eagain=1,explicit_recv_eintr=1,data_records=2,
                           zero_records=2,error_records=2,bytes=23).items():
        assert data[key]==value,(key,data)
    assert data['return_hist']==[1,0,1,1,0,0,0,0,0]
print('Diagnostic wrappers forwarded all calls, returned native and POSIX errors, counted both batch shapes and excluded control reads.')
