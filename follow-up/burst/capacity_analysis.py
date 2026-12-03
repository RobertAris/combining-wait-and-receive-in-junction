"""Analyze one offline capacity trial: python capacity_analysis.py trial.json analysis.json.

The JSON manifest is an object with these fields:
    role: "isolated", "shared", or "dedicated".
    services: one to four objects with raw (distinct mc_probe CSV file),
        schedule (mc_probe TSV path), and port (distinct integer in 1..65535).
        Dedicated uses an empty list. Paths are relative to the manifest.
    rate: finite positive number, nominal total GET/s for EACH service.
        Omit it or use null for dedicated.
    clock: for foreground trials, an object with before and after, each
        containing server and client lists of one or more bridge packets.
        Each packet has unsigned 64-bit CLOCK_MONOTONIC nanoseconds
        mac_before, remote, and mac_after. The remote reading is taken
        inside the Mac bracket.
        Within each host the brackets are ordered and nonoverlapping and
        remote times increase. Both before windows end before either after
        window starts. Dedicated omits clock or uses null or {}.
    compressor: relative verified_compress CSV path or null. Dedicated
        requires a path unless background_exit records failure. Isolated
        uses null. A shared trial with null is degraded.
    phase, seed, finished: optional capacity_trial.py provenance, copied into
        the result when present. Phase is a nonempty string or null, seed is
        an integer or null, and finished is finite nonnegative Unix seconds.
    client_exit, background_exit: optional integer process exit codes, copied
        into the result when present. Client exit applies to foreground trials
        and covers the entire probe group. Background exit applies to shared
        and dedicated trials. Any nonzero code degrades the trial and precludes
        useful-work credit, even if the associated CSV looks successful.

Expected input headers (schedule uses tabs):
    ordinal cycle arm position conn offset_ns key
    ordinal,cycle,arm,position,conn,offset_ns,key,intended_ns,release_ns,write_ns,completion_ns,status
    monotonic_ns,thread_cpu_ns,units,verified_bytes,compressed_bytes

A schedule has at least two complete cycles with increasing cycle IDs,
eight ordered GETs (arm A, positions 1..8) at increasing offsets per cycle,
and one connection (0 or 1) per cycle, alternating between cycles. Position 1
is the first-request observation. Its offsets must fit the period of eight
GETs at the per-service rate, up to integer-nanosecond rounding. Each service
may have its own starting phase, so offset minus cycle index times period
may vary by at most one nanosecond across that service.
Each raw row must match its schedule row. A service's intended times must
share one origin, or all be zero for a setup failure. All established origins
must match across services. Stagger is expressed in schedule offsets. An
origin mismatch degrades the trial and suppresses the common server window.

The output reports per-service counts, outcome and release fractions, and
nearest-rank p99 from intended to validated completion. Failures participate
as +infinity (a selected infinity is JSON null). Release percentages include
every scheduled request and count recorded releases at most 10 us late.
Achieved GET/s divides validated completions by elapsed time from the first
intended release. The span is at least scheduled requests divided by nominal
per-service rate, rounded up to a nanosecond. Extend it to cover the final
intended release, the last observed event, and the probe's drain deadline
(5 s after the final intended release) for timeout rows. All recorded releases
and completions must be strictly before that deadline. Other unobserved
shutdown time is unavailable.
The worst-service metrics preserve undefined rates and unresolved p99s.

Shared verified work requires all scheduled GETs in all services to succeed.
The first and last scheduled GET's full write times bound each service's
contribution. Map the first with before packets and the last with after packets.
Use a 500 ppm offset drift allowance for each host relative to Mac and require
both phases to bracket each mapped endpoint. A conservative server window
starts after every upper bound on a first write and ends before every lower
bound on a last write. Only the delta between two actual compressor samples
strictly inside that window is credited. Dedicated uses the full sample span.
Samples are post-initialization and cumulative. Reported CPU is thread CPU
time over the sample span.
Degraded evidence is reported in JSON with reasons. An invalid manifest or
inconsistent raw evidence exits nonzero.
"""

import argparse
import csv
import json
import math
from collections import Counter
from fractions import Fraction
from itertools import zip_longest
from pathlib import Path
from sys import float_info
from tempfile import TemporaryDirectory
from typing import NamedTuple


