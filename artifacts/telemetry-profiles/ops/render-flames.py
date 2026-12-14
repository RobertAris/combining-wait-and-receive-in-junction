#!/usr/bin/env python3
"""Render foreground userspace flame graphs from three paired telemetry profiles."""

import argparse
from collections import Counter
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[3]
RENDERER = ROOT / "artifacts/memcached-load/tools/flamegraph.pl"
RENDERER_SHA256 = "e825e2349a8a185a5f833a126168da9dd22fac5be542af567cc86ea16c82bc24"
PERIOD = 7000019
IMPLEMENTATIONS = {"direct": "Direct epoll", "native": "Native wait_recv"}
SAMPLE_METRICS = (
    "user_samples", "nonuser_samples", "resolved_leaves",
    "unresolved_frames", "inline_samples", "with_caller",
)

sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "evaluation/memcached"))
from stacks import fold


def unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError(f"duplicate JSON field {key!r}")
        fields[key] = value
    return fields


def read_profiles(manifest):
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    except ValueError as exc:
        raise ValueError(f"{manifest}: {exc}") from exc
    rows = data.get("profiles") if isinstance(data, dict) else None
    if not isinstance(rows, list) or len(rows) != 6:
        raise ValueError("profiles must contain six rows in three direct/native pairs")

    blocks = {}
    rates = set()
    for index, row in enumerate(rows, 1):
        label = f"profile row {index}"
        if not isinstance(row, dict):
            raise ValueError(f"{label}: expected an object")
        profile = {}
        for field, minimum in {"block": 1, "seed": 0, "rate": 1, "pid": 1,
                               "lo_ns": 0, "hi_ns": 1, "period": 1}.items():
            value = row.get(field)
            if type(value) is not int or value < minimum:
                raise ValueError(f"{label}: {field} must be an integer >= {minimum}")
            profile[field] = value
        if profile["lo_ns"] >= profile["hi_ns"] or profile["period"] != PERIOD:
            raise ValueError(f"{label}: expected increasing window bounds and period {PERIOD}")

        mode = row.get("mode")
        if mode not in ("direct", "native"):
            raise ValueError(f"{label}: expected direct or native mode")
        block, rate = profile["block"], profile["rate"]
        case = f"tcp-j-c15-profile-r{rate}-b{block}-{mode}"
        if row.get("case") != case:
            raise ValueError(f"{label}: expected case {case}")
        stacks = row.get("stacks")
        if not isinstance(stacks, str) or not stacks.strip() or Path(stacks).is_absolute():
            raise ValueError(f"{case}: stacks must be a path relative to the manifest")
        digest = row.get("stacks_sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            raise ValueError(f"{case}: expected a hexadecimal stacks_sha256")

        pair = blocks.setdefault(block, {})
        if mode in pair:
            raise ValueError(f"duplicate profile for block {block} and mode {mode}")
        profile.update(mode=mode, case=case, stacks=stacks, stacks_sha256=digest.lower())
        pair[mode] = profile
        rates.add(rate)

    if len(blocks) != 3 or any(pair.keys() != IMPLEMENTATIONS.keys() for pair in blocks.values()):
        raise ValueError("expected three complete direct/native pairs")
    if len(rates) != 1:
        raise ValueError("all three pairs must use the same selected offer rate")
    seeds = set()
    for block, pair in blocks.items():
        seed = pair["direct"]["seed"]
        if seed != pair["native"]["seed"] or seed in seeds:
            raise ValueError(f"block {block}: expected a shared seed unique to this pair")
        seeds.add(seed)
    return [blocks[block][mode] for block in sorted(blocks) for mode in IMPLEMENTATIONS]


def fold_profile(profile, source, snapshot, seen_files):
    case = profile["case"]
    if not source.is_file():
        raise ValueError(f"{case}: expected a stack file at {source}")
    # Verify and fold the same bytes even if a producer replaces the source path.
    with source.open("rb") as capture:
        info = os.fstat(capture.fileno())
        if not stat.S_ISREG(info.st_mode) or not info.st_size:
            raise ValueError(f"{case}: expected a nonempty stack file at {source}")
        identity = (info.st_dev, info.st_ino)
        if identity in seen_files:
            raise ValueError(f"{case}: {source} reuses the stack file for {seen_files[identity]}")
        seen_files[identity] = case
        with snapshot.open("wb") as destination:
            shutil.copyfileobj(capture, destination)

    if hashlib.sha256(snapshot.read_bytes()).hexdigest() != profile["stacks_sha256"]:
        raise ValueError(f"{case}: stack SHA-256 mismatch for {source}")
    try:
        result = fold(snapshot, profile["pid"], profile["lo_ns"], profile["hi_ns"], PERIOD)
    except ValueError as exc:
        detail = str(exc).removeprefix(f"{snapshot}:")
        raise ValueError(f"{case}: {source}:{detail}") from exc
    if not result["user_samples"]:
        raise ValueError(f"{case}: {source} has no in-window foreground user samples")
    return result


def collect(manifest, profiles):
    stacks = {mode: Counter() for mode in IMPLEMENTATIONS}
    arms = {mode: Counter() for mode in IMPLEMENTATIONS}
    depths = {mode: Counter() for mode in IMPLEMENTATIONS}
    seen_files = {}
    reports = []
    with TemporaryDirectory() as temp:
        snapshot = Path(temp) / "capture.perf-script"
        for profile in profiles:
            result = fold_profile(profile, manifest.parent / profile["stacks"], snapshot, seen_files)
            mode = profile["mode"]
            metrics = {key: result[key] for key in SAMPLE_METRICS}
            physical_depths = result["physical_depths"]
            # Physical depth includes unresolved callers and excludes inline frames.
            metrics["with_physical_caller"] = sum(
                count for depth, count in physical_depths.items() if int(depth) >= 2
            )
            metrics["sampled_cycles"] = metrics["user_samples"] * PERIOD
            reports.append(dict(profile, **metrics, physical_depths=physical_depths))
            arms[mode].update(metrics)
            depths[mode].update(physical_depths)
            stacks[mode].update(result["folded"])

    rate = profiles[0]["rate"]
    arm_reports = {}
    for mode, totals in arms.items():
        if not totals["with_physical_caller"]:
            raise ValueError(f"{mode}: no in-window foreground user samples with an actual caller")
        arm_reports[mode] = dict(totals, rate=rate, period=PERIOD, physical_depths=depths[mode])
    return stacks, {"profiles": reports, "arms": arm_reports}


def folded_text(stacks):
    lines = []
    for name, count in sorted(stacks.items()):
        # FlameGraph treats a final space-delimited number in a name as a
        # second count column. Escape that separator using the folder's convention.
        name = re.sub(r"\s(?=[0-9]+(?:\.[0-9]*)?\Z)",
                      lambda match: f"\\x{ord(match[0]):02x}", name)
        lines.append(f"{name} {count}\n")
    return "".join(lines).encode("utf-8")


def render(stacks, rate):
    if hashlib.sha256(RENDERER.read_bytes()).hexdigest() != RENDERER_SHA256:
        raise ValueError(f"pinned FlameGraph SHA-256 mismatch for {RENDERER}")
    environment = {
        "PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C",
        "PERL_HASH_SEED": "0", "PERL_PERTURB_KEYS": "0",
    }
    files = {}
    for mode, implementation in IMPLEMENTATIONS.items():
        folded = folded_text(stacks[mode])
        # The folded files retain exact sample counts. All samples have the
        # same period, so the factor converts tooltips to sampled cycles.
        svg = subprocess.run(
            ["perl", str(RENDERER), "--hash", "--width", "1500", "--minwidth", "0",
             "--title", f"{implementation} telemetry | {rate:,} offered records/s",
             "--subtitle", "Measured foreground user-cycle samples across three profiles | Click to zoom",
             "--factor", str(PERIOD), "--countname", "sampled cycles"],
            input=folded, stdout=subprocess.PIPE, check=True, env=environment,
        ).stdout
        files[f"{mode}.folded"] = folded
        files[f"{mode}.svg"] = svg
    return files


def write_outputs(output, files):
    output.mkdir()
    created = []
    try:
        for name, contents in files.items():
            path = output / name
            with path.open("xb") as destination:
                created.append(path)
                destination.write(contents)
    except BaseException:
        for path in created:
            with suppress(OSError):
                path.unlink()
        with suppress(OSError):
            output.rmdir()
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", metavar="profiles.json", type=Path)
    parser.add_argument("output", metavar="NEW_OUTPUT_DIR", type=Path)
    args = parser.parse_args()
    try:
        profiles = read_profiles(args.manifest)
        stacks, summary = collect(args.manifest, profiles)
        files = render(stacks, profiles[0]["rate"])
        files["summary.json"] = (json.dumps(summary, indent=2, sort_keys=True) + "\n").encode("utf-8")
        write_outputs(args.output, files)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()
