#!/usr/bin/env python3
"""Verify the retained physical-allocation trial artifacts against role mirrors."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile


CHUNK_SIZE = 1024 * 1024
ROLES = ("server", "client")
COUNTERS = ("scheduled", "complete", "failed", "unattempted",
            "verified_pairs", "verified_prefixes")
CLIENT_FILES = {
    "client/requests.csv": ("client", "client/requests.csv"),
    "client/summary.json": ("client", "client/summary.json"),
    "client-resource.txt": ("client", "client-resource.txt"),
}
STUDY_FILES = {
    **CLIENT_FILES,
    "server/server.log": ("server", "server/server.log"),
    "server/host.json": ("server", "server/host.json"),
}
CONTROL_FILES = {
    **CLIENT_FILES,
    "peer/server.log": ("server", "server.log"),
    "peer/summary.json": ("server", "peer/summary.json"),
}


def is_component(value):
    return (isinstance(value, str) and value not in ("", ".", "..")
            and all(c not in value for c in ("/", "\\", "\0")))


def input_path(root, relative, *, directory=False, optional=False):
    """Check each local component before descending into the retained tree."""
    parts = Path(relative).parts
    path = root
    for index, part in enumerate(parts):
        path = path / part
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            if optional:
                return None
            raise
        want_directory = directory or index < len(parts) - 1
        valid = stat.S_ISDIR(mode) if want_directory else stat.S_ISREG(mode)
        if not valid:
            expected = "a directory" if want_directory else "a regular file"
            raise ValueError(f"{path}: expected {expected} without a symlink")
    return path


def json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def read_json(root, relative):
    path = input_path(root, relative)
    with path.open(encoding="utf-8") as stream:
        try:
            data = json.load(stream, object_pairs_hook=json_object)
        except ValueError as exc:
            raise ValueError(f"{path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return data


def placement_roots(evening):
    placement = read_json(evening, "placement.json")
    roots = {}
    for role in ROLES:
        entry = placement.get(role)
        root = entry.get("root") if isinstance(entry, dict) else None
        if (not isinstance(root, str) or not root.startswith("/")
                or not all(is_component(part) for part in root[1:].split("/"))):
            raise ValueError(f"placement.json: invalid {role} root")
        roots[role] = root
    roots["server-profile"] = roots["server"] + "-profile"
    if len(set(roots.values())) != len(roots):
        raise ValueError("placement.json: role roots must be distinct")
    if "server-profile" in placement:
        entry = placement["server-profile"]
        if not isinstance(entry, dict) or entry.get("root") != roots["server-profile"]:
            raise ValueError("placement.json: invalid server-profile root")
    return roots


def schedule_ids(group, controls):
    filename = "schedule.json" if controls else "study.json"
    field = "order" if controls else "cases"
    source = read_json(group, filename).get(field)
    if not isinstance(source, list):
        raise ValueError(f"{group / filename}: expected a list for {field}")
    ids = []
    seen = set()
    for case in source:
        ident = case
        if not controls:
            ident = case.get("id") if isinstance(case, dict) else None
        if not is_component(ident) or ident in seen:
            raise ValueError(f"{group / filename}: invalid or duplicate case ID {ident!r}")
        ids.append(ident)
        seen.add(ident)
    return ids


def trial_locations(config_path, config, roots, ident, controls):
    key = config.get("study_key")
    if not is_component(key):
        raise ValueError(f"{config_path}: invalid or missing configured study_key")

    locations = {}
    for role in ROLES:
        configured_root = config.get(f"{role}_root")
        variant = role
        if role == "server" and configured_root == roots["server-profile"]:
            variant = "server-profile"
        if configured_root != roots[variant]:
            raise ValueError(f"{config_path}: unauthorized {role} root {configured_root!r}")
        relative = f"controls/{key}/{role}" if controls else f"runs/{key}/{role}/{ident}"
        locations[role] = (f"{configured_root}/{relative}", f"mirrors/{variant}/{relative}")
    return locations


def verify_plan(receipt, plan, key, ident, controls, locations):
    if not isinstance(plan, dict):
        raise ValueError(f"{receipt}: missing plan")
    if (not controls or "id" in plan) and plan.get("id") != ident:
        raise ValueError(f"{receipt}: plan ID must match scheduled case {ident!r}")
    if (controls or "study_key" in plan) and plan.get("study_key") != key:
        raise ValueError(f"{receipt}: plan study_key must match configuration {key!r}")
    endpoints = plan.get("endpoints")
    if not isinstance(endpoints, dict) or set(endpoints) != set(ROLES):
        raise ValueError(f"{receipt}: expected server and client endpoints")

    for role, (remote_dir, _) in locations.items():
        endpoint = endpoints[role]
        if not isinstance(endpoint, dict) or endpoint.get("run_dir") != remote_dir:
            raise ValueError(f"{receipt}: expected {role} run_dir {remote_dir!r}")


def verify_artifact(primary, mirror, expected, prefix):
    if not isinstance(expected, dict):
        raise ValueError(f"{primary}: missing artifact size and SHA-256")
    size = expected.get("bytes")
    sha256 = expected.get("sha256")
    if (type(size) is not int or size < 0 or not isinstance(sha256, str)
            or re.fullmatch(r"[0-9a-fA-F]{64}", sha256) is None):
        raise ValueError(f"{primary}: invalid artifact size or SHA-256")

    digest = hashlib.sha256()
    with primary.open("rb") as original, mirror.open("rb") as copy:
        primary_stat = os.fstat(original.fileno())
        mirror_stat = os.fstat(copy.fileno())
        if os.path.samestat(primary_stat, mirror_stat):
            raise ValueError(f"{mirror}: mirror and producer are the same file")
        if primary_stat.st_size != size:
            raise ValueError(f"{primary}: size does not match the receipt")
        if mirror_stat.st_size < size or (not prefix and mirror_stat.st_size != size):
            raise ValueError(f"{mirror}: size does not match the receipt")

        # Matching bytes establish the same digest over the full copy or prefix.
        remaining = size
        while remaining:
            count = min(remaining, CHUNK_SIZE)
            block = original.read(count)
            if len(block) != count:
                raise ValueError(f"{primary}: shortened while reading")
            if copy.read(count) != block:
                raise ValueError(f"{mirror}: bytes differ from {primary}")
            digest.update(block)
            remaining -= count
        if original.read(1):
            raise ValueError(f"{primary}: grew while reading")
        if not prefix and copy.read(1):
            raise ValueError(f"{mirror}: grew while reading")
    if digest.hexdigest() != sha256.lower():
        raise ValueError(f"{primary}: SHA-256 does not match the receipt")


def verify_run(evening, run, key, locations, ident, controls, counts):
    execution = read_json(run, "execution.json")
    if not controls and read_json(run, "case.json").get("id") != ident:
        raise ValueError(f"{run / 'case.json'}: ID must match scheduled case {ident!r}")
    if not isinstance(execution.get("finished_at"), str) or not execution["finished_at"].strip():
        raise ValueError(f"{run}: controller receipt is unfinished")
    complete = execution.get("complete")
    artifacts = execution.get("artifacts")
    receipt = run / "execution.json"
    if type(complete) is not bool or not isinstance(artifacts, dict):
        raise ValueError(f"{receipt}: expected a complete flag and artifact map")
    verify_plan(receipt, execution.get("plan"), key, ident, controls, locations)

    required = CONTROL_FILES if controls else STUDY_FILES
    allowed = dict(required)
    if controls and not complete:
        allowed.update({name + ".partial": location for name, location in required.items()})
    unknown = artifacts.keys() - allowed.keys()
    if unknown:
        raise ValueError(f"{receipt}: unknown artifact paths {sorted(unknown)!r}")
    missing = required.keys() - artifacts.keys() if complete else set()
    if missing:
        raise ValueError(f"{receipt}: complete case is missing artifacts {sorted(missing)!r}")
    for name in allowed.keys() - artifacts.keys():
        existing = input_path(run, name, optional=True)
        if existing is None:
            continue
        # A failed peer fetch opens its staging file before cat. The producer
        # explicitly omits zero-byte failed transfers from its artifact map.
        if controls and not complete and name.endswith(".partial") and existing.stat().st_size == 0:
            continue
        raise ValueError(f"{receipt}: existing artifact {name!r} is undeclared")

    for name, expected in artifacts.items():
        role, mirror_name = allowed[name]
        _, mirror_dir = locations[role]
        primary = input_path(run, name)
        mirror = input_path(evening, f"{mirror_dir}/{mirror_name}")
        prefix = name.endswith(".partial")
        verify_artifact(primary, mirror, expected, prefix)
        counts["verified_prefixes" if prefix else "verified_pairs"] += 1
    return complete


def verify_group(evening, group, roots, controls, claimed):
    ids = schedule_ids(group, controls)
    counts = dict.fromkeys(COUNTERS, 0)
    counts["scheduled"] = len(ids)
    failed = []
    unattempted = []

    runs = input_path(group, "runs", directory=True, optional=True)
    if runs is not None:
        scheduled = set(ids)
        for child in runs.iterdir():
            if child.name not in scheduled and (child.is_symlink() or child.is_dir()):
                raise ValueError(f"{child}: run directory has no scheduled case")

    deployment = None
    for ident in ids:
        config_name = f"configs/{ident}.json" if controls else "deployment.json"
        if controls:
            config = read_json(group, config_name)
        else:
            if deployment is None:
                deployment = read_json(group, config_name)
            config = deployment
        locations = trial_locations(group / config_name, config, roots, ident, controls)
        for role, (remote_dir, mirror_dir) in locations.items():
            mirror = input_path(evening, mirror_dir, directory=True, optional=True)
            keys = [(role, remote_dir)]
            if mirror is not None:
                info = mirror.stat()
                keys.append((info.st_dev, info.st_ino))
            for claim in keys:
                if claim in claimed:
                    raise ValueError(f"{group}/{ident}: mirror already claimed by {claimed[claim]}")
                claimed[claim] = f"{group.name}/{ident}"
        run = input_path(group, f"runs/{ident}", directory=True, optional=True)
        if run is None:
            for _, mirror_dir in locations.values():
                mirror = input_path(evening, mirror_dir, directory=True, optional=True)
                if mirror is not None:
                    raise ValueError(f"{group / 'runs' / ident}: missing run with evidence in {mirror}")
            counts["unattempted"] += 1
            unattempted.append(ident)
            continue
        if verify_run(evening, run, config["study_key"], locations, ident, controls, counts):
            counts["complete"] += 1
        else:
            counts["failed"] += 1
            failed.append(ident)
    return {**counts, "failed_ids": failed, "unattempted_ids": unattempted}


def verify_evening(evening):
    roots = placement_roots(evening)
    totals = dict.fromkeys(COUNTERS, 0)
    claimed = {}
    report = {"totals": totals, "studies": {}, "controls": {}}
    for kind, manifest in (("studies", "study.json"), ("controls", "schedule.json")):
        container = input_path(evening, kind, directory=True, optional=True)
        if container is None:
            continue
        for group in sorted(container.iterdir()):
            if group.is_symlink():
                raise ValueError(f"{group}: unexpected symlink")
            if not group.is_dir():
                continue
            if input_path(group, manifest, optional=True) is None:
                if input_path(group, "runs", directory=True, optional=True) is not None:
                    raise ValueError(f"{group / manifest}: missing schedule for runs directory")
                continue
            counts = verify_group(evening, group, roots, controls=kind == "controls", claimed=claimed)
            report[kind][group.name] = counts
            for counter in COUNTERS:
                totals[counter] += counts[counter]
    return report


def report_path(evening, requested):
    parent = requested.parent.resolve(strict=True)
    output = parent / requested.name
    if os.path.lexists(output):
        raise FileExistsError(f"{output}: output already exists")
    for kind in ("studies", "controls", "mirrors"):
        tree = evening / kind
        # Directory identity also covers aliases on case-insensitive filesystems.
        if tree.is_dir() and any(
            tree.samefile(directory) for directory in (parent, *parent.parents)
        ):
            raise ValueError(f"{output}: output must be outside {tree}")
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evening", type=Path, metavar="EVENING")
    parser.add_argument("--output", type=Path, required=True, metavar="FRESH.json")
    args = parser.parse_args()

    try:
        evening = args.evening.resolve(strict=True)
        output = report_path(evening, args.output)
        report = verify_evening(evening)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=output.parent
        ) as stream:
            json.dump(report, stream, indent=2)
            stream.write("\n")
            stream.flush()
            # Publish the finished report without replacing any existing path.
            os.link(stream.name, output)
    except (OSError, ValueError) as exc:
        print(f"{parser.prog}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
