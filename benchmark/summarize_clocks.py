"""Summarize whole-case AMD clock brackets, including setup and teardown.

APERF/MPERF describes effective frequency while the logical CPU was active.
Neither that frequency nor its active reference time is process-specific.
Case disposition comes from execution evidence independently of clock validity.
"""

import argparse
import csv
import json
from pathlib import Path
import sys


CASE_FIELDS = ("block", "variant", "size", "registered", "active", "rate")
READ_FIELDS = ("aperf", "mperf", "pair_begin_ns", "pair_end_ns")
SIDES = ("before", "after")
COLUMNS = (
    "case_id", *CASE_FIELDS, "case_status", "execution_status",
    "role", "cpu", "sample_status", "nominal_mhz",
    *(f"{side}_{name}" for side in SIDES for name in READ_FIELDS),
    "delta_aperf", "delta_mperf", "interval_ms", "active_mhz", "reference_active_ms",
)


def basename(value):
    return (
        isinstance(value, str) and value not in {"", ".", ".."}
        and not any(separator in value for separator in ("/", "\\", "\x00"))
    )


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def read_object(path):
    # The allocation root is canonicalized once. Evidence stays in its exact layout.
    if path.resolve() != path:
        raise ValueError(f"unexpected symlink in {path}")
    try:
        with path.open(encoding="utf-8") as stream:
            data = json.load(stream, object_pairs_hook=unique_object)
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return data


def read_evidence(path):
    try:
        return read_object(path), "ok"
    except FileNotFoundError:
        return {}, "missing"
    except (OSError, ValueError, RuntimeError):
        return {}, "invalid"


def uint64(value):
    return type(value) is int and 0 <= value < 1 << 64


def scheduled_cases(study):
    path = study / "study.json"
    cases = read_object(path).get("cases")
    if not isinstance(cases, list):
        raise ValueError(f"{path}: expected a cases list")
    seen = set()
    for case in cases:
        case_id = case.get("id") if isinstance(case, dict) else None
        if not basename(case_id):
            raise ValueError(f"{path}: invalid case ID {case_id!r}")
        if case_id in seen:
            raise ValueError(f"{path}: duplicate case ID {case_id!r}")
        seen.add(case_id)
    return cases


def configuration_status(sample, boot, cpu_keys):
    if sample.get("boot") != boot:
        return "boot_mismatch"
    config = sample.get("configuration")
    treatment = sample.get("treatment")
    if not isinstance(config, dict) or not isinstance(treatment, str) or not treatment:
        return "invalid_configuration"
    if config.keys() != cpu_keys:
        return "cpu_set_mismatch"
    for registers in config.values():
        if (not isinstance(registers, dict) or not {"hwcr", "pstate0"} <= registers.keys()
                or not all(uint64(value) for value in registers.values())):
            return "invalid_configuration"
    return "ok"


def nominal_frequency(pstate0):
    fid = pstate0 & 0xff
    did = (pstate0 >> 8) & 0x3f
    if pstate0 & (1 << 63) and fid and did:
        return 200 * fid / did
    return None


def allocation_roles(allocation):
    path = allocation / "placement.json"
    placement = read_object(path)
    if not placement:
        raise ValueError(f"{path}: expected at least one role")
    roles = {}
    for role, host in placement.items():
        if not basename(role) or not isinstance(host, dict):
            raise ValueError(f"{path}: invalid role {role!r}")
        boot = host.get("boot")
        cpus = host.get("all_policy_cpus")
        if not isinstance(boot, str) or not boot:
            raise ValueError(f"{path}: invalid boot ID for {role}")
        if (not isinstance(cpus, list) or not cpus or not all(uint64(cpu) for cpu in cpus)
                or len(set(cpus)) != len(cpus)):
            raise ValueError(f"{path}: invalid or duplicate all_policy_cpus for {role}")
        cpu_keys = set(map(str, cpus))
        firmware, status = read_evidence(allocation / f"{role}-cpu-firmware.json")
        if status == "ok":
            status = configuration_status(firmware, boot, cpu_keys)
        roles[role] = (boot, cpus, cpu_keys, firmware if status == "ok" else None, status)
    return roles


def witness_hosts(path, roles):
    witness, status = read_evidence(path)
    if status != "ok":
        return {}, f"{status}_sample"
    hosts = witness.get("hosts")
    if not isinstance(hosts, dict):
        return {}, "invalid_sample"
    return hosts, "role_set_mismatch" if hosts.keys() - roles.keys() else "ok"


def role_sample(witness, role, boot, cpus, cpu_keys, firmware):
    hosts, status = witness
    sample = hosts.get(role)
    if status != "ok":
        return sample if isinstance(sample, dict) else {}, status
    if role not in hosts:
        return {}, "missing_role"
    if not isinstance(sample, dict):
        return {}, "invalid_role"
    status = configuration_status(sample, boot, cpu_keys)
    if status != "ok":
        return sample, status
    if firmware is not None and any(
        sample[key] != firmware[key] for key in ("configuration", "treatment")
    ):
        return sample, "configuration_mismatch"
    counters = sample.get("counters")
    if not isinstance(counters, dict):
        return sample, "invalid_counters"
    if counters.keys() != cpu_keys:
        return sample, "cpu_set_mismatch"
    monotonic = sample.get("monotonic_ns")
    if not uint64(monotonic) or monotonic == 0:
        return sample, "invalid_timestamp"
    # The collector reads each host's CPUs sequentially in placement order.
    previous_end = 0
    for cpu in cpus:
        read = counters[str(cpu)]
        if not isinstance(read, dict):
            return sample, "invalid_timestamp"
        begin, end = read.get("pair_begin_ns"), read.get("pair_end_ns")
        if (not uint64(begin) or not uint64(end)
                or not 0 < begin <= end <= monotonic or begin < previous_end):
            return sample, "invalid_timestamp"
        previous_end = end
    return sample, "ok"


