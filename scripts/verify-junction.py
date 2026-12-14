#!/usr/bin/env python3
"""Verify pinned Junction sources, including official installer patch trees."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("lock", type=Path)
    parser.add_argument("--installed", action="store_true")
    args = parser.parse_args()
    source = args.source.resolve()
    lock = json.loads(args.lock.read_text())
    environment = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_PAGER="cat")
    environment.pop("GIT_INDEX_FILE", None)

    def git(path, *command, env=None):
        result = subprocess.run(["git", "-C", str(path), *command], env=env or environment,
                                capture_output=True, text=True, errors="replace", timeout=60)
        if result.returncode:
            raise RuntimeError(f"{path}: git {' '.join(command)} failed: {result.stderr.strip()}")
        return result.stdout.rstrip("\n")

    def require(condition, message):
        if not condition:
            raise RuntimeError(message)

    def clean(path):
        require(not git(path, "status", "--porcelain=v1", "--untracked-files=no", "--ignore-submodules=all"),
                f"Tracked source changes in {path}; preserve them before continuing.")

    def verify_patched_tree(directory, relative, base, patches):
        with tempfile.TemporaryDirectory(prefix="junction-verify-") as temp:
            index_env = dict(environment, GIT_INDEX_FILE=str(Path(temp) / "index"))
            git(directory, "read-tree", base, env=index_env)
            for patch in patches:
                git(directory, "apply", "--cached", "--whitespace=nowarn", str(patch), env=index_env)
            expected_tree = git(directory, "write-tree", env=index_env)
        require(git(directory, "rev-parse", "HEAD^{tree}") == expected_tree,
                f"Installed {relative} tree differs from the pinned base plus official patches.")

    require(git(source, "rev-parse", "HEAD") == lock["junction"]["commit"], "Root HEAD differs from lock.")
    require(git(source, "rev-parse", "HEAD^{tree}") == lock["junction"]["tree"], "Root tree differs from lock.")
    clean(source)
    patch_files = {}
    for name, spec in lock["patch_sets"].items():
        paths = sorted((source / spec["path"]).iterdir())
        require(all(path.is_file() for path in paths), f"Unexpected non-file in {name} patch set.")
        digest = hashlib.sha256()
        for path in paths:
            digest.update(path.name.encode() + b"\0" + path.read_bytes())
        require(len(paths) == spec["count"] and digest.hexdigest() == spec["sha256"],
                f"Patch set {name} differs from lock.")
        patch_files[name] = paths

    patched = set()
    uninitialized = set()
    for spec in lock["submodules"]:
        relative, base = spec["path"], spec["commit"]
        directory = source / relative
        if not (directory / ".git").exists():
            require(not args.installed, f"Required submodule is uninitialized: {relative}")
            uninitialized.add(relative)
            continue
        clean(directory)
        name = Path(relative).name
        if args.installed and name in ("caladan", "glibc"):
            verify_patched_tree(directory, relative, base, patch_files[name])
            patched.add(relative)
            if name == "caladan":
                for nested, patch_name in (("rdma-core", "rdma-core"), ("dpdk", "dpdk"), ("deps/pcm", "pcm")):
                    nested_relative = str(Path(relative) / nested)
                    nested_directory = directory / nested
                    require((nested_directory / ".git").exists(),
                            f"Required submodule is uninitialized: {nested_relative}")
                    clean(nested_directory)
                    gitlink = git(directory, "ls-tree", "HEAD", "--", nested).split(maxsplit=3)
                    require(len(gitlink) == 4 and gitlink[:2] == ["160000", "commit"] and gitlink[3] == nested,
                            f"Expected nested submodule gitlink is missing: {nested_relative}")
                    patch_directory = f"build/patches/{patch_name}"
                    nested_patches = sorted(git(directory, "ls-tree", "-r", "--name-only", "HEAD", "--",
                                                patch_directory).splitlines())
                    require(nested_patches and all(Path(patch).parent == Path(patch_directory) for patch in nested_patches),
                            f"Expected official nested patch set is missing or invalid: {nested_relative}")
                    official_patches = [directory / patch for patch in nested_patches]
                    actual_patches = sorted((directory / patch_directory).iterdir())
                    require(actual_patches == official_patches
                            and all(patch.is_file() and not patch.is_symlink() for patch in actual_patches),
                            f"Official nested patch set differs from the verified Caladan tree: {nested_relative}")
                    verify_patched_tree(nested_directory, nested_relative, gitlink[2],
                                        official_patches)
                    patched.add(nested_relative)
        else:
            require(git(directory, "rev-parse", "HEAD") == base, f"Unexpected submodule HEAD: {relative}")
            require(git(directory, "rev-parse", "HEAD^{tree}") == git(directory, "rev-parse", base + "^{tree}"),
                    f"Unexpected submodule tree: {relative}")

    for line in git(source, "submodule", "status", "--recursive").splitlines():
        match = re.match(r"^([ +\-U])[0-9a-f]+ (.+?)(?: \(.+\))?$", line)
        require(match is not None, f"Unrecognized submodule status: {line}")
        state, relative = match.groups()
        require(state == " " or (state == "+" and relative in patched)
                or (state == "-" and relative in uninitialized),
                f"Recursive submodule revision is not pinned/initialized: {line}")
        if state != "-":
            clean(source / relative)
    corrosion = source / "build/_deps/corrosion-src"
    if (corrosion / ".git").exists():
        require(git(corrosion, "rev-parse", "HEAD") == lock["external_dependencies"]["corrosion"]["resolved_commit"],
                "Fetched Corrosion revision differs from lock.")
        clean(corrosion)
    print(f"Verified {'installed patch trees' if args.installed else 'pre-install sources'}: {lock['junction']['commit']}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(f"Verification failed: {error}", file=sys.stderr)
        sys.exit(1)
