"""Bind decoded DWARF stacks to raw samples, executable mappings and physical leaf symbols."""
from collections import Counter, defaultdict
import itertools
import json
import mmap
from pathlib import Path
import re
import struct
import subprocess

from replay_case import REPO, STUDY, read, require

from profile_symbols import Elf, capture_metadata

PERIOD = 3000017
HEADER = re.compile(r'^\s*(\d+)/(\d+)\s+([A-Za-z.])\s+(\d+)\.(\d{9}):\s+(\d+)\s*$')
RULES = {
    'readiness': {
        'junction_run': {'PollSourceClear','PollSourceSet','junction::PollSource::Notify()',
            'junction::detail::EPollFile::Notify(junction::PollSource&)',
            'junction::detail::EPollFile::DeliverEvents(std::span<epoll_event, 18446744073709551615ul>)'},
        'libevent': {'evmap_io_active_','evmap_io_add_','evmap_io_del_'}},
    'TCP control': {'junction_run': {'tcp_conn_ack','tcp_parse_options','tcp_timer_update','tcp_tx_ack',
                                    'tcp_tx_ctl','tcp_tx_raw_rst','tcp_tx_release_mbuf'}},
    'scheduling': {'junction_run': {'schedule','kthread_park','thread_park_and_preempt_enable',
        'thread_park_and_unlock_np','thread_ready','thread_ready_head_locked','thread_ready_prepare',
        'jmp_thread_direct','__jmp_thread','__jmp_runtime','__jmp_thread_direct'}},
    'mutex primitives': {'guest-libc': {'pthread_mutex_lock','pthread_mutex_unlock','pthread_mutex_trylock'}},
    'cache lookup and LRU': {'memcached': {'MurmurHash3_x86_32','assoc_find','assoc_insert','assoc_delete',
        'lru_pull_tail','do_item_unlink_q','do_item_link_q','do_item_bump'}},
    'packet I/O': {'junction_run': {'mlx5_transmit_one','mlx5_rx_poll_locked','mlx5_qs_rx_poll_locked',
        'mlx5_refill_rxqueue','mlx5_rx_inl_completion','directpath_rx_completion','net_tx_eth','net_tx_ip'}},
    'byte copy': {'guest-libc': {'__memmove_avx_unaligned','__memmove_avx_unaligned_erms'}},
}
LABELS = {(obj,name):cat for cat, by_obj in RULES.items() for obj,names in by_obj.items() for name in names}
OBJECT_LABELS = {'junction_run', 'memcached', 'guest-libc', 'libevent'}

def short(path):
    if path.endswith('/native/install/lib/libc.so.6'):return 'guest-libc'
    if path.endswith('/libc.so.6'):return 'host-libc'
    if path.endswith('/cache/libevent-2.1.so.7'):return 'libevent'
    return Path(path).name or '[unknown]'

def prepare_elf(tmp, *, paths=None):
    if paths is None:
        data=REPO/'artifacts/cloudlab-2026-12-06'
        runtime=tmp/'junction_run'
        with runtime.open('wb') as target:
            subprocess.run(['zstd','-qdc',REPO/'artifacts/echo-saturation-330544/source-generations/corrected-binaries/native-junction_run.zst'],stdout=target,check=True)
        objects=data/'allocation-330544/binaries/objects'
        paths={'junction_run':runtime,'memcached':data/'staged-cache-corrected-330544/builds/722f46eff4123138-1/memcached',
               'guest-libc':objects/'a48a0cdf814a87b36a0862102f7c9f38d807c129069ddd6aa4081289f0254c81',
               'libevent':objects/'71c7a19af7f4784955e3a473a47225596906b7b0a43f89570168e01235c85375'}
    else:
        require(isinstance(paths, dict) and paths.keys() == OBJECT_LABELS,
                'expected local ELF paths for the four object labels')
        paths = {obj: Path(path) for obj, path in paths.items()}
        require(len(set(paths.values())) == len(OBJECT_LABELS), 'expected distinct local ELF paths')
    result={}
    for obj,path in paths.items():
        elf=Elf(path,set())
        for extra in ([],['-D']):
            nm=subprocess.run(['nm','-C','-S',*extra,str(path)],capture_output=True,text=True,check=True)
            for line in nm.stdout.splitlines():
                fields=line.split(maxsplit=3)
                if len(fields)!=4 or fields[2] not in ('t','T','w','W'):continue
                name=fields[3].split('@', 1)[0]
                if (obj,name) in LABELS:
                    start,size=int(fields[0],16),int(fields[1],16)
                    if size:elf.range_by_name[name].add((start,start+size))
        result[obj]=elf
    return result