def execution_status(study, case_id, witness_directory, witnesses):
    run = study / "runs" / case_id
    receipt, status = read_evidence(run / "execution.json")
    if status == "ok":
        complete = receipt.get("complete")
        if type(complete) is bool:
            return ("completed" if complete else "attempted"), status
        status = "invalid"
    # The runner creates the witness directory before the first collection call.
    attempted = (
        status != "missing" or run.is_dir() or witness_directory.is_dir()
        or any(issue != "missing_sample" for _, issue in witnesses)
    )
    return ("attempted" if attempted else "planned"), status


def add_raw_read(row, side, sample, cpu_key):
    counters = sample.get("counters")
    read = counters.get(cpu_key) if isinstance(counters, dict) else None
    if isinstance(read, dict):
        for name in READ_FIELDS:
            value = read.get(name)
            if uint64(value):
                row[f"{side}_{name}"] = value


def derive_clocks(row, invalid_host_timestamps):
    for counter in ("aperf", "mperf"):
        start = row.get(f"before_{counter}")
        end = row.get(f"after_{counter}")
        if start is not None and end is not None:
            row[f"delta_{counter}"] = end - start

    if invalid_host_timestamps:
        return "invalid_timestamp"
    b0, b1, a0, a1 = (
        row[f"{side}_pair_{edge}_ns"] for side in SIDES for edge in ("begin", "end")
    )
    # Subtract the doubled midpoints as integers, before converting from ns to ms.
    twice_elapsed_ns = a0 + a1 - b0 - b1
    if twice_elapsed_ns <= 0:
        return "invalid_timestamp"
    row["interval_ms"] = twice_elapsed_ns / 2_000_000

    aperf = row.get("delta_aperf")
    mperf = row.get("delta_mperf")
    if aperf is None or mperf is None:
        return "invalid_counters"
    if aperf < 0 or mperf < 0:
        return "counter_drop"
    if mperf == 0:
        return "zero_mperf"
    nominal = row["nominal_mhz"]
    if nominal is None:
        return "invalid_pstate0"
    row["active_mhz"] = nominal * aperf / mperf
    row["reference_active_ms"] = mperf / (1000 * nominal)
    return "ok"


def clock_rows(study, cases, roles):
    for case in cases:
        case_id = case["id"]
        directory = study / "clock-witness" / case_id
        witnesses = [witness_hosts(directory / f"{side}.json", roles) for side in SIDES]
        disposition, receipt_status = execution_status(study, case_id, directory, witnesses)
        case_row = {field: case.get(field) for field in CASE_FIELDS}
        case_row.update(case_id=case_id, case_status=disposition, execution_status=receipt_status)

        for role, (boot, cpus, cpu_keys, firmware, firmware_status) in roles.items():
            (before, before_status), (after, after_status) = (
                role_sample(witness, role, boot, cpus, cpu_keys, firmware) for witness in witnesses
            )
            invalid_host_timestamps = False
            if before_status == after_status == "ok":
                # The before snapshot must finish before any after read on this host.
                earliest_after_read = min(
                    read["pair_begin_ns"] for read in after["counters"].values()
                )
                invalid_host_timestamps = (
                    before["monotonic_ns"] > earliest_after_read
                    or before["monotonic_ns"] >= after["monotonic_ns"]
                )
            for cpu in cpus:
                cpu_key = str(cpu)
                row = dict(case_row, role=role, cpu=cpu)
                add_raw_read(row, "before", before, cpu_key)
                add_raw_read(row, "after", after, cpu_key)
                row["nominal_mhz"] = (
                    nominal_frequency(firmware["configuration"][cpu_key]["pstate0"])
                    if firmware is not None else None
                )

                if before_status == after_status == "missing_sample":
                    status = "missing_both_samples"
                elif before_status != "ok":
                    status = f"before_{before_status}"
                elif after_status != "ok":
                    status = f"after_{after_status}"
                elif invalid_host_timestamps or firmware_status == "ok":
                    status = derive_clocks(row, invalid_host_timestamps)
                else:
                    status = f"firmware_{firmware_status}"
                row["sample_status"] = status
                yield row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("allocation", type=Path, metavar="ALLOCATION")
    parser.add_argument("study_name", metavar="STUDY_NAME")
    args = parser.parse_args()
    if not basename(args.study_name):
        parser.error("STUDY_NAME must be an explicit basename")
    try:
        allocation = args.allocation.resolve()
        study = allocation / "studies" / args.study_name
        cases = scheduled_cases(study)
        roles = allocation_roles(allocation)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(str(exc))

    writer = csv.DictWriter(sys.stdout, fieldnames=COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(clock_rows(study, cases, roles))


if __name__ == "__main__":
    main()