SCHEDULE_HEADER = "ordinal cycle arm position conn offset_ns key".split()
RAW_HEADER = SCHEDULE_HEADER + "intended_ns release_ns write_ns completion_ns status".split()
COMPRESSOR_HEADER = "monotonic_ns thread_cpu_ns units verified_bytes compressed_bytes".split()
FAILURES = set(
    """setup_signal_error setup_socket_error setup_connect_error setup_timeout
    setup_send_error setup_recv_error setup_protocol_error setup_peer_closed
    clock_error schedule_overflow send_error peer_closed recv_error
    unexpected_response protocol_error poll_error timeout incomplete""".split()
)
MAX_U64 = (1 << 64) - 1
NS_PER_SECOND = 1_000_000_000
GETS_PER_CYCLE = 8
DRAIN_NS = 5 * NS_PER_SECOND
RELEASE_LIMIT_NS = 10_000
DRIFT_DENOMINATOR = 2_000  # 500 ppm, relative to Mac elapsed time
RECORD_BYTES = 65_536
PRODUCER_FIELDS = ("phase", "seed", "finished", "client_exit", "background_exit")


class Packet(NamedTuple):
    mac_before: int
    remote: int
    mac_after: int


class Sample(NamedTuple):
    monotonic_ns: int
    thread_cpu_ns: int
    units: int
    verified_bytes: int
    compressed_bytes: int


def require(condition, message):
    if not condition:
        raise ValueError(message)


def exact_fields(value, fields, label):
    require(isinstance(value, dict) and value.keys() == fields,
            f"{label}: expected fields {', '.join(sorted(fields))}")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"duplicate JSON field {key!r}")
        result[key] = value
    return result


def uint(value, label):
    require(value.isascii() and value.isdecimal(),
            f"{label}: expected an unsigned 64-bit decimal")
    digits = value.lstrip("0") or "0"
    require(len(digits) <= 20, f"{label}: integer exceeds 64 bits")
    number = int(digits)
    require(number <= MAX_U64, f"{label}: integer exceeds 64 bits")
    return number


def input_path(manifest_path, value, label):
    require(isinstance(value, str) and value and not Path(value).is_absolute(),
            f"{label}: expected a relative path")
    return manifest_path.parent / value


def table(stream, header, delimiter):
    # The producers use unquoted fields. Read exact columns without inferring
    # one format from the other or skipping blank lines.
    rows = csv.reader(stream, delimiter=delimiter, quoting=csv.QUOTE_NONE, strict=True)
    require(next(rows, None) == header, f"{stream.name}: unexpected header")
    return rows


def p99(latencies, scheduled):
    rank = (99 * scheduled + 99) // 100
    if rank > len(latencies):
        return None
    latencies.sort()
    return latencies[rank - 1]


def schedule_fields(fields, label):
    ordinal, cycle, arm, position, conn, offset, key = fields
    return (uint(ordinal, label), uint(cycle, label), arm, position,
            uint(conn, label), uint(offset, label), uint(key, label))


