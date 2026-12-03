#!/usr/bin/env python3
"""Attribute interior runtime cycles:u sample periods to cataloged Caladan network functions."""

import argparse
from collections import Counter
import hashlib
from pathlib import Path, PurePosixPath
import re

import profile_witness as witness
from summarize_profile import NS, SAMPLE, check_bounds, split_location


IMAGE_BY_VARIANT = {"direct": "baseline", "wrapper": "baseline", "native": "native"}
CASE_SOURCE = "case/case.json"
SAMPLES_SOURCE = "profile/capture/runtime.samples.txt"
PERF_MINIMUMS = {"samples": 1, "period": 1, "unknown_period": 0, "non_user_period": 0}


def read_json(path):
    data = path.read_bytes()
    return witness.json_object(data, str(path)), hashlib.sha256(data).hexdigest()


def validate_ticks(summary, runtime):
    # Full summaries carry clock ticks as separate process-CPU evidence.
    hz = witness.integer(summary["hz"], "summary hz", 1) if "hz" in summary else None
    if "ticks" in runtime:
        ticks = witness.require_object(runtime["ticks"], "runtime ticks")
        tick_hz = witness.integer(ticks.get("hz"), "runtime ticks hz", 1)
        user = witness.integer(ticks.get("utime_ticks"), "runtime utime_ticks")
        system = witness.integer(ticks.get("stime_ticks"), "runtime stime_ticks")
        delta = witness.integer(ticks.get("tick_delta"), "runtime tick_delta")
        if (hz is not None and hz != tick_hz) or delta != user + system:
            raise ValueError("runtime clock tick evidence is inconsistent")


def catalog_image(catalog, image):
    images = witness.require_object(catalog.get("images"), "catalog images")
    entry = witness.require_object(images.get(image), f"catalog image {image}")
    elf = witness.nonempty_string(entry.get("elf_sha256"), "catalog ELF SHA256")
    if re.fullmatch(r"[0-9a-fA-F]{64}", elf) is None:
        raise ValueError("catalog ELF SHA256 must be 64 hex digits")
    paths = entry.get("dso_paths")
    if not isinstance(paths, list) or not paths:
        raise ValueError("catalog dso_paths must be a nonempty array")
    for value in paths:
        path = PurePosixPath(witness.nonempty_string(value, "catalog DSO path"))
        if not path.is_absolute() or not path.name:
            raise ValueError(f"catalog DSO path must be a full deployed path: {value!r}")

    symbols = witness.require_object(entry.get("symbols"), "catalog symbols")
    for symbol, sources in symbols.items():
        witness.nonempty_string(symbol, "catalog symbol")
        if not isinstance(sources, list) or not sources:
            raise ValueError(f"catalog symbol {symbol!r} needs a nonempty source array")
        for source in sources:
            name, _, line = witness.nonempty_string(source, "catalog source").rpartition(":")
            file = PurePosixPath(name)
            if (not file.name.strip() or file.is_absolute() or ".." in file.parts
                    or re.fullmatch(r"0*[1-9][0-9]*", line) is None):
                raise ValueError(f"catalog source must be a relative file:line: {source!r}")
    return elf, set(paths), symbols


def count_samples(path, runtime_tgid, lo_ns, hi_ns, paths, symbols):
    digest = hashlib.sha256()
    totals = dict.fromkeys(PERF_MINIMUMS, 0)
    function_samples = Counter()
    function_periods = Counter()
    with path.open("rb") as source:
        for number, raw_line in enumerate(source, 1):
            digest.update(raw_line)
            line = raw_line.decode("utf-8")
            if not line.strip():
                continue
            label = f"{path}:{number}"
            match = SAMPLE.fullmatch(line.rstrip())
            if match is None or not line.endswith("\n"):
                raise ValueError(f"{label}: malformed or incomplete perf sample")
            tgid, tid, period = (int(match[key]) for key in ("pid", "tid", "period"))
            if min(tgid, tid, period) <= 0:
                raise ValueError(f"{label}: expected positive PID, TID and period")
            time_ns = int(match["sec"]) * NS + int(match["nsec"])
            symbol, dso = split_location(match["location"], label)
            if tgid != runtime_tgid or not lo_ns < time_ns < hi_ns:
                continue

            totals["samples"] += 1
            totals["period"] += period
            unknown = "[unknown]" in (symbol, dso)
            user = match["misc"].startswith("U")
            if unknown:
                totals["unknown_period"] += period
            if not user:
                totals["non_user_period"] += period
            if user and not unknown and dso in paths and symbol in symbols:
                function_samples[symbol] += 1
                function_periods[symbol] += period

    sorted_periods = sorted(function_periods.items(), key=lambda item: (-item[1], item[0]))
    functions = [
        {"symbol": symbol, "samples": function_samples[symbol], "period": period,
         "source": symbols[symbol]}
        for symbol, period in sorted_periods
    ]
    return digest.hexdigest(), totals, functions


