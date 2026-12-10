"""Reconstruct the native source from the published patch and check its manifest."""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile


def sha(data):
    return hashlib.sha256(data).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="local Git clone containing the pinned commit")
    parser.add_argument("--core", action="store_true", help="also run the portable sanitizer tests")
    parser.add_argument("--measured", action="store_true",
                        help="verify the original published nine-file edition used in physical measurements")
    args = parser.parse_args()
    project = Path(__file__).resolve().parents[1]
    edition = "wait-recv-v1" if args.measured else "wait-recv-v1.1"
    patch = project / "patches/junction" / (edition + ".patch")
    manifest = json.loads(patch.with_suffix(".json").read_text())
    locked = json.loads((project / "junction.lock.json").read_text())["junction"]["commit"]
    assert manifest["base_revision"] == locked
    assert sha(patch.read_bytes()) == manifest["patch_sha256"]
    with tempfile.TemporaryDirectory(prefix="wait-recv-reconstruct-") as tmp:
        source = Path(tmp) / "source"
        subprocess.run(["git", "clone", "-q", "--local", "--no-checkout",
                        str(args.source.resolve()), str(source)], check=True)
        git = ["git", "-C", str(source)]
        subprocess.run([*git, "checkout", "-q", "--detach", locked], check=True)
        subprocess.run([*git, "apply", "--whitespace=nowarn", "--check", str(patch)], check=True)
        subprocess.run([*git, "apply", "--whitespace=nowarn", str(patch)], check=True)
        # Only the reconstructed fixture's index changes.
        subprocess.run([*git, "add", "-N", "--", *manifest["files"]], check=True)
        actual = subprocess.check_output([*git, "diff", "--binary", "--ignore-submodules=all", "HEAD"])
        assert actual == patch.read_bytes()
        changed = subprocess.check_output([*git, "diff", "--name-only", "HEAD"], text=True)
        assert set(changed.splitlines()) == set(manifest["files"])
        for name, wanted in manifest["files"].items():
            assert sha((source / name).read_bytes()) == wanted, name
        if args.core:
            exe = Path(tmp) / "core-test"
            subprocess.run(["clang++", "-std=c++20", "-Wall", "-Wextra", "-Werror",
                            "-pedantic", "-fsanitize=address,undefined", "-fno-omit-frame-pointer",
                            "-I", str(source), str(source / "junction/net/wait_recv_core_test.cc"),
                            "-o", str(exe)], check=True)
            subprocess.run([str(exe)], check=True)
    print(f"Verified complete patch {manifest['patch_sha256']} and {len(manifest['files'])} files.")


if __name__ == "__main__":
    main()