def raw_samples(folder, pid):
    raw_path=folder/'runtime.data'
    ids, raw_maps=capture_metadata(raw_path,pid)
    with raw_path.open('rb') as f, mmap.mmap(f.fileno(),0,access=mmap.ACCESS_READ) as data:
        attr,attr_length,offset,length=struct.unpack_from('<QQQQ',data,24)
        fields=struct.unpack_from('<IIQQQQQ',data,attr)
        require(attr_length==152 and fields[:6]==(0,136,0,PERIOD,45359,20),'unexpected hardware sample attributes')
        flags=fields[6]
        # Linux perf_event_attr flags: user sampling, fixed period, monotonic
        # clock. Kernel-marked samples are retained as a separate count.
        require(not (flags & (1<<4 | 1<<10)) and flags & (1<<5) and flags & (1<<6),
                'user cycles or fixed sampling mode')
        require(flags & (1<<25) and struct.unpack_from('<i',data,attr+92)[0]==1,'monotonic clock')
        require(struct.unpack_from('<Q',data,attr+80)[0]==0xff0fff and
                struct.unpack_from('<I',data,attr+88)[0]==16384,'DWARF register mask or user stack size')
        records=Counter()
        samples={}
        end=offset+length
        while offset<end:
            kind,misc,n=struct.unpack_from('<IHH',data,offset)
            require(8<=n<=end-offset,'raw record size')
            records[kind]+=1
            if kind==9:
                ip,tgid,tid,stamp,addr,period=struct.unpack_from('<QIIQQQ',data,offset+8)
                mode={1:'K',2:'U'}[misc&7]
                require(tgid==tid==pid and period==PERIOD,'selected process or event period changed')
                key=(stamp,mode)
                require(key not in samples,'duplicate raw sample timestamp')
                samples[key]=ip
            offset+=n
    return records,samples,ids,raw_maps