def analyze_service(raw_path, schedule_path, port, rate):
    cycle_period = GETS_PER_CYCLE * NS_PER_SECOND / Fraction(str(rate))
    period_num, period_den = cycle_period.numerator, cycle_period.denominator
    min_phase = max_phase = None
    first_offset = None
    all_latencies = []
    first_latencies = []
    failures = Counter()
    scheduled = first_count = released_on_time = first_on_time = 0
    origin = None
    last_event = last_release_or_completion = 0
    prev_cycle = prev_offset = prev_conn = None
    previous_by_conn = [None, None]

    with schedule_path.open(newline="") as schedule, raw_path.open(newline="") as raw:
        expected_rows = table(schedule, SCHEDULE_HEADER, "\t")
        actual_rows = table(raw, RAW_HEADER, ",")
        for index, (expected, actual) in enumerate(zip_longest(expected_rows, actual_rows)):
            label = f"port {port}, ordinal {index}"
            require(expected is not None and actual is not None,
                    f"{label}: raw and schedule row counts differ")
            require(len(expected) == len(SCHEDULE_HEADER) and len(actual) == len(RAW_HEADER),
                    f"{label}: incorrect column count")
            scheduled_row = schedule_fields(expected, label)
            raw_row = actual[:len(SCHEDULE_HEADER)]
            require(raw_row == expected or schedule_fields(raw_row, label) == scheduled_row,
                    f"{label}: raw row differs from the schedule")

            ordinal, cycle, arm, position, conn, offset, key = scheduled_row
            expected_position = index % GETS_PER_CYCLE + 1
            require(ordinal == index and arm == "A" and
                    position == str(expected_position) and conn in (0, 1) and key < 64,
                    f"{label}: invalid capacity schedule row")
            is_first = expected_position == 1
            if first_offset is None:
                first_offset = offset
            require(cycle == index // GETS_PER_CYCLE and conn == cycle % 2,
                    f"{label}: invalid cycle or connection alternation")
            ideal_delta_num = (20 * cycle + expected_position - 1) * period_num
            require(abs((offset - first_offset) * (20 * period_den) - ideal_delta_num) <= 20 * period_den,
                    f"{label}: spacing disagrees with per-service rate or burst shape")

            if prev_cycle is not None:
                if is_first:
                    require(cycle > prev_cycle and conn != prev_conn and offset >= prev_offset,
                            f"{label}: invalid cycle order, connection alternation or offset")
                else:
                    require(cycle == prev_cycle and conn == prev_conn and offset > prev_offset,
                            f"{label}: inconsistent cycle, connection or offset")
            prev_cycle, prev_conn, prev_offset = cycle, conn, offset

            if is_first:
                # Subtract the cycle advance and keep the inferred phase in
                # units of 1/period_den ns to compare rounded offsets exactly.
                phase = offset * period_den - first_count * period_num
                if min_phase is None:
                    min_phase = max_phase = phase
                else:
                    min_phase = min(min_phase, phase)
                    max_phase = max(max_phase, phase)
                    require(max_phase - min_phase <= period_den,
                            f"{label}: position-1 spacing disagrees with per-service rate")

            intended, release, written, completion = (uint(item, label) for item in actual[7:11])
            status = actual[11]
            row_origin = intended - offset if intended else 0
            if origin is None:
                origin = row_origin
                first_intended = intended
                first_write = written
            require((intended == 0 or row_origin > 0) and row_origin == origin and
                    (intended > 0 or not (release or written or completion)),
                    f"{label}: inconsistent scheduling origin")
            require((not release or intended <= release) and
                    (not written or 0 < release <= written) and
                    (not completion or 0 < written <= completion),
                    f"{label}: invalid event timestamp order")
            require((status == "ok" and completion > 0) or
                    (status in FAILURES and completion == 0),
                    f"{label}: inconsistent result status and completion")

            previous = previous_by_conn[conn]
            if previous is not None:
                previous_write, previous_completion = previous
                require((not release or 0 < previous_write <= release) and
                        (not completion or 0 < previous_completion <= completion),
                        f"{label}: non-FIFO timestamps on connection {conn}")
            previous_by_conn[conn] = written, completion

            scheduled += 1
            first_count += is_first
            if completion:
                latency = completion - intended
                all_latencies.append(latency)
                if is_first:
                    first_latencies.append(latency)
            else:
                failures[status] += 1
            if release and release - intended <= RELEASE_LIMIT_NS:
                released_on_time += 1
                first_on_time += is_first
            last_release_or_completion = max(last_release_or_completion, release, completion)
            last_event = max(last_event, release, written, completion)

    require(scheduled >= 2 * GETS_PER_CYCLE and scheduled % GETS_PER_CYCLE == 0,
            f"port {port}: schedule must contain at least two complete eight-GET cycles")
    completed = len(all_latencies)
    failed = scheduled - completed
    first_failed = first_count - len(first_latencies)
    span = None
    if origin:
        deadline = intended + DRAIN_NS  # `intended` is from the final schedule row.
        require(deadline <= MAX_U64, f"port {port}: drain deadline exceeds 64 bits")
        # The probe checks release and completion before storing them. A write
        # can finish at or after the deadline on an unsuccessful row.
        require(last_release_or_completion < deadline,
                f"port {port}: recorded release or completion is at or after the drain deadline")
        nominal_span = math.ceil(first_count * cycle_period)
        end = max(first_intended + nominal_span, intended, last_event)
        if failures["timeout"]:
            end = max(end, deadline)
        span = end - first_intended
    achieved = completed * NS_PER_SECOND / span if span else None
    achieved_pct = achieved / rate * 100 if achieved is not None else None
    require(achieved_pct is None or math.isfinite(achieved_pct),
            f"port {port}: nominal rate is too small to represent achieved percentage")
    return {
        "port": port,
        "scheduled": scheduled,
        "completed": completed,
        "failed": failed,
        "failures_by_status": dict(failures),
        "failure_fraction": failed / scheduled,
        "first_scheduled": first_count,
        "first_failed": first_failed,
        "first_failure_fraction": first_failed / first_count,
        "first_p99_ns": p99(first_latencies, first_count),
        "all_p99_ns": p99(all_latencies, scheduled),
        "first_release_within_10us_pct": 100 * first_on_time / first_count,
        "all_release_within_10us_pct": 100 * released_on_time / scheduled,
        "origin_client_ns": origin or None,
        "first_intended_client_ns": first_intended or None,
        "phase_offset_ns": first_offset,
        "last_intended_client_ns": intended or None,
        "last_observed_client_ns": last_event or None,
        "elapsed_ns": span,
        "achieved_rps": achieved,
        "achieved_pct_of_rate": achieved_pct,
        "first_write_client_ns": first_write if not failed else None,
        "last_write_client_ns": written if not failed else None,
    }