def attribute(case_path, summary_path, samples_path, catalog_path):
    hashes = {}
    case, hashes["case"] = read_json(case_path)
    summary, hashes["summary"] = read_json(summary_path)
    catalog, hashes["catalog"] = read_json(catalog_path)

    case_id = witness.nonempty_string(case.get("id"), "case id")
    if summary.get("case_id") != case_id:
        raise ValueError("case and profile summary IDs disagree")
    variant = witness.nonempty_string(case.get("variant"), "case variant")
    image = IMAGE_BY_VARIANT.get(variant)
    if image is None:
        raise ValueError(f"unsupported case variant: {variant!r}")
    elf, paths, symbols = catalog_image(catalog, image)

    source_hashes = witness.require_object(summary.get("source_sha256"), "summary source_sha256")
    if source_hashes.get(CASE_SOURCE) != hashes["case"]:
        raise ValueError(f"{CASE_SOURCE} SHA256 disagrees with the profile summary")
    if summary.get("clock", witness.CLOCK) != witness.CLOCK:
        raise ValueError("profile summary cut must use CLOCK_MONOTONIC")
    lo_ns, hi_ns = summary.get("lo_ns"), summary.get("hi_ns")
    check_bounds(lo_ns, hi_ns)
    roles = witness.require_object(summary.get("roles"), "summary roles")
    runtime = witness.require_object(roles.get("runtime"), "summary runtime role")
    identity = witness.require_object(runtime.get("identity"), "runtime identity")
    pid = witness.integer(identity.get("pid"), "runtime PID", 1)
    tgid = witness.integer(identity.get("tgid"), "runtime TGID", 1)
    if pid != tgid:
        raise ValueError("runtime PID must identify the thread group leader")
    validate_ticks(summary, runtime)
    perf = witness.require_object(runtime.get("perf"), "runtime perf")
    expected = {key: witness.integer(perf.get(key), f"runtime perf {key}", minimum)
                for key, minimum in PERF_MINIMUMS.items()}

    hashes["samples"], totals, functions = count_samples(
        samples_path, tgid, lo_ns, hi_ns, paths, symbols
    )
    if source_hashes.get(SAMPLES_SOURCE) != hashes["samples"]:
        raise ValueError(f"{SAMPLES_SOURCE} SHA256 disagrees with the profile summary")
    for key, value in totals.items():
        if value != expected[key]:
            raise ValueError(
                f"runtime perf {key}: decoded {value}, summary records {expected[key]}"
            )

    network_period = sum(function["period"] for function in functions)
    total_period = totals["period"]
    return {
        "case_id": case_id, "image": image, "elf_sha256": elf, "input_sha256": hashes,
        "network_samples": sum(function["samples"] for function in functions),
        "network_period": network_period, "total_samples": totals["samples"],
        "total_period": total_period, "share": network_period / total_period,
        "unknown_period": totals["unknown_period"],
        "unknown_period_share": totals["unknown_period"] / total_period,
        "non_user_period": totals["non_user_period"],
        "non_user_period_share": totals["non_user_period"] / total_period,
        "functions": functions,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("case", type=Path, metavar="CASE_JSON")
    parser.add_argument("summary", type=Path, metavar="PROFILE_SUMMARY_JSON")
    parser.add_argument("samples", type=Path, metavar="RUNTIME_SAMPLES_TXT")
    parser.add_argument("catalog", type=Path, metavar="CATALOG_JSON")
    parser.add_argument("output", type=Path, metavar="NEW_OUTPUT_JSON")
    args = parser.parse_args(argv)
    try:
        result = attribute(args.case, args.summary, args.samples, args.catalog)
        witness.write_json(args.output, result)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()
