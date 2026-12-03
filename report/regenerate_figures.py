#!/usr/bin/env python3
"""Regenerate report figures from an explicit manifest of raw studies."""

import argparse
import ctypes
import csv
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Optional


REPORT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = REPORT_DIR.parent


@dataclass(frozen=True)
class Study:
    directory: Path
    paired: bool
    grid: bool
    precision_reference: Optional[str]


def json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def load_studies(manifest, data_root):
    document = json.loads(manifest.read_text(encoding="utf-8"), object_pairs_hook=json_object)
    if (not isinstance(document, dict) or document.keys() != {"studies"}
            or not isinstance(document["studies"], list) or not document["studies"]):
        raise ValueError("manifest must contain a nonempty studies list")

    root = data_root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"data root is not a directory: {root}")

    required_fields = {"name", "data", "paired"}
    allowed_fields = required_fields | {"grid", "precision_reference"}
    studies = {}
    outputs = set()
    raw_directories = set()
    for position, entry in enumerate(document["studies"], start=1):
        if not isinstance(entry, dict) or not required_fields <= entry.keys() <= allowed_fields:
            raise ValueError(f"study {position}: expected name, data, paired, "
                             "with optional grid and precision_reference")
        name, relative, paired = (entry[key] for key in ("name", "data", "paired"))
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", name)
                or name.endswith(".")):
            raise ValueError(f"study {position}: unsafe name {name!r}")
        if type(paired) is not bool:
            raise ValueError(f"study {name!r}: paired must be a JSON boolean")

        grid = entry.get("grid", False)
        if type(grid) is not bool or (grid and paired):
            raise ValueError(f"study {name!r}: grid must be boolean and cannot select a paired plot")

        reference = entry.get("precision_reference")
        if "precision_reference" in entry:
            if not isinstance(reference, str) or not reference:
                raise ValueError(f"study {name!r}: precision_reference must be a nonempty study name")
            if paired or grid:
                raise ValueError(f"study {name!r}: precision_reference requires paired and grid to be false")

        study_outputs = {name.casefold()}
        if grid:
            study_outputs.add(f"{name}-grid.pdf".casefold())
        if paired:
            study_outputs.add(f"{name}-paired.pdf".casefold())
        if reference is not None:
            study_outputs.add(f"{name}-periods.pdf".casefold())
        if outputs & study_outputs:
            raise ValueError(f"study {name!r}: duplicate name or conflicting output path")
        outputs.update(study_outputs)

        if (not isinstance(relative, str) or not relative.strip()
                or any(char in "\\:" or ord(char) < 32 or ord(char) == 127 for char in relative)):
            raise ValueError(f"study {name!r}: unsafe data path {relative!r}")
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"study {name!r}: unsafe data path {relative!r}")
        study_dir = (root / path).resolve(strict=True)
        if root not in study_dir.parents:
            raise ValueError(f"study {name!r}: data path must resolve inside {root}")

        info = study_dir.stat()
        metadata = study_dir / "study.json"
        if not stat.S_ISDIR(info.st_mode) or metadata.is_symlink() or not metadata.is_file():
            raise ValueError(f"study {name!r}: expected a directory with a regular study.json")
        identity = (info.st_dev, info.st_ino)
        if identity in raw_directories:
            raise ValueError(f"study {name!r}: duplicate raw directory {study_dir}")
        raw_directories.add(identity)
        studies[name] = Study(study_dir, paired, grid, reference)

    for name, study in studies.items():
        reference = study.precision_reference
        if reference is None:
            continue
        original = studies.get(reference)
        if reference == name or original is None or not original.paired or original.grid:
            raise ValueError(f"study {name!r}: precision_reference {reference!r} "
                             "must name a distinct declared paired, non-grid study")
    return studies


def publish(stage, destination):
    # POSIX rename can replace an empty directory created after the initial check.
    if os.name == "nt":
        stage.rename(destination)
        return

    libc = ctypes.CDLL(None, use_errno=True)
    source, target = os.fsencode(stage), os.fsencode(destination)
    try:
        if sys.platform == "darwin":
            rename = libc.renamex_np
            rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
            result = rename(source, target, 0x04)  # RENAME_EXCL
        elif sys.platform == "linux":
            rename = libc.renameat2
            rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                               ctypes.c_char_p, ctypes.c_uint)
            at_fdcwd = -100
            result = rename(at_fdcwd, source, at_fdcwd, target, 1)  # RENAME_NOREPLACE
        else:
            raise OSError(f"exclusive directory rename is unavailable on {sys.platform}")
    except AttributeError as error:
        raise OSError(f"exclusive directory rename is unavailable on {sys.platform}") from error
    if result != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(destination))


def run(script, *args, workspace, env):
    command = [sys.executable, str(script), *(str(arg) for arg in args)]
    print(shlex.join(command), flush=True)
    subprocess.run(command, cwd=workspace, env=env, check=True)


