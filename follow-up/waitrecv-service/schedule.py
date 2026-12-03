"""Generate the frozen Poisson workload as sharded MCUSR1 plans."""

import argparse
from collections import Counter, OrderedDict
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import platform
import random
import struct


MAGIC = b"MCUSR1\0\0"
HEADER = struct.Struct("<8sIIIIQ")
RECORD = struct.Struct("<QIHHB7x")
KEY_COUNT = 4096
NS_PER_SECOND = 1_000_000_000
MAX_UINT16 = (1 << 16) - 1
MAX_UINT32 = (1 << 32) - 1
MAX_UINT64 = (1 << 64) - 1
MAX_OPEN_SHARDS = 32


def file_sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def shard_path(directory, shard_id):
    return directory / f"shard-{shard_id}.bin"


def write_records(args, end_ns):
    rng = random.Random(args.seed)
    counts = Counter()
    open_shards = OrderedDict()
    schedule_digest = hashlib.sha256()
    elapsed_seconds = 0.0
    requests = sets = 0

    try:
        while True:
            elapsed_seconds += rng.expovariate(args.rate)
            timestamp_ns = int(elapsed_seconds * NS_PER_SECOND)
            if timestamp_ns >= end_ns:
                break
            if requests > MAX_UINT32:
                raise OverflowError("global request ordinal exceeds uint32")

            connection = rng.randrange(args.sockets)
            key = rng.randrange(KEY_COUNT)
            is_set = rng.randrange(1000) < 2
            shard_id = connection % args.shards
            count = counts[shard_id]
            if count == MAX_UINT32:
                raise OverflowError(f"record count for shard {shard_id} exceeds uint32")

            # Bound file handles and write buffers even with many shards.
            stream = open_shards.pop(shard_id, None)
            if stream is None:
                if len(open_shards) == MAX_OPEN_SHARDS:
                    _, oldest = open_shards.popitem(last=False)
                    oldest.close()
                path = shard_path(args.directory, shard_id)
                stream = path.open("ab" if count else "xb")
            open_shards[shard_id] = stream
            if count == 0:
                stream.write(HEADER.pack(MAGIC, shard_id, args.shards, args.sockets, 0, end_ns))

            record = RECORD.pack(timestamp_ns, requests, connection, key, is_set)
            stream.write(record)
            schedule_digest.update(record)
            counts[shard_id] += 1
            requests += 1
            sets += is_set
    finally:
        with ExitStack() as cleanup:
            for stream in open_shards.values():
                cleanup.callback(stream.close)

    return counts, requests, sets, schedule_digest.hexdigest()


def generate_schedule(args, end_ns):
    source_digest = file_sha256(Path(__file__))
    args.directory.mkdir()
    counts, requests, sets, schedule_digest = write_records(args, end_ns)

    manifest = {
        "version": 1,
        "arguments": vars(args) | {"directory": str(args.directory)},
        "requests": requests,
        "gets": requests - sets,
        "sets": sets,
        "schedule_sha256": schedule_digest,
        "python_version": platform.python_version(),
        "generator_sha256": source_digest,
    }
    # Finalize one file at a time. Empty shards need no in-memory metadata.
    with (args.directory / "schedule.json").open("x", encoding="utf-8", newline="\n") as metadata:
        metadata.write(json.dumps(manifest, indent=2, sort_keys=True)[:-2])
        metadata.write(',\n  "files": {')
        for shard_id in range(args.shards):
            path = shard_path(args.directory, shard_id)
            count = counts[shard_id]
            header = HEADER.pack(MAGIC, shard_id, args.shards, args.sockets, count, end_ns)
            with path.open("r+b" if count else "xb") as stream:
                stream.write(header)
            if shard_id:
                metadata.write(",")
            metadata.write("\n    " + json.dumps(path.name) + ": " + json.dumps(file_sha256(path)))
        metadata.write("\n  }\n}\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, metavar="NEW_DIRECTORY")
    parser.add_argument("--rate", type=int, required=True)
    parser.add_argument("--seconds", type=int, required=True)
    parser.add_argument("--sockets", type=int, required=True)
    parser.add_argument("--shards", type=int, required=True)
    parser.add_argument("--seed", type=int, required=True)
    args = parser.parse_args()

    if args.rate <= 0:
        parser.error("--rate must be positive")
    try:
        float(args.rate)
    except OverflowError:
        parser.error("--rate is outside the range of expovariate")
    end_ns = args.seconds * NS_PER_SECOND
    if not 1 <= end_ns <= MAX_UINT64:
        parser.error("--seconds must yield a positive end offset that fits uint64 nanoseconds")
    if not 1 <= args.sockets <= MAX_UINT16 + 1:
        parser.error("--sockets must be between 1 and 65536 so socket IDs fit uint16")
    if not 1 <= args.shards <= MAX_UINT32:
        parser.error("--shards must be between 1 and 4294967295")

    try:
        generate_schedule(args, end_ns)
    except (OSError, OverflowError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()
