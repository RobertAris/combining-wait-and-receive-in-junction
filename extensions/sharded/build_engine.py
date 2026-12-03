#!/usr/bin/env python3
"""Compile the pinned phase engine with a shared absolute clock and shard grid."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


SOURCE_SHA256 = "9064a06f7f6fa5d4adad1f85402328ac7b310107a9a72b6e580201726e72d232"
HEADER_SHA256 = "7ff12ee21c96beda9f36e5e4d89571800b1012e1e35aabb8e1d85a326cebc6a1"

OLD_SIGNATURE = """int wr_run_phase(const int *fds, uint32_t registered, uint32_t active,
                 uint32_t frame_size, uint32_t rate, uint64_t first_id,
                 uint32_t count, uint64_t drain_ns, struct wr_row *rows,
                 struct wr_phase_stats *stats)"""
NEW_SIGNATURE = """int wr_run_shard(const int *fds, uint32_t active, uint32_t frame_size,
                 uint32_t rate, uint64_t first_id, uint32_t count, uint64_t drain_ns,
                 uint64_t epoch_ns, uint32_t shard_id, uint32_t shards,
                 struct wr_row *rows, struct wr_phase_stats *stats)"""


def _pinned_text(path, expected):
    data = path.read_bytes()
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        raise ValueError(f"{path}: expected SHA-256 {expected}, got {actual}")
    return data.decode("utf-8")


def _replace(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f"expected one engine anchor for {old.splitlines()[0]!r}")
    return text.replace(old, new, 1)


def _shard_source(source):
    # Leave the default spin-poll loop, ring bounds, and byte checks intact.
    edits = (
        (OLD_SIGNATURE, NEW_SIGNATURE),
        ("    uint32_t next_arrival, outstanding;",
         "    uint32_t shard_id, shards;\n    uint32_t next_arrival, outstanding;"),
        ("""static uint64_t arrival_offset(const struct phase *phase, uint32_t index)
{
    return index * NS_PER_SECOND / phase->rate;
}""",
         """static uint64_t global_index(const struct phase *phase, uint32_t local)
{
    return phase->shard_id + (uint64_t)phase->shards * local;
}

