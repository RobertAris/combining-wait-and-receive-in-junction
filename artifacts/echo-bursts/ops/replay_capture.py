"""Reconcile one sealed physical echo or reference trial with its frozen assignment."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile

from decode_sender import STUDY, audit, read, sha
from qualification import eligibility
from order_proof import validate as validate_order

allocation=read(STUDY/"early-native-arrivals/linux-return.json")
BOOT={role:allocation[role]["boot"] for role in ("server","client")}
RUNTIME={"original":"757db96e5f978ca1cc10a082f869988ee7e24071b46b61730c4ba1223f975137",
         "fused":"06ce44ff2ba8bbd0102e1cab5d90659db2a4f0d14a10fec42254fc86eea9c36c"}
ROLE_NAMES={"server":"server.tar.zst","client":"client.tar.zst"}

def same(condition,problem):
    if not condition:
        raise ValueError(problem)

def unpack(path,target,names):
    seen=set()
    with subprocess.Popen(["zstd","-qdc",path],stdout=subprocess.PIPE) as proc:
        try:
            with tarfile.open(fileobj=proc.stdout,mode="r|") as tar:
                for member in tar:
                    name=member.name.removeprefix("./")
                    if name not in names:continue
                    same(name not in seen and member.isfile(),"Nonregular or repeated "+name)
                    dest=target/name;dest.parent.mkdir(parents=True,exist_ok=True)
                    with tar.extractfile(member) as src,dest.open("xb") as out:
                        shutil.copyfileobj(src,out,1<<20)
                    seen.add(name)
            while proc.stdout.read(1<<20):pass
        finally:
            proc.stdout.close()
        same(proc.wait()==0,"Archive decompression failed")
    return seen

def assignment(case,filename):
    args=read(case/"arguments.json");row=args["assignment"]
    rows=read(filename)
    if not isinstance(rows,list):
        if "assignments" in rows:
            same(rows.get("runnable") or row["phase"] not in ("held","diagnostic"),
                 "Cannot accept a symbolic held assignment")
            rows=[item for sequence in rows["assignments"].values() for item in sequence]
        else:rows=[rows]
    scheduled=row.get("scheduled_case",row["case"])
    options=[r for r in rows if r["case"]==scheduled]
    same(len(options)==1,"No unique signed assignment for "+case.name)
    expected=options[0]
    same(all(row[k]==v for k,v in expected.items() if k!="case"),"case is inconsistent with signed assignment")
    if case.name!=scheduled:
        suffix=case.name.removeprefix(scheduled+"-try")
        same(suffix.isdigit() and int(suffix)>=2,"unbound retry identity")
    same(case.name==row["case"],"physical acquisition label differs")
    same(row.get("assignment_sha256")==sha(filename),"unbound assignment-file hash")
    same(args["id"]==case.name and args["boots"]==BOOT,"capture boot or identity")
    return args,row

def service(case,directory,args,row,stage,measure):
    host=read(directory/"observer/host.json")
    logs=(directory/"observer/server.log").read_text()
    reports=[json.loads(line) for line in logs.splitlines() if line.startswith('{"mode"')]
    occupancy=[json.loads(line.split(" ",1)[1]) for line in logs.splitlines() if line.startswith("ECHO_OCCUPANCY ")]
    witness=read(case/"live-identity.json");procs=read(directory/"observer/processes.json")
    arm=row["arm"]
    expected_mode="native" if arm=="fused" else arm
    runtime=RUNTIME["fused" if arm=="fused" else "original"]
    assert witness["executable"]["sha256"]==runtime
    assert args["server_argv"][args["server_argv"].index("--")+1:]==witness["argv"]
    same(witness["pid"]==procs["runtime"]["pid"] and witness["start_ticks"]==procs["runtime"]["starttime"]
         and host["runtime_pid"]==witness["pid"],"runtime identity")
    same(host["network_pid"]==args["scheduler"]==procs["iokernel"]["pid"],"scheduler identity")
    stage_server=stage["remote_sha256"]["server"]
    diagnostic=row["phase"]=="diagnostic"
    guest=stage_server["echo-shapes/echo-server-count" if diagnostic else "echo-shapes/echo-server"]
    assert witness["expected"]["guest"]["sha256"]==guest and all(witness["guest_executable_mappings"][k] for k in ("guest","interpreter","libc"))
    assert witness["expected"]["interpreter"]["sha256"]=="f5c91b8b540d32d0993e9a439d75ff048198eea2c5d093d4b8e66a6f88b19744"
    assert witness["expected"]["libc"]["sha256"]=="a48a0cdf814a87b36a0862102f7c9f38d807c129069ddd6aa4081289f0254c81"
    record=dict(loop_cpu_ns=None,denominator=None,runtime_marker_ns=host.get("runtime_cpu_ns"),
                iokernel_process_marker_ns=host.get("iokernel_cpu_ns"),host_tick_hz=host["clock_ticks_per_second"],
                marker_observations=host.get("markers",[]),observer_complete=host["complete"],observer_errors=host["errors"])
    if host["complete"]:
        markers=[entry["line"] for entry in host["markers"]]
        same(markers==[f"LISTENING {args['port']}","MEASURE_START","MEASURE_END"] and not host["errors"],
             "complete observer has invalid markers")
    if not reports:
        same(not occupancy,"diagnostic without a final guest count")
        return record,None
    report,=reports
    same(report["size"]==row["size"] and report["registered"]==256 and report["mode"]==expected_mode,
         "guest configuration")
    same(report["warmup_completed"]==row["warmup"] and report["measured_completed"]==row["count"],
         "guest frame population")
    if report["measured_completed"]==measure.get("validated") and report["errors"]==0 and host["complete"]:
        delta=report["cpu_end_ns"]-report["cpu_start_ns"]
        same(delta>0,"invalid event-loop clock")
        record.update(loop_cpu_ns=delta,denominator=report["measured_completed"])
    if diagnostic:
        diag,=occupancy
        hist=diag["hist"]
        same(diag["scope"]=="measure" and diag["bytes"]==row["count"]*row["size"],"diagnostic byte population")
        same(len(hist)==9 and all(type(v)is int and v>=0 for v in hist),"diagnostic bin")
        distinct=sum(i*v for i,v in enumerate(hist))
        same(distinct==diag["positive_records"] and sum(hist[1:])>0,"duplicate positive registration or empty histogram")
        return record,dict(**diag,positive_waits=sum(hist[1:]),multi_fraction=sum(hist[2:])/sum(hist[1:]),
                           full_fraction=hist[8]/sum(hist[1:]),mean_distinct_sockets=distinct/sum(hist[1:]))
    same(not occupancy,"production used instrumented guest")
    return record,None

def accepted_tuples(path,client_metadata,cpus):
    witness=read(path)
    assert (witness["schema_version"],witness["clock"],witness["group_size"],
            witness["total_registered"],witness["expected_active"])==(1,"CLOCK_MONOTONIC",4,256,64)
    actual=witness["accepted"]
    planned=client_metadata["connections"]
    assert len(actual)==len(planned)==256
    order={(tuple(c["peer_address"]),tuple(c["local_address"])):i for i,c in enumerate(planned)}
    assert len(order)==256
    mapping=[]
    stamps=[]
    for i,c in enumerate(actual):
        group=i//4 if i<64 else None
        assert (c["accept_index"],c["expected_active"],c["expected_group"])==(i,i<64,group)
        assert c["expected_worker_cpu"]==(cpus[group] if group is not None else None)
        if c["tcp_info_hex"] is not None:
            assert c["tcp_info_error"] is None and 0<len(bytes.fromhex(c["tcp_info_hex"]))<=128
        stamps.append(c["setup_monotonic_ns"])
        mapping.append(order[(tuple(c["local_address"]),tuple(c["peer_address"]))])
    assert sorted(mapping)==list(range(256)) and stamps==sorted(stamps)
    return dict(source_sha256=sha(path),accept_to_client=mapping,
                exact_order=mapping==list(range(256)),active_set_matches=set(mapping[:64])==set(range(64)),
                disagreements=[i for i,x in enumerate(mapping) if i!=x])


def linux_reference(directory,args,row,metadata):
    path=directory/"reference/summary.json"
    if not path.exists():return dict(complete=False,reason="no sealed reference completion report")
    ref=read(path);cpus=args["linux_reference_cpus"];config=ref["config"]
    for k in ("count","warmup","size"):assert config[k]==row[k]
    assert config["active"]==64 and config["registered"]==256 and len(set(cpus))==len(cpus)==16
    tuples=None
    if row.get("reference_variant")=="accept-tuples-v1":
        binding=args["reference_wrapper_binding"]
        same(binding["sha256"]=="e2c0ee45eeda99e7cc78b81a5d56ae73239226092b44fc52c51a62da89ef7c12"
             and binding["boots"]==args["boots"] and binding["panel_sha256"]==row["assignment_sha256"]
             and any(x.endswith("/"+binding["remote"]) for x in args["server_argv"]),"unbound tuple wrapper")
        tuples=accepted_tuples(directory/"reference/accepted-tuples.json",metadata,cpus)
    if ref["complete"]:
        same(not ref["errors"] and ref["client_eof_verified"],"Linux reference protocol")
        assert len(ref["groups"])==16 and len(ref["workers"])==64
        total=(row["warmup"]+row["count"])*row["size"]
        for i,w in enumerate(ref["workers"]):
            assert w["connection"]==i and w["echoed_bytes"]==w["expected_bytes"]==total//64
            assert w["actual_affinity"]==[cpus[i//4]] and w["exit_code"]==0
    return dict(complete=ref["complete"],errors=ref["errors"],eof=ref["client_eof_verified"],
                groups=ref["groups"],sha256=sha(path),accepted_tuples=tuples)

def replay(study,case,schedule,oracle):
    args,row=assignment(case,schedule)
    stagepath=study/"preflight/echo-staged.json";stage=read(stagepath)
    assert args["stage_sha256"]==sha(stagepath)
    exits=read(case/"exits.json");sources=read(case/"custody.json");sealed=read(case/"complete.json")
    assert not read(case/"acquisition.json")["technical_errors"] and all(exits["witness_"+r]==0 for r in ROLE_NAMES)
    for role,filename in ROLE_NAMES.items():
        assert sealed[role]==sources[role] and sources[role]["sha256"]==sha(case/filename)
    clock=read(case/"clock-binding.json")
    assert sealed["clock_binding_sha256"]==sha(case/"clock-binding.json")
    assert args["witness"]["server_clock"]=="CLOCK_MONOTONIC" and args["witness"]["client_clock"]=="CLOCK_MONOTONIC_RAW"
    allowed={"raw/metadata.json","witness.jsonl"}
    for phase in ("warmup","measure"):
        allowed.update(f"raw/{phase}-shard-{s}.bin" for s in range(8))
    ordered_reference=row.get("reference_variant")=="sender-order-v1"
    if ordered_reference:
        allowed.update(("sender-order.json","sender-order-ready.json"))
    with tempfile.TemporaryDirectory(prefix="echo-replay-") as temp:
        tmp=Path(temp);client=tmp/"client";server=tmp/"server"
        same(unpack(case/"client.tar.zst",client,allowed)==allowed,"incomplete sender archive")
        unpack(case/"server.tar.zst",server,{"sender-order.json","reference/bound-tuples.json","reference/summary.json","reference/accepted-tuples.json","observer/host.json","observer/processes.json","observer/server.log","witness.jsonl"})
        for role,folder in (("server",server),("client",client)):
            assert sha(folder/"witness.jsonl")==sha(case/(role+"-witness.jsonl"))
        sender,completions=audit(client/"raw",dict(row,drain_ns=4*10**9),oracle,list(range(4,12)))
        assert sender["metadata_sha256"]==sha(case/"client-metadata.json")
        measured=sender["phases"]["measure"]
        assert measured["started"]==(clock["client_measurement_ns_half_open"] is not None)
        assert clock.get("measurement_phase_started",measured["started"])==measured["started"]
        if measured["started"]:
            assert [measured["epoch_ns"],measured["cut_ns"]]==clock["client_measurement_ns_half_open"]
            assert measured["wall_replies"]==int(completions.searchsorted(measured["cut_ns"],side="left"))
        else:
            assert clock["client_measurement_ns_half_open"] is None and len(completions)==0
        if row["arm"]=="linux":
            ref=linux_reference(server,args,row,read(client/"raw/metadata.json"));app=occupancy=None
            if ordered_reference:
                ref["accepted_tuples"]=validate_order(case,args,server,client,read(client/"raw/metadata.json"),clock)
            ordered=(ref.get("accepted_tuples") or {}).get("exact_order",True)
            qualifies=eligibility(measured,"linux",sender["complete"] and ref["complete"] and ordered and exits["client"]==exits["server"]==0)
        else:
            app,occupancy=service(case,server,args,row,stage,measured);ref=None
            if not sender["control_complete"] or exits.get("client")!=0 or exits.get("server")!=0:
                app.update(loop_cpu_ns=None,denominator=None,completion_issue="client/server control did not finish cleanly")
            qualifies=eligibility(measured,"direct",sender["complete"] and app["denominator"]==row["count"]
                       and exits["client"]==exits["server"]==0) if row["arm"]=="direct" else None
    return dict(score_id=row.get("score_id",case.name),assignment_sha256=row["assignment_sha256"],
                case_source_sha256=sha(case/"arguments.json"),archives=sources,exits=exits,
                sender=sender,application=app,occupancy=occupancy,reference=ref,delivery_qualified=qualifies,
                raw_wall_ns=clock["client_measurement_ns_half_open"])

if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument("study",type=Path)
    parser.add_argument("case",help="physical directory name");parser.add_argument("schedule",type=Path)
    parser.add_argument("oracle",type=Path);parser.add_argument("output",type=Path)
    cli=parser.parse_args();result=replay(cli.study,cli.study/"runs"/cli.case,cli.schedule,cli.oracle.resolve())
    cli.output.parent.mkdir(parents=True,exist_ok=True)
    cli.output.write_text(json.dumps(result,indent=2)+"\n")
    print(cli.case,result["delivery_qualified"],result["sender"]["phases"]["measure"].get("wall_replies"))