def worst_service(services):
    worst = {}
    for metric, extreme in (
        ("first_p99_ns", max), ("all_p99_ns", max),
        ("failure_fraction", max), ("first_failure_fraction", max),
        ("first_release_within_10us_pct", min), ("all_release_within_10us_pct", min),
        ("achieved_rps", min), ("achieved_pct_of_rate", min),
    ):
        values = [service[metric] for service in services]
        worst[metric] = None if None in values else extreme(values)
    return worst


def check_packet_drift(packets, label):
    # Propagate the feasible Mac time of the remote sample through each
    # bracket. For a positive remote delta, invert the fastest and slowest
    # clock rates to bound the Mac delta exactly.
    earliest, previous, latest = packets[0]
    for packet in packets[1:]:
        delta = (packet.remote - previous) * DRIFT_DENOMINATOR
        earliest = max(packet.mac_before, earliest + Fraction(delta, DRIFT_DENOMINATOR + 1))
        latest = min(packet.mac_after, latest + Fraction(delta, DRIFT_DENOMINATOR - 1))
        require(earliest <= latest, f"{label}: empty clock offset intersection")
        previous = packet.remote


def read_clock(value):
    exact_fields(value, {"before", "after"}, "clock")
    phases = {}
    for phase, phase_value in value.items():
        exact_fields(phase_value, {"server", "client"}, f"clock.{phase}")
        phases[phase] = {}
        for host, samples in phase_value.items():
            label = f"clock.{phase}.{host}"
            require(isinstance(samples, list) and samples, f"{label}: expected a nonempty list")
            packets = []
            for item in samples:
                exact_fields(item, {"mac_before", "remote", "mac_after"}, label)
                require(all(type(number) is int and 0 <= number <= MAX_U64
                            for number in item.values()),
                        f"{label}: timestamps must be unsigned 64-bit integers")
                packet = Packet(**item)
                require(packet.mac_before <= packet.mac_after, f"{label}: reversed Mac bracket")
                if packets:
                    previous = packets[-1]
                    require(previous.mac_after <= packet.mac_before and previous.remote < packet.remote,
                            f"{label}: overlapping or nonmonotonic packets")
                packets.append(packet)
            phases[phase][host] = packets

    before, after = phases["before"], phases["after"]
    gap = (max(packets[-1].mac_after for packets in before.values()),
           min(packets[0].mac_before for packets in after.values()))
    require(gap[0] < gap[1], "clock: calibration phases are not separated in Mac time")
    for host in before:
        require(before[host][-1].remote < after[host][0].remote,
                f"clock.{host}: remote time does not increase across phases")
        check_packet_drift(before[host] + after[host], f"clock.{host}")
    return phases, gap


def offset_bounds(packets, drift_distances, drift_denominator, label):
    lower = upper = None
    for packet, distance in zip(packets, drift_distances):
        widen = (distance + drift_denominator - 1) // drift_denominator
        lo = packet.remote - packet.mac_after - widen
        hi = packet.remote - packet.mac_before + widen
        lower = lo if lower is None else max(lower, lo)
        upper = hi if upper is None else min(upper, hi)
    require(lower <= upper, f"{label}: empty clock offset intersection")
    return lower, upper