static uint64_t arrival_offset(const struct phase *phase, uint32_t index)
{
    return global_index(phase, index) * NS_PER_SECOND / phase->rate;
}"""),
        ("phase->first_id + row_index", "phase->first_id + global_index(phase, row_index)"),
        ("""static void run_timed(struct phase *phase, uint64_t drain_ns)
{
    struct wr_phase_stats *stats = phase->stats;
    uint64_t duration_ns = arrival_offset(phase, phase->count - 1) + drain_ns;
    uint64_t cpu_start, cpu_end, end;
    if (!read_clock(phase, CLOCK_MONOTONIC, &stats->start_ns))
        return;
    if (stats->start_ns > UINT64_MAX - duration_ns) {
        fail(phase, -1, WR_IO_ERROR, EOVERFLOW);
        return;
    }
    phase->deadline_ns = stats->start_ns + duration_ns;
    phase->next_intended_ns = stats->start_ns;""",
         """static void run_timed(struct phase *phase)
{
    struct wr_phase_stats *stats = phase->stats;
    uint64_t cpu_start, cpu_end, end, now;
    if (!read_clock(phase, CLOCK_MONOTONIC, &now))
        return;
    if (now < stats->start_ns && stats->start_ns - now > 10 * NS_PER_SECOND) {
        fail(phase, -1, WR_IO_ERROR, EINVAL);
        return;
    }
    while (now < stats->start_ns) {
        uint64_t remaining = stats->start_ns - now;
        struct timespec delay = {.tv_sec = (time_t)(remaining / NS_PER_SECOND),
                                 .tv_nsec = (long)(remaining % NS_PER_SECOND)};
        if (nanosleep(&delay, NULL) < 0 && errno != EINTR) {
            fail(phase, -1, WR_IO_ERROR, errno);
            return;
        }
        if (!read_clock(phase, CLOCK_MONOTONIC, &now))
            return;
    }
    phase->next_intended_ns = stats->start_ns + arrival_offset(phase, 0);"""),
        ("""    if (!fds || !stats || (count && !rows) ||
        registered == 0 || registered > MAX_CONNECTIONS || active == 0 || active > registered ||
        (frame_size != 64 && frame_size != 4096) || rate == 0 || rate > NS_PER_SECOND ||
        count > MAX_REQUESTS || first_id > UINT64_MAX - count ||
        drain_ns == 0 || drain_ns > 3600 * NS_PER_SECOND)
        return -1;""",
         """    if (!fds || !stats || (count && !rows) || epoch_ns == 0 ||
        shards == 0 || shards > 8 || shard_id >= shards ||
        active == 0 || active > MAX_CONNECTIONS || active % shards || count % shards ||
        (frame_size != 64 && frame_size != 4096) || rate == 0 || rate > NS_PER_SECOND ||
        count > MAX_REQUESTS || (count && first_id > UINT64_MAX - (count - 1)) ||
        drain_ns == 0 || drain_ns > 3600 * NS_PER_SECOND)
        return -1;

    /* Bounds above keep both the product and the sum with drain_ns in range. */
    uint64_t duration_ns = count ? (count - 1) * NS_PER_SECOND / rate + drain_ns : 0;
    if (epoch_ns > UINT64_MAX - duration_ns)
        return -1;

    /* The caller passes only this worker's active fds, in global RR order. */
    active /= shards;
    count /= shards;
    const uint32_t registered = active;"""),
        ("    *stats = (struct wr_phase_stats){.error_connection = -1};",
         "    *stats = (struct wr_phase_stats){.start_ns = epoch_ns, .error_connection = -1};"),
        ("        .rate = rate, .count = count, .overload_connection = -1,",
         """        .rate = rate, .count = count, .overload_connection = -1,
        .shard_id = shard_id, .shards = shards, .deadline_ns = epoch_ns + duration_ns,"""),
        ("        run_timed(&phase, drain_ns);", "        run_timed(&phase);"),
    )
    for old, new in edits:
        source = _replace(source, old, new)
    return source


def _engine_sources(bench_dir):
    source = _shard_source(_pinned_text(bench_dir / "phase_engine.c", SOURCE_SHA256))
    header = _replace(
        _pinned_text(bench_dir / "phase_engine.h", HEADER_SHA256),
        """/* Returns zero iff every intended row was validated, positive on a failed phase,
 * or -1 on invalid arguments. A zero-length warm-up is valid. The integer
 * rate, first global request ID and per-phase index define each intended row.
 * Relative offsets use floor(i * 1e9 / rate). Reuse requires a fully drained
 * successful preceding phase. No fd ownership transfers to this function. */
""" + OLD_SIGNATURE + ";",
        """/* fds has active/shards entries in the order shard_id + shards*k.
 * rows has count/shards zeroed entries in the same strided global grid.
 * active, count and rate are global. epoch_ns is absolute CLOCK_MONOTONIC.
 * The deadline is the final GLOBAL intended slot plus drain_ns.
 * Returns 0 for success (including empty phases), 1 for failure, -1 for
 * invalid arguments. error_connection is an index into the compact fds. */
""" + NEW_SIGNATURE + ";\nconst char *wr_shard_build_info(void);",
    )
    return source, header


def build(bench_dir, library):
    """Publish a new library only after compilation succeeds."""
    source, header = _engine_sources(bench_dir)
    shared_flag = {
        "linux": ["-shared", "-fPIC"],
        "darwin": ["-dynamiclib"],
    }.get(sys.platform)
    if shared_flag is None:
        raise ValueError("the sharded phase engine supports Linux and Darwin")
    flags = ["-std=c11", "-O3", "-Wall", "-Wextra", "-Werror", *shared_flag]
    receipt = {
        "abi": 1,
        "engine": "spin-poll",
        "phase_engine.c": SOURCE_SHA256,
        "phase_engine.h": HEADER_SHA256,
        "generated_c_sha256_before_receipt": hashlib.sha256(source.encode()).hexdigest(),
        "generated_h_sha256": hashlib.sha256(header.encode()).hexdigest(),
        "build_engine.py": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "compiler_flags": flags,
        "platform": sys.platform,
    }
    receipt_literal = json.dumps(json.dumps(receipt, sort_keys=True))
    source += f"\nconst char *wr_shard_build_info(void) {{ return {receipt_literal}; }}\n"
    if os.path.lexists(library):
        raise FileExistsError(f"output library already exists: {library}")

    with tempfile.TemporaryDirectory(prefix=".wr-shard-", dir=library.parent) as tmp:
        work = Path(tmp)
        generated = work / "phase_engine.c"
        generated.write_text(source, encoding="utf-8")
        (work / "phase_engine.h").write_text(header, encoding="utf-8")
        compiled = work / "engine.so"
        subprocess.run(["cc", *flags, str(generated), "-o", str(compiled)],
                       check=True, timeout=60)
        os.link(compiled, library)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bench_dir", type=Path)
    parser.add_argument("new_library", type=Path)
    args = parser.parse_args()
    try:
        build(args.bench_dir, args.new_library)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"{exc}\n")
    print(f"{hashlib.sha256(args.new_library.read_bytes()).hexdigest()}  {args.new_library}")


if __name__ == "__main__":
    main()
