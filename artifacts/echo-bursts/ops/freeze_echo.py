"""Generate the preassigned four-arm experiment; bind numeric rates after calibration."""
import argparse
from collections import Counter, defaultdict
from hashlib import sha256
from itertools import product
import json
from pathlib import Path

STUDY = Path(__file__).resolve().parent.parent
SHAPES = ("spaced", "across8", "one8", "across32")
SIZES = (64, 4096)
ARMS = ("direct", "wrapper", "native", "fused")
ROTATIONS = ((0,1,3,2), (1,2,0,3), (2,3,1,0), (3,0,2,1))
LOW = 16000

def digest(path):
    with path.open("rb") as stream:
        import hashlib
        return hashlib.file_digest(stream, "sha256").hexdigest()

def encoding(value):
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()

def key(seed, *parts):
    return sha256(bytes.fromhex(seed) + b"".join(b"\0" + str(x).encode("utf-8") for x in parts)).digest()

def number(seed, *parts):
    return int.from_bytes(key(seed, *parts), "big")

def new_row(seed, phase, block, size, load, shape, arm, order, high):
    rate = LOW if load == "low" else high[size]
    warmup = count = duration = None
    measured_seconds = 5 if phase == "held" else 1
    if rate is not None:
        warmup = 512*(rate//512)
        count = 512*(rate*measured_seconds//512)
        assert count <= 4000000 and warmup + count <= 5000000
        duration = count*10**9//rate
    label = "h" if phase == "held" else "d"
    case = f"echo-{label}-b{block:02}-s{size}-{load}-{shape}-{arm}"
    row = dict(case=case, id=case, phase=phase, block=block, size=size, load=load,
               rate=rate, shape=shape, arm=arm, socket_seed=number(seed,"socket",block),
               stream_seed=key(seed,"stream",block,size,load).hex(),
               score_id=key(seed,"scoring",case).hex()[:24],
               order=order, warmup=warmup, count=count, duration_ns=duration,
               warmup_first_id=0, measure_first_id=warmup, drain_ns=4*10**9)
    # Digest covers the entire assignment, including shape and selected binary label.
    row["plan_sha256"] = sha256(encoding(row)).hexdigest()
    return row

def rotate(seed, phase, block):
    labels = sorted(("pair-p", "wrapper", "pair-q", "fused"),
                    key=lambda arm:(key(seed,"arms",block,arm), arm))
    swap = number(seed, "primary-orientation", block) & 1
    mapping = {"pair-p": ("direct","native")[swap], "pair-q": ("native","direct")[swap]}
    return [mapping.get(label,label) for label in labels]

def assignment(seeds, high, available, optional=False):
    full = list(product(SIZES, ("low","near"), SHAPES))
    cells = [c for c in full if c[1] == "low" or c[0] in available]
    held, diag, extra = [], [], []
    def add(target, phase, block, cell, arm):
        target.append(new_row(seeds[phase], phase, block, *cell, arm, len(target)+1, high))
    for block in range(1,6):
        seed = seeds["held"]
        labels = rotate(seed,"held",block)
        order = sorted(cells,key=lambda c:(key(seed,"cells",block,*c),c))
        for i,cell in enumerate(order):
            for index in ROTATIONS[i % 4]:
                add(held,"held",block,cell,labels[index])
    for block in range(6,9):
        seed = seeds["held"]
        for size in sorted(available,key=lambda size:(key(seed,"primary-payload-order",block,size),size)):
            sequence = ("direct","native")
            if number(seed,"primary-orientation",block,size)&1:
                sequence=sequence[::-1]
            for arm in sequence:
                add(held,"held",block,(size,"near","across32"),arm)
    # Collect the low panel in its entirety before the near panel. Its binary and
    # stream assignments can therefore be used while the direct scouts run.
    for block in range(1,4):
        seed=seeds["diagnostic"]
        labels = rotate(seed,"diagnostic",block)
        target = diag if block==1 else extra
        for load in (("low","near") if block==1 else ("low",)):
            ordered = sorted((c for c in cells if c[1]==load),
                             key=lambda c:(key(seed,"cells",block,*c),c))
            for i,cell in enumerate(ordered):
                for index in ROTATIONS[i % 4]:
                    arm=labels[index]
                    if block==1 or arm in ("direct","native"):
                        add(target,"diagnostic",block,cell,arm)
    sets = {"held":held, "diagnostic":diag}
    if optional:
        sets["optional_low_diagnostic"]=extra
    allrows = [r for values in sets.values() for r in values]
    assert len({r["case"] for r in allrows})==len({r["score_id"] for r in allrows})==len(allrows)
    assert len(held)==5*len(cells)*4+6*len(available) and len(diag)==len(cells)*4
    for size in available:
        for arm in ("direct","native"):
            assert {r["block"] for r in held if (r["size"],r["shape"],r["load"],r["arm"]) ==
                    (size,"across32","near",arm)} == set(range(1,9))
    for block in range(1,6):
        rows=[r for r in held if r["block"]==block]
        positions=defaultdict(Counter)
        for i,r in enumerate(rows):
            positions[r["arm"]][i%4]+=1
        assert all(set(positions[a].values()) == {len(cells)//4} and len(positions[a])==4 for a in ARMS)
    return sets

def load_seal(path):
    doc=json.loads(path.read_bytes())
    if set(doc["selected_rates"])!={"64","4096"} or set(doc["releases"])!={"linux","direct","build","pilots"}:
        raise ValueError("Missing rate or calibration evidence")
    for key,receipt in doc["releases"].items():
        relative=Path(receipt["path"])
        if relative.is_absolute() or ".." in relative.parts or digest(path.parent/relative)!=receipt["sha256"]:
            raise ValueError("Invalid "+key+" receipt")
    near={int(size):rate for size,rate in doc["selected_rates"].items()}
    for size,rate in near.items():
        if rate is not None and (type(rate) is not int or not LOW<rate<=640000 or rate%1000):
            raise ValueError(f"Invalid selected upper rate for {size}")
    return near, {size for size,rate in near.items() if rate is not None}

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds",type=Path,default=STUDY/"preflight/assignment-seeds.json")
    parser.add_argument("--decision",type=Path,help="Reviewed calibration/build receipts and selected shared rates")
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--include-optional",action="store_true",help="Add the two independent supplementary low occupancy blocks")
    args=parser.parse_args()
    record=json.loads(args.seeds.read_bytes());seeds=record["seeds"]
    assert set(seeds)=={"linux","direct","diagnostic","held"} and len(set(seeds.values()))==4
    assert all(len(bytes.fromhex(x))==32 for x in seeds.values())
    assert record["protocol_sha256"]==digest(STUDY/"protocol.md")
    near,available=load_seal(args.decision) if args.decision else ({size:None for size in SIZES},set(SIZES))
    sets=assignment(seeds,near,available,args.include_optional)
    metadata=dict(schema=1,runnable=bool(args.decision),protocol_sha256=record["protocol_sha256"],
                  seeds_sha256=digest(args.seeds),code_sha256=digest(Path(__file__)),
                  decision_sha256=digest(args.decision) if args.decision else None,
                  counts={k:len(v) for k,v in sets.items()})
    data=encoding(dict(**metadata,assignments=sets))
    with args.output.open("xb") as file:
        file.write(data)
    print(sha256(data).hexdigest(), args.output, metadata["counts"])

if __name__=="__main__":
    main()