def offset_at_mac(packets, mac, label):
    # Farthest possible distance between the endpoint and the packet's
    # (unknown) instant of remote clock sampling, in Mac nanoseconds.
    distances = (max(abs(mac[0] - packet.mac_after), abs(mac[1] - packet.mac_before))
                 for packet in packets)
    return offset_bounds(packets, distances, DRIFT_DENOMINATOR, label)


def map_endpoint(client_ns, phase, phases, gap, label):
    client = phases[phase]["client"]
    # Mac elapsed time can exceed the observed client-clock distance by
    # 1/(1 - 500 ppm). The drift allowance is thus ceil(distance / 1999).
    lower, upper = offset_bounds(client, (abs(client_ns - p.remote) for p in client),
                                 DRIFT_DENOMINATOR - 1, f"{label} client")
    mac = client_ns - upper, client_ns - lower
    require(gap[0] <= mac[0] <= mac[1] <= gap[1],
            f"{label}: insufficient clock coverage for the mapped endpoint")
    lower, upper = offset_at_mac(phases[phase]["server"], mac, f"{label} server")
    return mac[0] + lower, mac[1] + upper


def common_window(services, phases, gap):
    starts = []
    ends = []
    for service in services:
        port = service["port"]
        start = map_endpoint(service["first_write_client_ns"], "before", phases, gap,
                             f"port {port} first write")
        end = map_endpoint(service["last_write_client_ns"], "after", phases, gap,
                           f"port {port} last write")
        starts.append(start[1])
        ends.append(end[0])
    return max(starts), min(ends)


def analyze_compressor(path, window=None, *, dedicated=False):
    first = last = previous = None
    with path.open(newline="") as stream:
        for line, row in enumerate(table(stream, COMPRESSOR_HEADER, ","), 2):
            label = f"{path}:{line}"
            require(len(row) == len(COMPRESSOR_HEADER), f"{label}: incorrect column count")
            sample = Sample(*(uint(item, label) for item in row))
            require(sample.verified_bytes == sample.units * RECORD_BYTES,
                    f"{label}: verified bytes must equal units times {RECORD_BYTES}")
            if previous is not None:
                require(sample.monotonic_ns > previous.monotonic_ns and
                        all(now >= then for now, then in zip(sample[1:], previous[1:])),
                        f"{label}: nonmonotonic compressor timestamps or counters")
            previous = sample
            if dedicated or (window is not None and window[0] < sample.monotonic_ns < window[1]):
                if first is None:
                    first = sample
                last = sample
    if first is None or first == last:
        return None
    span = last.monotonic_ns - first.monotonic_ns
    cpu = last.thread_cpu_ns - first.thread_cpu_ns
    verified_bytes = last.verified_bytes - first.verified_bytes
    return {
        "start_server_ns": first.monotonic_ns,
        "end_server_ns": last.monotonic_ns,
        "span_ns": span,
        "thread_cpu_ns": cpu,
        "thread_cpu_pct": 100 * cpu / span,
        "units": last.units - first.units,
        "verified_bytes": verified_bytes,
        "compressed_bytes": last.compressed_bytes - first.compressed_bytes,
        "verified_mib_per_s": verified_bytes * NS_PER_SECOND / (span * 2**20),
    }


