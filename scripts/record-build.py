#!/usr/bin/env python3
"""Record local Junction build evidence without installing or contacting services."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output_directory", type=Path)
    args = parser.parse_args()
    source, output = args.source.resolve(), args.output_directory.resolve()
    if not source.is_dir() or not (source / ".git").exists():
        parser.error("SOURCE must be a Junction Git checkout")
    if (output / "metadata.json").exists():
        parser.error("OUTPUT_DIRECTORY already contains metadata.json; choose a new directory")
    output.mkdir(parents=True, exist_ok=True)
    environment = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_PAGER="cat")

    def run(command, cwd=source):
        result = {"command": [str(part) for part in command]}
        try:
            proc = subprocess.run(result["command"], cwd=cwd, env=environment,
                                  capture_output=True, text=True, errors="replace", timeout=60)
            result.update(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)
        except (OSError, subprocess.TimeoutExpired) as exc:
            result.update(returncode=None, error=str(exc))
        return result

    def git(cwd):
        record = {name: run(["git", *command], cwd) for name, command in {
            "head": ["rev-parse", "HEAD"], "tree": ["rev-parse", "HEAD^{tree}"],
            "status": ["status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none"],
        }.items()}
        diff = run(["git", "diff", "HEAD", "--binary", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none"], cwd)
        if diff.get("stdout"):
            relative = Path("root.patch") if cwd == source else cwd.relative_to(source) / "tracked.patch"
            target = output / "diffs" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(diff.pop("stdout"))
            diff["file"] = str(target.relative_to(output))
        record["tracked_diff"] = diff
        return record

    metadata = {"recorded_at_utc": datetime.now(timezone.utc).isoformat(), "source": str(source),
                "scope": "Local evidence only; untracked files are listed, not generally snapshotted.",
                "git": git(source), "submodules": {}, "host": {}, "tools": {}, "files": {}, "binaries": {}}
    status = run(["git", "submodule", "status", "--recursive"])
    metadata["recursive_submodule_status"] = status
    for line in status.get("stdout", "").splitlines():
        match = re.match(r"^[ +\-U][0-9a-f]+ (.+?)(?: \(.+\))?$", line)
        if not match:
            continue
        relative = match.group(1)
        directory = (source / relative).resolve()
        initialized = source in directory.parents and (directory / ".git").exists()
        metadata["submodules"][relative] = git(directory) if initialized else {"initialized": False}
    corrosion = source / "build/_deps/corrosion-src"
    googletest = source / "build/_deps/googletest-src"
    metadata["fetched_dependencies"] = {
        "corrosion": git(corrosion) if (corrosion / ".git").exists() else {"missing_git_checkout": True},
        "googletest": git(googletest) if (googletest / ".git").exists() else {"missing_git_checkout": True},
    }

    for name, command in {"uname": ["uname", "-a"], "cpu": ["lscpu"],
                          "memory": ["free", "-b"], "disk": ["df", "-Pk", str(source)]}.items():
        metadata["host"][name] = run(command)
    metadata["host"]["packages"] = run(["dpkg-query", "-W", "-f=${binary:Package}\t${Version}\n"]) if sys.platform.startswith("linux") else {"not_applicable": "Not Linux"}
    for name in ("/etc/os-release", "/proc/meminfo"):
        path = Path(name)
        metadata["host"][name] = {"contents": path.read_text()} if path.is_file() else {"missing": True}
    for name in ("gcc", "g++", "gcc-12", "g++-12", "gcc-13", "g++-13", "cmake", "rustup"):
        metadata["tools"][name] = run([name, "--version"])
    metadata["tools"]["repository_cmake"] = run([source / "bin/bin/cmake", "--version"])
    # Resolve proxies without running rustc/cargo shims, which can install toolchains.
    for name in ("rustc", "cargo"):
        if shutil.which("rustup"):
            resolved = run(["rustup", "which", name])
            metadata["tools"][name + "_resolution"] = resolved
            path = resolved.get("stdout", "").strip()
            metadata["tools"][name] = run([path, "--version"]) if resolved.get("returncode") == 0 and path else {"unavailable": True}
        else:
            metadata["tools"][name] = run([name, "--version"])

    candidates = set(source.glob("build*/CMakeCache.txt")) | set(source.glob("build*/compile_commands.json"))
    candidates.update(source.glob("**/Cargo.lock"))
    candidates.add(source / "lib/caladan/build/config")
    for path in sorted(candidates):
        if not path.is_file() or output == path or output in path.parents or ".git" in path.relative_to(source).parts:
            continue
        relative = path.relative_to(source)
        target = output / "files" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copyfile(path, target)
            metadata["files"][str(relative)] = {"copy": str(target.relative_to(output)), "sha256": hashlib.sha256(target.read_bytes()).hexdigest()}
            if path.name == "CMakeCache.txt":
                for language, compiler in re.findall(r"^CMAKE_(C|CXX)_COMPILER:[^=]+=(.+)$", path.read_text(), re.M):
                    metadata["tools"][str(relative) + ":" + language] = run([compiler, "--version"])
        except OSError as exc:
            metadata["files"][str(relative)] = {"error": str(exc)}

    for relative in ("build/junction/junction_run", "lib/caladan/iokerneld", "install/bin/ld.so", "install/lib/libc.so.6",
                     "install/lib/ld-linux-x86-64.so.2", "install/lib64/ld-linux-x86-64.so.2"):
        path = source / relative
        if not path.is_file():
            metadata["binaries"][relative] = {"missing": True}
            continue
        try:
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            metadata["binaries"][relative] = {"bytes": path.stat().st_size, "sha256": digest.hexdigest()}
        except OSError as exc:
            metadata["binaries"][relative] = {"error": str(exc)}
    with (output / "metadata.json").open("x") as stream:
        json.dump(metadata, stream, indent=2)
        stream.write("\n")
    print(output / "metadata.json")


if __name__ == "__main__":
    main()
