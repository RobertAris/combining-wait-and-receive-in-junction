"""Rebuild the four paper figures and typeset the paper from raw inputs and the grid summary."""
import argparse
import filecmp
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile

from restore_inputs import load_manifests

ECHO = Path("artifacts/cloudlab-2026-12-13-echo-shapes")
CACHE = Path("artifacts/cloudlab-2026-12-12")
ECHO_FIGURES = ECHO / "analysis/final/figures"
CACHE_FIGURES = CACHE / "figures"
GRID_SUMMARY = Path("artifacts/echo-grid/summary.csv")
GRID_FIGURE = Path("report/figures/qs-grid-grid.pdf")
FIGURES = {
    "primary-loop-savings": ECHO_FIGURES,
    "memcached-load-curves": CACHE_FIGURES,
    "memcached-transmit-stacks": CACHE_FIGURES,
}


def digest(path):
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def prepare_archive_layout(checkout):
    # The release archives use the historical paths, and restore requires real directories.
    artifacts = checkout / "artifacts"
    if not stat.S_ISDIR(artifacts.lstat().st_mode):
        raise ValueError(f"expected a real artifacts directory: {artifacts}")
    studies = (
        (artifacts / "echo-bursts", checkout / ECHO),
        (artifacts / "memcached-load", checkout / CACHE),
    )
    for public, historical in studies:
        if not stat.S_ISDIR(public.lstat().st_mode):
            raise ValueError(f"expected a real study directory: {public}")
        if os.path.lexists(historical):
            raise ValueError(f"historical study path already exists: {historical}")
    for public, historical in studies:
        public.rename(historical)
        public.symlink_to(historical.name, target_is_directory=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("assets", type=Path, help="directory containing the eight release archives")
    parser.add_argument("output", type=Path, help="new directory for figures, paper and checksums")
    parser.add_argument("--revision", metavar="TREEISH", default="HEAD",
                        help="Git commit or tree to replay (default: HEAD)")
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[2]
    assets = args.assets.resolve(strict=True)
    out = args.output.resolve()
    if out.exists():
        parser.error("choose a new output directory")
    git = ["git", "-C", repo]
    try:
        object_id = subprocess.check_output(
            [*git, "rev-parse", "--verify", "--end-of-options", args.revision],
            text=True, stderr=subprocess.PIPE,
        ).strip()
    except subprocess.CalledProcessError:
        parser.error(f"could not resolve Git revision {args.revision!r}")
    # Peel annotated tags and retain the resulting commit or tree ID.
    revision, object_type = subprocess.check_output(
        [*git, "cat-file", "--batch-check=%(objectname) %(objecttype)"],
        input=f"{object_id}^{{}}\n", text=True,
    ).split()
    if object_type not in ("commit", "tree"):
        parser.error(f"Git revision {args.revision!r} must resolve to a commit or tree")
    python = [sys.executable, "-B"]
    env = os.environ.copy()
    env.pop("PYTHONOPTIMIZE", None)
    env["MPLBACKEND"] = "Agg"
    out.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix="junction-paper-") as name:
        work = Path(name).resolve()
        checkout = work / "checkout"
        checkout.mkdir()
        source = work / "source.tar"
        subprocess.run([*git, "archive", "-o", source, revision], check=True)
        subprocess.run(["tar", "-xf", source, "-C", checkout], check=True)
        prepare_archive_layout(checkout)
        # The frozen scheduler verifies both its own bytes and the protocol it read.
        echo_study = checkout / ECHO
        (echo_study / "frozen-protocol.txt").rename(echo_study / "protocol.md")
        helpers = checkout / "report/raw-replay"
        env["PYTHONPATH"] = str(checkout / "evaluation/memcached")

        def run(*command, env=env):
            subprocess.run(command, cwd=checkout, env=env, check=True)

        expected = {
            f"{stem}.{ext}": digest(checkout / directory / f"{stem}.{ext}")
            for stem, directory in FIGURES.items() for ext in ("pdf", "svg")
        }
        expected[GRID_FIGURE.name] = digest(checkout / GRID_FIGURE)
        paper = checkout / "report/wait-recv.pdf"
        expected[paper.name] = digest(paper)
        tables = [checkout / CACHE / "analysis" / n for n in ("held-runs.csv", "paired.json")]
        table_hashes = {p: digest(p) for p in tables}
        # Some release inputs are also tracked for the newer echo study. Only
        # remove exact copies inside this invocation's private Git snapshot.
        _, raw_inputs = load_manifests(helpers)
        for relative, (size, checksum) in raw_inputs.items():
            path = checkout / relative
            if path.resolve() != path:
                raise ValueError(f"non-canonical archived input path: {relative}")
            if path.is_symlink():
                raise ValueError(f"symbolic link at archived input: {relative}")
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_size != size or digest(path) != checksum:
                raise ValueError(f"tracked input disagrees with the raw archive manifest: {relative}")
            path.unlink()
        run(*python, helpers / "restore_inputs.py", assets, checkout)

        plan = work / "physical-plan.json"
        run(*python, ECHO / "ops/freeze_echo.py", "--seeds", ECHO / "preflight/assignment-seeds.json",
            "--decision", ECHO / "release/rate-decision.json", "--output", plan)
        if not filecmp.cmp(plan, checkout / ECHO / "release/physical-plan.json", shallow=False):
            raise ValueError("the frozen physical plan changed")
        scorer = work / "score_rows"
        run("c++", "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror",
            ECHO / "ops/score_rows.cc", "-o", scorer)
        run(*python, helpers / "replay_echo.py", ECHO, scorer, out)
        run(*python, "evaluation/memcached/reduce_runs.py", "--no-diagnostics", "--refresh")
        if any(digest(p) != original for p, original in table_hashes.items()):
            raise ValueError("raw Memcached replay changed the published trial table or paired results")
        run(*python, helpers / "replay_cache_figures.py", out)
        for stem, destination in FIGURES.items():
            for ext in ("pdf", "svg"):
                name = f"{stem}.{ext}"
                if digest(out / name) != expected[name]:
                    raise ValueError(f"rendered bytes differ from the published {name}")
            shutil.copyfile(out / f"{stem}.pdf", checkout / destination / f"{stem}.pdf")

        grid_env = env.copy()
        grid_env.pop("MATPLOTLIBRC", None)
        grid_env["MPLCONFIGDIR"] = str(work / "grid-matplotlib")
        grid_env["SOURCE_DATE_EPOCH"] = "0"
        grid = work / GRID_FIGURE.name
        run(*python, "report/plot_physical_grid.py", GRID_SUMMARY, grid, env=grid_env)
        if not filecmp.cmp(grid, checkout / GRID_FIGURE, shallow=False):
            raise ValueError(f"rendered bytes differ from the published {GRID_FIGURE.name}")
        shutil.copyfile(grid, checkout / GRID_FIGURE)
        shutil.copyfile(grid, out / GRID_FIGURE.name)

        run("make", "-C", "report", "wait-recv")
        if digest(paper) != expected[paper.name]:
            raise ValueError("the typeset paper differs from the published PDF")
        shutil.copyfile(paper, out / paper.name)
        (out / "replay.json").write_text(json.dumps({
            "revision": revision, "sha256": expected,
            "raw_files": 910, "held_echo_trials": 32, "held_memcached_trials": 90,
            "memcached_profiles": 6,
        }, indent=2) + "\n")
        print("Verified all four figures, both trial tables and the typeset paper.", flush=True)


if __name__ == "__main__":
    main()