def analyze(manifest_path, output_path=None):
    with manifest_path.open() as stream:
        manifest = json.load(stream, object_pairs_hook=unique_object)
    required = {"role", "services", "compressor"}
    allowed = required | {"rate", "clock"} | set(PRODUCER_FIELDS)
    require(isinstance(manifest, dict) and required <= manifest.keys() <= allowed,
            "manifest: expected role, services and compressor with documented optional fields")
    role = manifest["role"]
    require(role in ("isolated", "shared", "dedicated"), "manifest: invalid role")
    producer_fields = {field: manifest[field] for field in PRODUCER_FIELDS if field in manifest}
    phase = producer_fields.get("phase")
    require(phase is None or (isinstance(phase, str) and phase),
            "phase: expected a nonempty string or null")
    seed = producer_fields.get("seed")
    require(seed is None or type(seed) is int, "seed: expected an integer or null")
    if "finished" in producer_fields:
        finished = producer_fields["finished"]
        require(type(finished) in (int, float) and 0 <= finished <= float_info.max,
                "finished: expected finite nonnegative Unix seconds")

    dedicated = role == "dedicated"
    for field, applicable in (("client_exit", not dedicated), ("background_exit", role != "isolated")):
        if field in producer_fields:
            require(applicable and type(producer_fields[field]) is int,
                    f"{field}: expected an integer exit code for an applicable process")
    background_failed = producer_fields.get("background_exit", 0) != 0

    entries = manifest["services"]
    rate = manifest.get("rate")
    clock = manifest.get("clock")
    path = manifest["compressor"]
    compressor = None if path is None else input_path(manifest_path, path, "compressor")
    require(isinstance(entries, list), "services: expected a list")
    if dedicated:
        require(not entries and rate is None and clock in (None, {}),
                "dedicated requires empty services and no foreground rate or clock packets")
        require(compressor is not None or background_failed,
                "dedicated requires a compressor path unless background_exit is nonzero")
    else:
        require(1 <= len(entries) <= 4, "foreground trial requires one to four services")
        require(type(rate) in (int, float) and 0 < rate <= float_info.max,
                "rate: expected a finite positive number")
        require(role != "isolated" or compressor is None, "isolated requires a null compressor")
        phases, gap = read_clock(clock)

    services = []
    ports = set()
    inputs = [manifest_path]
    raw_files = set()
    for entry in entries:
        exact_fields(entry, {"raw", "schedule", "port"}, "service")
        port = entry["port"]
        require(type(port) is int and 1 <= port <= 65535 and port not in ports,
                "service port: expected a distinct integer in 1..65535")
        ports.add(port)
        raw = input_path(manifest_path, entry["raw"], "raw")
        schedule = input_path(manifest_path, entry["schedule"], "schedule")
        file_info = raw.stat()
        raw_key = file_info.st_dev, file_info.st_ino
        require(raw_key not in raw_files, "services must use distinct raw probe files")
        raw_files.add(raw_key)
        inputs.extend((raw, schedule))
        services.append(analyze_service(raw, schedule, port, rate))
    if services:
        require(len({service["first_scheduled"] for service in services}) == 1,
                "services have different scheduled cycle counts")
        if phase in ("sync", "stagger"):
            period = Fraction(GETS_PER_CYCLE * NS_PER_SECOND, 1) / Fraction(str(rate))
            for index, service in enumerate(services):
                expected_offset = period * index / len(services) if phase == "stagger" else 0
                require(abs(service["phase_offset_ns"] - expected_offset) <= 1,
                        f"port {service['port']}: offsets disagree with declared {phase} phase")
    if compressor is not None:
        inputs.append(compressor)
    if output_path is not None and output_path.exists():
        require(not any(output_path.samefile(source) for source in inputs),
                "analysis output would overwrite an input file")

    reasons = []
    window = None
    if any(service["failed"] for service in services):
        reasons.append("probe_failures")
    if producer_fields.get("client_exit", 0) != 0:
        reasons.append("client_exit_nonzero")
    origins = {service["origin_client_ns"] for service in services
               if service["origin_client_ns"] is not None}
    if len(origins) > 1:
        reasons.append("mismatched_client_origins")
    if services and not reasons:
        window = common_window(services, phases, gap)
        if window[0] >= window[1]:
            reasons.append("no_common_server_window")
            window = None
    if background_failed:
        reasons.append("background_exit_nonzero")
    useful_work = None
    if compressor is not None:
        useful_work = analyze_compressor(compressor, None if background_failed else window,
                                         dedicated=dedicated and not background_failed)
    if not background_failed and useful_work is None:
        if role == "shared" and compressor is None:
            reasons.append("missing_compressor")
        elif dedicated or (role == "shared" and window is not None):
            reasons.append("insufficient_compressor_samples")

    return {
        "role": role,
        "rate": rate,
        "status": "degraded" if reasons else "ok",
        "degradation_reasons": reasons,
        "services": services,
        "worst_service": worst_service(services) if services else None,
        "common_server_window_ns": list(window) if window is not None else None,
        "useful_work": useful_work,
        **producer_fields,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("trial", type=Path)
    parser.add_argument("analysis", type=Path)
    args = parser.parse_args()
    try:
        result = analyze(args.trial, args.analysis)
        payload = json.dumps(result, indent=2, allow_nan=False) + "\n"
        with TemporaryDirectory(dir=args.analysis.parent) as staging:
            staged = Path(staging) / args.analysis.name
            staged.write_text(payload, encoding="utf-8")
            staged.replace(args.analysis)
    except (OSError, ValueError, csv.Error) as error:
        parser.exit(1, f"capacity_analysis: {error}\n")


if __name__ == "__main__":
    main()
