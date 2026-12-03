"""Read an owned iokernel's 256-bit application allocation from its read-only info segment."""
import ctypes
import hashlib
import json
import os
import sys
from pathlib import Path

KEY = 0x696e666f
SIZE = 4096


def check(condition, message):
    if not condition:
        raise ValueError(message)


def identify(pid):
    process = Path('/proc') / str(pid)
    fields = (process / 'stat').read_text().rsplit(')', 1)[1].split()
    argv = (process / 'cmdline').read_bytes().rstrip(b'\0').decode().split('\0')
    environment = [item.decode() for item in (process / 'environ').read_bytes().split(b'\0')
                   if item.startswith(b'CALADAN_SHARE_CONTROL=')]
    threads = {}
    for task in (process / 'task').iterdir():
        stat = (task / 'stat').read_text().rsplit(')', 1)[1].split()
        threads[task.name] = dict(start_ticks=int(stat[19]), affinity=sorted(os.sched_getaffinity(int(task.name))),
                                  policy=os.sched_getscheduler(int(task.name)))
    with (process / 'exe').open('rb') as fp:
        digest = hashlib.file_digest(fp, 'sha256').hexdigest()
    return dict(boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip(), pid=pid, start_ticks=int(fields[19]),
                exe=os.readlink(process / 'exe'), sha256=digest, argv=argv, option=environment, threads=threads,
                ipc=os.readlink(process / 'ns/ipc'))


def allocation(pid, mode, expected):
    first = identify(pid)
    check(first['ipc'] == os.readlink('/proc/self/ns/ipc'), 'different IPC namespace')
    prefix = Path('/sys/devices/system/cpu')
    topology = {}
    for cpu in (2, 18, 3, 19, 4, 20):
        root = prefix / f'cpu{cpu}'
        check((root / 'online').read_text().strip() == '1', 'allocation CPU offline')
        topology[str(cpu)] = {key:(root/'topology'/key).read_text().strip()
                              for key in ('physical_package_id','core_id','thread_siblings_list')}
    def segment():
        header, *body = Path('/proc/sysvipc/shm').read_text().splitlines()
        rows = [dict(zip(header.split(), line.split(), strict=True)) for line in body]
        row, = [r for r in rows if int(r['key']) == KEY]
        check(int(row['cpid']) == pid and int(row['size']) == SIZE and int(row['perms'],8) == 0o744
              and int(row['uid']) == int(row['cuid']) == 0, 'unexpected shared-memory owner or mode')
        return {k:row[k] for k in ('shmid','key','size','cpid','uid','cuid','perms','ctime')}
    owner = segment()
    libc = ctypes.CDLL(None, use_errno=True)
    libc.shmget.argtypes = [ctypes.c_int, ctypes.c_size_t, ctypes.c_int]
    libc.shmat.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    libc.shmat.restype = ctypes.c_void_p
    libc.shmdt.argtypes = [ctypes.c_void_p]
    shmid = libc.shmget(KEY, SIZE, 0)
    check(shmid >= 0 and shmid == int(owner['shmid']), 'unexpected allocation segment')
    address = libc.shmat(shmid, None, 0o10000)
    if address in (None, ctypes.c_void_p(-1).value):
        raise OSError(ctypes.get_errno(), 'read-only shmat')
    try:
        mask = ctypes.string_at(address, 32)
    finally:
        check(libc.shmdt(address) == 0, 'shmdt failed')
    check(owner == segment() and first == identify(pid), 'scheduler changed while reading application mask')
    receipt = dict(mode=mode, scheduler=first, topology=topology, segment=owner, mask_le=mask.hex())
    validate(receipt, expected)
    return receipt


def validate(receipt, expected):
    mode = receipt['mode']
    check(mode in ('shared','smt'), 'unexpected mode')
    shared = mode == 'shared'
    sched = receipt['scheduler']
    for key in ('boot','pid','start_ticks','argv','sha256'):
        check(sched[key] == expected[key], 'scheduler mismatch at '+key)
    check(sched['exe'] == expected['argv'][0] and sched['option'] == (['CALADAN_SHARE_CONTROL=1'] if shared else []),
          'scheduler image or opt-in')
    threads = sched['threads']
    check(len(threads) >= 2 and str(sched['pid']) in threads, 'incomplete scheduler thread set')
    for tid, thread in threads.items():
        check(thread['affinity'] == ([3] if shared or tid == str(sched['pid']) else [2]) and
              thread['policy'] == 0 and thread['start_ticks'] > 0, 'poller or control placement')
    sets = []
    for cpu in (2,3,4):
        first, second = (receipt['topology'][str(i)] for i in (cpu,cpu+16))
        check(first == second and first['thread_siblings_list'] == f'{cpu},{cpu+16}', 'SMT topology')
        sets.append((first['physical_package_id'],first['core_id']))
    check(len(set(sets)) == 3, 'physical budget differs')
    mask = bytes.fromhex(receipt['mask_le'])
    check(len(mask) == 32 and int.from_bytes(mask,'little') == (0x14 if shared else 0x40010),
          'actual runtime allocation differs')
    seg = receipt['segment']
    check(int(seg['key']) == KEY and int(seg['size']) == SIZE and int(seg['cpid']) == sched['pid'] and
          int(seg['uid']) == int(seg['cuid']) == 0 and int(seg['perms'],8) == 0o744, 'segment binding')


if __name__ == '__main__':
    mode, payload = sys.argv[1:]
    expected = json.loads(payload)
    print(json.dumps(allocation(expected['pid'], mode, expected)))