def analyze(folder, cpu, elfs, normalized, *, expected=None):
    if expected is None:
        base='/users/jahnke/junction-331446/server/'
        expected={base+'cache/junction_run':'junction_run',base+'cache/memcached':'memcached',
                  base+'native/install/lib/libc.so.6':'guest-libc',base+'cache/libevent-2.1.so.7':'libevent'}
    else:
        require(isinstance(expected, dict) and len(expected) == len(OBJECT_LABELS) and
                set(expected.values()) == OBJECT_LABELS,
                'expected one deployed ELF path per object label')
        require(all(isinstance(path, str) and path.startswith('/') for path in expected),
                'expected absolute deployed ELF paths')
    pid=read(folder/'processes.json')['foreground']['pid']
    lo=cpu['server_begin_ns'][1]; hi=cpu['server_end_ns'][0]
    records,samples,ids,raw_maps=raw_samples(folder,pid)
    objects=read(folder/'profile.objects.json')
    require(set(expected.values())==set(elfs),'profile attribution object set')
    require(set(expected)<=objects.keys(),'missing mapped ELF identity receipt')
    require(all(records[n]==0 for n in (2,5,6,13)),'lost or throttled hardware profile')
    verified=set()
    executable=[]
    for line in (folder/'profile.maps').read_text().splitlines():
        area,perms,offset,dev,inode,*path=line.split(maxsplit=5)
        if 'x' not in perms:continue
        path=path[0] if path else '[unknown]'
        a,b=(int(x,16) for x in area.split('-'))
        off=int(offset,16)
        if path in objects:
            require((dev,int(inode))==(objects[path]['device'],objects[path]['inode']),'mapped inode mismatch')
        if short(path) in elfs:
            require(path in expected and expected[path]==short(path),'ambiguous classified ELF path')
            elf=elfs[expected[path]]
            receipt=objects[path]
            require(elf.sha==receipt['sha256'] and receipt['build_ids']==[elf.build_id] and
                    ids.get(path)==elf.build_id and (a,b,off) in raw_maps.get(path,()),
                    'ELF identity or raw executable range')
            verified.add(path)
        executable.append((a,b,off,path))
    require(verified==set(expected),'missing classified executable mapping')
    def mapping(pc):
        return next((r for r in executable if r[0]<=pc<r[1]),None)
    modes=Counter();physical=Counter();categories=Counter();callers=Counter();objects_seen=Counter()
    gap=Counter();leaf_nodso=0
    with (folder/'stacks.txt').open() as source, normalized.open('w') as output:
        for present,lines in itertools.groupby(source,key=lambda line:bool(line.strip())):
            if not present:continue
            header=next(lines)
            match=HEADER.fullmatch(header)
            require(bool(match),'unexpected decoded header '+header[:90])
            tgid,tid,mode,sec,frac,period=match.groups()
            stamp=int(sec)*10**9+int(frac)
            require(int(tgid)==int(tid)==pid and int(period)==PERIOD,'decoded identity')
            ip=samples.pop((stamp,mode))
            if not lo<stamp<hi:continue
            frames=[]
            for line in lines:
                address,site=line.strip().split(maxsplit=1)
                sym,dso=site.removesuffix(')').rsplit(' (',1)
                frames.append((int(address,16),sym,dso))
            require(frames and frames[0][0]==ip,'raw/displayed top PC')
            output.write(header)
            modes[mode]+=1
            for pc, group in itertools.groupby(frames,key=lambda frame:frame[0]):
                parts=list(group)
                for addr,sym,dso in parts:
                    label=dso if dso=='inlined' else short(dso)
                    output.write(f' {addr:x} {sym} ({label})\n')
                if parts[-1][2]=='inlined':
                    region=mapping(pc)
                    label=short(region[3]) if region else '[unknown]'
                    # perf can print only inline names at a verified PC. Mark its
                    # physical frame unresolved, retaining the DSO from the map.
                    output.write(f' {pc:x} [unknown] ({label})\n')
            output.write('\n')
            if mode!='U':continue
            region=mapping(ip)
            require(region is not None,'unmapped sampled user IP')
            obj=short(region[3]);objects_seen[obj]+=1
            first=next((x for x in frames if x[0]==ip and x[2]!='inlined'),None)
            cat='other or unresolved'
            if first:
                require(first[2] == region[3] or first[2] in ('[unknown]','//anon'),'reported DSO differs from map')
                name=first[1].split('@', 1)[0]
                physical[obj+'!'+name]+=1
                candidate=LABELS.get((obj,name))
                if candidate and elfs[obj].matches(name,ip-region[0]+region[2]):cat=candidate
                if name=='pthread_mutex_lock' and obj=='guest-libc':
                    caller=next((f for f in frames if f[0]!=ip),None)
                    if caller:callers[short(caller[2])+'!'+caller[1]]+=1
            else:leaf_nodso+=1
            categories[cat]+=1
            if frames[-1][1]=='[unknown]':gap['unknown_root']+=1
    require(not samples,'missing decoded raw samples')
    return dict(pid=pid,lo_ns=lo,hi_ns=hi,event_period=PERIOD,raw_record_counts=dict(records),
                lost_or_throttle_records=sum(records[n] for n in (2,5,6,13)),window_modes=dict(modes),
                physical_leaf_counts=dict(physical),categories=dict(categories),objects=dict(objects_seen),
                mutex_lock_callers=dict(callers),unknown_root=gap['unknown_root'],inline_only_leaf_pc=leaf_nodso)
