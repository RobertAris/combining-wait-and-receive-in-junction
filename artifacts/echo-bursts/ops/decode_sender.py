"""Bind a shaped sender run to its source and recover per-second delivery and burst timing."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import random
import subprocess

import numpy as np

STUDY = Path(__file__).resolve().parents[1]
NS = 10**9
WIDTH = dict(spaced=1, one8=8, across8=8, across32=32)
DTYPE = np.dtype([(key,"<u8") for key in ("release","attempt","send","complete")]
                 +[(key,"<u4") for key in ("bytes","status")])

def read(path):
    return json.loads(path.read_bytes())

def sha(path):
    with path.open("rb") as src:
        return hashlib.file_digest(src,"sha256").hexdigest()

def bind(raw, expected, cpus):
    m=read(raw/"metadata.json")
    c=m["config"];h=m["hashes"]
    bundle=read(STUDY/"preflight/physical-build-bundle.json")["sender"]["files"]
    for field,n in (("library_sha256","shape.so"),("producer_sha256","client.py"),
                    ("fast_client_sha256","fast_client.py"),("echo_client_sha256","echo_client.py")):
        assert h[field]==bundle["sender/"+n]["sha256"],field
    for n in ("phase_engine.c","phase_engine.h"):
        assert h["engine_sources_sha256"][n]==h["library_build"][n]==bundle["sender/"+n]["sha256"]
    assert h["library_build"]==read(STUDY/"vm/build/sender-embedded.json")
    assert m["raw_rows"]["format"]=="<QQQQII" and m["raw_rows"]["clock"]=="CLOCK_MONOTONIC_RAW"
    for key in ("shape","rate","size","warmup","count"):
        assert c[key]==expected[key],key
    assert c["seed"]==expected["socket_seed"] and c["group_width"]==WIDTH[c["shape"]]
    assert (c["shards"],c["active"],c["registered"],c["prefault_arm"],c["flight_window"])==(8,64,256,"B",16)
    assert c["drain_ns"]==expected["drain_ns"] and c["cpus"]==cpus
    order=list(range(64));random.Random(c["seed"]).shuffle(order);assert m["logical_to_connection_index"]==order
    started=any(phase["epoch_ns"] is not None for phase in m["phases"])
    connections=m["connections"];assert len(connections)==256
    addresses=[(tuple(r["local_address"]),tuple(r["peer_address"])) for r in connections
               if r["local_address"] is not None and r["peer_address"] is not None]
    assert len(set(addresses))==len(addresses)
    if started: assert len(addresses)==256
    for i,conn in enumerate(connections):
        assert conn["connection_index"]==i and conn["logical_connection"]==(order.index(i) if i<64 else None)
        assert (conn["peer_address"] is None)==(conn["local_address"] is None)
        if conn["peer_address"] is not None:
            assert conn["peer_address"]==[c["host"],c["port"]]
    assert len(m["workers"])==8
    for s,worker in enumerate(m["workers"]):
        assert worker["shard_id"]==s and worker["requested_cpu"]==cpus[s] and worker["connection_indices"]==order[s::8]
        if started:
            assert worker["startup_placement"]==dict(affinity=[cpus[s]],cpu=cpus[s])
    return m

def phase_score(raw, meta, phase, oracle):
    c=meta["config"];shape=c["shape"];width=WIDTH[shape];rate=c["rate"]
    name=phase["name"];n=phase["count"];epoch=phase["epoch_ns"];cut=phase["grid_end_exclusive_ns"]
    assert name in ("measure","warmup") and n==c["count" if name=="measure" else "warmup"]
    assert phase["first_global_id"]==(c["warmup"] if name=="measure" else 0)
    if epoch is None:
        assert not meta["complete"] and cut is None and phase["deadline_ns"] is None
        assert len(phase["shards"])==8 and n%512==0
        for s,part in enumerate(phase["shards"]):
            path=raw/f"{name}-shard-{s}.bin"
            assert part["file"]==path.name and part["shard_id"]==s and part["row_count"]==n//8
            assert part["bytes"]==path.stat().st_size==40*n//8 and part["sha256"]==sha(path)
            with path.open("rb") as stream:
                for chunk in iter(lambda:stream.read(1<<20),b""):
                    assert chunk.count(0)==len(chunk), "unarmed sender phase contains activity"
        return {"started":False,"scheduled":n}
    assert cut==epoch+n*NS//rate and phase["deadline_ns"]==cut+(c["drain_ns"] if n else 0)
    assert phase["last_intended_ns"]==(epoch+(n-width)*NS//rate if n else None)
    assert len(phase["shards"])==8 and n%512==0
    if not n:return {"started":True,"scheduled":0}
    # A cumulative count at each strictly exclusive edge makes the last short second explicit.
    edges=np.array([min(epoch+i*NS,cut) for i in range(1,(cut-epoch+NS-1)//NS+1)],dtype=np.uint64)
    cumulative={key:np.zeros(len(edges),dtype=np.int64) for key in ("release","attempt","send","complete")}
    latest_attempt=np.zeros(n//width,dtype=np.uint64)
    group_attempts=np.zeros(n//width,dtype=np.int16)
    received=[]
    active_cpu=[];ring=[];codes=Counter()
    for s,r in enumerate(phase["shards"]):
        filename=f"{name}-shard-{s}.bin";path=raw/filename
        assert r["shard_id"]==s and r["file"]==filename and r["bytes"]==path.stat().st_size==40*n//8
        assert sha(path)==r["sha256"] and r["row_count"]==n//8
        prep=r["preparation"];cpu=c["cpus"][s]
        assert r["placement_before"]==r["placement_after"]==dict(affinity=[cpu],cpu=cpu)
        assert prep["shard"]==s and prep["cpu"]==cpu and prep["arm"]==1
        assert r["native_entry_ns"]<=prep["finished_ns"]<=prep["cleared_ns"]<epoch==prep["epoch_ns"]
        assert prep["frame_writes"] and prep["index_writes"]
        assert r["engine_stats"]["start_ns"]==epoch
        arr=np.memmap(path,DTYPE,mode="r")
        k=np.arange(len(arr),dtype=np.int64)
        i=64*(k//8)+8*s+k%8 if shape=="one8" else 8*k+s
        g=i//width
        mask=arr["attempt"]!=0
        np.maximum.at(latest_attempt,g[mask],arr["attempt"][mask])
        np.add.at(group_attempts,g[mask],1)
        for field,counts in cumulative.items():
            values=np.sort(arr[field][arr[field]!=0])
            counts+=np.searchsorted(values,edges,side="left")
        assert np.all(arr["status"]<=9)
        codes.update({int(k):int(v) for k,v in zip(*np.unique(arr["status"],return_counts=True))})
        received.append(np.array(arr["complete"][arr["status"]==1],copy=True))
        active_cpu.append(r["engine_stats"]["thread_cpu_ns"]);ring.append(r["engine_stats"]["high_water"])
    oracle_counts=json.loads(subprocess.check_output([oracle,raw,name,shape,str(n),str(rate),
        str(c["size"]),str(epoch),str(phase["deadline_ns"])]))
    for key,field in (("release","wall_releases"),("attempt","wall_first_attempts"),("send","wall_sends"),("complete","wall_replies")):
        assert int(cumulative[key][-1])==oracle_counts[field],(key,n)
    assert all(codes[k]==v for k,v in enumerate(oracle_counts["status_counts"]))
    valid=np.sort(np.concatenate(received))
    assert len(valid)==oracle_counts["validated"]
    # The next scheduled group starts at the independently calculated floor of the next slot.
    next_epoch=epoch+((np.arange(n//width,dtype=np.uint64)+1)*width*NS)//rate
    within=(group_attempts==width)&(latest_attempt<next_epoch)
    bins=[]
    for ix,edge in enumerate(edges):
        start=int(edges[ix-1]) if ix else epoch
        diffs={key:int(a[ix]-(a[ix-1] if ix else 0)) for key,a in cumulative.items()}
        bins.append(dict(start_ns=start,end_ns=int(edge),**diffs,
                         written_minus_replies=int(cumulative["send"][ix]-cumulative["complete"][ix])))
    result=dict(started=True,epoch_ns=epoch,cut_ns=cut,drain_end_ns=phase["deadline_ns"],
                first_attempt_groups_within_interval=int(np.count_nonzero(within)),groups=n//width,
                worker_thread_cpu_ns=active_cpu,max_queued_per_socket_by_shard=ring,seconds=bins,**oracle_counts)
    return result, valid

def audit(raw, expected, oracle, cpus):
    m=bind(raw,expected,cpus);phases=m["phases"];assert [p["name"] for p in phases]==["warmup","measure"]
    scores={};measured=np.empty(0,dtype=np.uint64)
    for p in phases:
        result=phase_score(raw,m,p,oracle)
        score,times=result if isinstance(result,tuple) else (result,np.empty(0,dtype=np.uint64))
        scores[p["name"]]=score
        if p["name"]=="measure":measured=times
    return dict(complete=m["complete"],control_complete=m["control_complete"],sender_errors=m["errors"],
                phases=scores,metadata_sha256=sha(raw/"metadata.json")), measured