def verify_queue_steering(study, runs_csv):
    """Tie the figure label to each valid guest's selected NIC and queues."""
    deployment = json.loads((study / "deployment.json").read_text())
    config = deployment["server_config"]
    if Path(config).name != "directpath-qs.config":
        raise ValueError("physical figure requires the queue-steering deployment")
    pair = study.parent.parent
    placement = json.loads((pair / "placement.json").read_text())
    bdf = placement["server"]["bdf"]
    expected = (f"loading configuration from '{config}'", "directpath enabled",
                f"directpath: using pci address from iokernel: {bdf}",
                "directpath_init: selected queue steering mode")
    with runs_csv.open(newline="") as stream:
        for row in csv.DictReader(stream):
            if row["valid"] != "True":
                continue
            case = row["id"]
            log = (study / "runs" / case / "server/server.log").read_bytes()
            witness = json.loads((study / "directpath-witness" / case / "guest.json").read_text())
            if (witness["study"] != study.name or witness["case"] != case
                    or witness["server_log_sha256"] != hashlib.sha256(log).hexdigest()
                    or b"WARNING: DIRECTPATH DISABLED" in log
                    or any(log.count(marker.encode()) != 1 for marker in expected)):
                raise ValueError(f"{case}: queue-steering evidence does not match the raw guest log")


def stage_precision_repeat(study, analysis, repeat):
    staged_analysis = repeat / "analysis"
    staged_analysis.mkdir(parents=True)
    for filename in ("study.json", "client-library.json"):
        source = study / filename
        if source.is_symlink() or not source.is_file():
            raise ValueError(f"{study}: expected a regular {filename}")
        shutil.copyfile(source, repeat / filename)
    for filename in ("runs.csv", "paired.csv"):
        shutil.copyfile(analysis / filename, staged_analysis / filename)


def regenerate(studies, destination):
    with TemporaryDirectory(dir=destination.parent, prefix=".regenerate-figures-") as directory:
        workspace = Path(directory)
        stage = workspace / "figures"
        stage.mkdir()
        env = os.environ.copy()
        env.pop("MATPLOTLIBRC", None)
        env["MPLCONFIGDIR"] = str(workspace / "matplotlib")
        # Matplotlib uses this value for the PDF creation date.
        env["SOURCE_DATE_EPOCH"] = "0"

        for name, entry in studies.items():
            run(PROJECT_ROOT / "benchmark" / "analyze.py", entry.directory, "--output", stage / name,
                workspace=workspace, env=env)

        for name, entry in studies.items():
            study, analysis = entry.directory, stage / name
            if entry.paired:
                purpose = json.loads((study / "study.json").read_text()).get("purpose")
                plotter = REPORT_DIR / "plot_paired_pilot.py"
                if purpose == "performance":
                    verify_queue_steering(study, analysis / "runs.csv")
                    plotter = REPORT_DIR / "plot_physical_precision.py"
                run(plotter, analysis / "paired.csv",
                    stage / f"{name}-paired.pdf", workspace=workspace, env=env)
            if entry.grid:
                verify_queue_steering(study, analysis / "runs.csv")
                run(REPORT_DIR / "plot_physical_grid.py", analysis / "summary.csv",
                    stage / f"{name}-grid.pdf", workspace=workspace, env=env)
            reference = entry.precision_reference
            if reference is not None:
                original_analysis = stage / reference
                verify_queue_steering(studies[reference].directory, original_analysis / "runs.csv")
                verify_queue_steering(study, analysis / "runs.csv")
                repeat = workspace / "precision-periods" / name
                stage_precision_repeat(study, analysis, repeat)
                run(REPORT_DIR / "plot_precision_periods.py", original_analysis / "paired.csv",
                    repeat, stage / f"{name}-periods.pdf", workspace=workspace, env=env)
        publish(stage, destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True, help="root of the raw study directories")
    parser.add_argument("--manifest", type=Path, default=REPORT_DIR / "figure-studies.json",
                        help="JSON study list (default: adjacent figure-studies.json)")
    parser.add_argument("--output", type=Path, required=True, help="new output directory in an existing parent")
    args = parser.parse_args()

    try:
        destination = args.output.parent.resolve(strict=True) / args.output.name
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(f"output already exists: {destination}")
        studies = load_studies(args.manifest, args.data_root)
        for entry in studies.values():
            study = entry.directory
            if any(parent.samefile(study) for parent in destination.parents):
                raise ValueError(f"output would modify a raw study: {study}")
        regenerate(studies, destination)
    except subprocess.CalledProcessError as error:
        status = error.returncode if error.returncode > 0 else 128 - error.returncode
        parser.exit(status, f"{parser.prog}: {Path(error.cmd[1]).name} exited with status {error.returncode}\n")
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    except KeyboardInterrupt:
        parser.exit(130, f"{parser.prog}: interrupted\n")
    print(f"Wrote report figures to {destination}")


if __name__ == "__main__":
    main()
