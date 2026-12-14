"""Seal score-ID-indexed measurements before decoding the held treatment assignments."""
import argparse
import hashlib
from pathlib import Path

from decode_sender import read, sha
from freeze_echo import encoding


def write_once(path, document):
    data=encoding(document)
    if path.exists():
        if path.read_bytes()!=data:
            raise ValueError(f"Existing score lock differs at {path}")
    else:
        with path.open("xb") as output:
            output.write(data)
    return hashlib.sha256(data).hexdigest()


def validate_disposition(row, item, directory, runs, release_sha):
    """Require an identified terminal attempt or documented unreached slot and its final replay coverage."""
    def input_file(key, digest_key):
        rel=Path(item[key])
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError("Invalid coverage receipt path")
        path=directory/rel
        if sha(path)!=item[digest_key]:
            raise ValueError("Unavailable disposition evidence differs")
        return path
    report=read(input_file("coverage_path","coverage_sha256"))
    if report["panel_sha256"]!=release_sha or any(c["case"]==row["case"] for c in report["completed"]):
        raise ValueError("A replayed held trial cannot be excluded")
    attempt=item.get("attempt",row["case"])
    if attempt!=row["case"] and not (attempt.startswith(row["case"]+"-try") and
                                     attempt[len(row["case"]+"-try"):].isdigit()):
        raise ValueError("Disposition names a different slot")
    invalid=[c for c in report["invalid"] if c["case"]==row["case"] and c.get("acquisition_case")==attempt]
    failures=[t for t in report["technical_attempts"] if t["assignment"]==row["case"] and t["attempt"]==attempt]
    seal=runs/attempt/"complete.json"
    physical=[runs/row["case"]]+[p for p in runs.glob(row["case"]+"-try*")
                                  if p.name[len(row["case"]+"-try"):].isdigit()]
    present=[p.name for p in physical if (p/"complete.json").exists()]
    if present and present!=[attempt]:
        raise ValueError("Disposition omits a sealed acquisition or has ambiguous duplicate seals")
    if seal.is_file():
        if len(invalid)!=1 or item.get("seal_sha256")!=sha(seal):
            raise ValueError("Sealed case requires an explicit failed replay bound to that exact seal")
    elif not failures and row["case"] not in report["pending"]:
        raise ValueError("Missing terminal case has no matching coverage entry")
    receipt=read(input_file("path","sha256"))
    if (receipt.get("scheduled_case")!=row["case"] or receipt.get("score_id")!=row["score_id"] or
            receipt.get("release_sha256")!=release_sha or receipt.get("disposition")!=item["reason"]):
        raise ValueError("Terminal operator disposition must identify the exact released case")


def close(release, cases, destination, excluded=None, runs=None):
    plan=read(release)
    if not plan["runnable"]:
        raise ValueError("A numeric release is required for score lock")
    destination.mkdir(parents=True,exist_ok=True)
    held=plan["assignments"]["held"]
    absent={} if excluded is None else read(excluded)
    score_ids={r["score_id"] for r in held}
    if len(score_ids)!=len(held) or not set(absent).issubset(score_ids):
        raise ValueError("Duplicate or unknown score ID in closed coverage")
    outcomes={}
    evidence={}
    if runs is None:runs=release.parent.parent/"runs"
    used={k:set() for k in ("arguments.json","complete.json","client.tar.zst","server.tar.zst")}
    release_sha=sha(release)
    for row in held:
        key=row["score_id"]
        source=cases/(row["case"]+".json")
        if key in absent:
            item=absent[key]
            receipt=Path(item["path"])
            if (not item["reason"] or receipt.is_absolute() or ".." in receipt.parts
                    or sha(excluded.parent/receipt)!=item["sha256"] or source.is_file()):
                raise ValueError("Invalid evidence for unavailable score "+key)
            validate_disposition(row,item,excluded.parent,runs,release_sha)
            outcomes[key]={"loop_ns":None,"verified":None}
            evidence[key]=dict(availability="documented unavailable",receipt_sha256=item["sha256"],
                               coverage_sha256=item["coverage_sha256"],scheduled_case=row["case"],
                               terminal_attempt=item.get("attempt",row["case"]),seal_sha256=item.get("seal_sha256"),
                               reason=item["reason"])
            continue
        record=read(source)
        if (record["score_id"]!=key or record["assignment"]!=row or
                record["assignment_sha256"]!=release_sha or record["replay_inputs"]["panel"]!=release_sha):
            raise ValueError("Score does not match released assignment "+key)
        attempt=record["acquisition_case"]
        if Path(attempt).name!=attempt:raise ValueError("Invalid physical capture name")
        raw=runs/attempt
        pins=record["replay_inputs"]["local_inputs"]
        for filename,previous in used.items():
            digest=sha(raw/filename)
            if pins[filename]!=digest or digest in previous:
                raise ValueError(f"Changed or reused held input {filename} for {key}")
            previous.add(digest)
        args=read(raw/"arguments.json")
        case_row=args["assignment"]
        if (record["case_source_sha256"]!=pins["arguments.json"] or args["id"]!=attempt or
                case_row.get("scheduled_case",case_row["case"])!=row["case"] or
                case_row["assignment_sha256"]!=release_sha or
                any(case_row[k]!=v for k,v in row.items() if k!="case")):
            raise ValueError("Physical assignment evidence differs for "+key)
        seal=read(raw/"complete.json")
        for role in ("server","client"):
            if record["archives"][role]!=seal[role] or seal[role]["sha256"]!=pins[role+".tar.zst"]:
                raise ValueError("Archive seal differs for "+key)
        if seal["clock_binding_sha256"]!=sha(raw/"clock-binding.json"):
            raise ValueError("Clock binding differs for "+key)
        app=record["application"]
        sender=record["sender"]
        phase=sender["phases"]["measure"]
        if phase["scheduled"]!=row["count"] or record["occupancy"] is not None:
            raise ValueError("Production scope differs "+key)
        n=app["denominator"]
        cpu=app["loop_cpu_ns"]
        if cpu is not None and (type(cpu)is not int or cpu<=0 or n!=row["count"]
                                 or phase["started"] is not True or phase.get("validated")!=n
                                 or not sender["complete"]):
            raise ValueError("Invalid primary normalized CPU window "+key)
        outcomes[key]={"loop_ns":cpu,"verified":n}
        evidence[key]=dict(availability="scored",case_score_sha256=sha(source),
                           inputs_sha256={k:v["sha256"] for k,v in record["archives"].items()},
                           launch_sha256=pins["arguments.json"],seal_sha256=pins["complete.json"],
                           measured_phase_started=phase["started"],validated_drain=phase.get("validated"),
                           validated_wall=phase.get("wall_replies"),loop_available=cpu is not None)
    digest=write_once(destination/"primary-scores.json",outcomes)
    receipt=dict(release_sha256=sha(release),scores_sha256=digest,source_sha256=sha(Path(__file__)),
                 intended=len(held),evidence=evidence)
    return write_once(destination/"scores-lock.json",receipt)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release",type=Path)
    parser.add_argument("cases",type=Path)
    parser.add_argument("output",type=Path)
    parser.add_argument("--unavailable",type=Path)
    parser.add_argument("--runs",type=Path,help="Sealed physical capture directory")
    args=parser.parse_args()
    print(close(args.release,args.cases,args.output,args.unavailable,args.runs))
