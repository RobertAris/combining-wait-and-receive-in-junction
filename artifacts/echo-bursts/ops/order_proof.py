"""Validate the reference's actual worker-to-flow binding from both sealed endpoint lists."""
from pathlib import Path

from decode_sender import STUDY, read, sha


def validate(case, args, server, client, metadata, clock):
    row=args["assignment"];nonce=args["witness"]["nonce"]
    binding=args["ordered_reference_binding"]
    assert binding["panel_sha256"]==row["assignment_sha256"] and binding["boots"]==args["boots"]
    pins=binding["remote_sha256"]
    expected=(("server","linux-reference-ordered.py","linux_reference_ordered.py"),
              ("server","tuple_order.py","tuple_order.py"),
              ("client","ordered-handshake.py","sender_order_wrapper.py"))
    for role,deployed,source in expected:
        remote,=[path for path in pins[role] if Path(path).name==deployed]
        assert pins[role][remote]==sha(STUDY/"ops/physical"/source)
        if source!="tuple_order.py":
            assert any(x==remote or x.endswith("/"+remote) for x in args[role+"_argv"])
    assert args["client_argv"][args["client_argv"].index("--producer")+1].endswith("/sender/client.py")
    assert args["witness"]["seconds"]==30
    client_file=client/"sender-order.json";server_file=server/"sender-order.json"
    published=read(client_file);accepted=read(server/"reference/accepted-tuples.json")
    ready=read(client/"sender-order-ready.json");bound=read(server/"reference/bound-tuples.json")
    relay=read(case/"sender-order-relay.json")
    order_sha=sha(client_file)
    assert sha(server_file)==order_sha==relay["sha256"]==ready["order_sha256"]==bound["sender_order_sha256"]
    server_boot=args["boots"]["server"];client_boot=args["boots"]["client"]
    for event in (published,accepted,ready,bound,relay):
        assert event["case"]==args["id"] and event["nonce"]==nonce
    for event in (published,ready):
        assert (event["boot"],event["server_boot"],event["clock"])==(client_boot,server_boot,"CLOCK_MONOTONIC")
    assert accepted["schema_version"]==2 and accepted["boot"]==server_boot and accepted["clock"]=="CLOCK_MONOTONIC"
    assert (bound["boot"],bound["client_boot"],bound["schema_version"])==(server_boot,client_boot,1)
    assert (relay["sender_boot"],relay["reference_boot"])==(client_boot,server_boot)
    assert 0<=relay["elapsed_operator_seconds"]<=8
    deadline=published["setup_deadline_monotonic_ns"]
    assert deadline==ready["setup_deadline_monotonic_ns"]==relay["original_sender_setup_deadline_monotonic_ns"]
    assert published["order_ready_monotonic_ns"]==relay["sender_order_ready_monotonic_ns"]
    assert published["order_ready_monotonic_ns"]<=ready["ready_observed_monotonic_ns"]<deadline
    for event in (published,ready):
        start,end=event["simultaneous_raw_bounds_ns"]
        assert 0<start<=end
    assert published["simultaneous_raw_bounds_ns"][1]<=ready["simultaneous_raw_bounds_ns"][0]
    warm=metadata["phases"][0]
    if warm["epoch_ns"] is not None and warm["count"]:
        assert ready["simultaneous_raw_bounds_ns"][1]<warm["epoch_ns"]
        assert bound["server_bound_monotonic_ns"]<clock["server_monotonic_brackets"]["warmup"]["epoch_ns"][0]
    registered=256;active=64
    assert (bound["active"],bound["group_size"],bound["worker_cpus"])==(active,4,args["linux_reference_cpus"])
    assert len(accepted["accepted"])==len(published["connections"])==len(metadata["connections"])==registered
    accept_order=[]
    for i,r in enumerate(accepted["accepted"]):
        assert type(r["accept_index"])is int and r["accept_index"]==i
        accept_order.append((tuple(r["peer_address"]),tuple(r["local_address"])))
    sender_order=[]
    for i,(r,reported) in enumerate(zip(published["connections"],metadata["connections"],strict=True)):
        assert all(r[k]==reported[k] for k in ("connection_index","local_address","peer_address"))
        assert type(r["connection_index"])is int and r["connection_index"]==i
        sender_order.append((tuple(r["local_address"]),tuple(r["peer_address"])))
    assert len(set(sender_order))==registered and set(sender_order)==set(accept_order)
    rank={four_tuple:i for i,four_tuple in enumerate(accept_order)}
    expected=[rank[x] for x in sender_order]
    assert expected==bound["ordered_accept_indices"] and all(type(x)is int for x in bound["ordered_accept_indices"])
    assert row["arm"]=="linux"
    return dict(exact_order=True,accepted_in_original_order=accept_order==sender_order,
                changed_positions=sum(i!=x for i,x in enumerate(expected)),
                active_reassigned_from_idle=sum(x>=active for x in expected[:active]),
                active_group_reassignments=sum(i//4!=x//4 for i,x in enumerate(expected[:active])),
                inverse=expected,order_sha256=order_sha,relay_sha256=sha(case/"sender-order-relay.json"),
                bound_sha256=sha(server/"reference/bound-tuples.json"),setup_deadline_ns=deadline,
                ready_observed_ns=ready["ready_observed_monotonic_ns"])
