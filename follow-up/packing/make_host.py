"""Derive the pinned stock supervisor for single-worker CPU placement."""

import argparse
import hashlib
import os
import tempfile
from pathlib import Path


BASE_SHA256 = "93c3280d7ce64233f4e21379b19d79d20fada77a8169a9f516c57c881b0ca019"
REPLACEMENTS = (
    (b"def target_scheduling(policy, workers):",
     b"def target_scheduling(policy, workers, cpu):"),
    (b"cpus = [4] if workers == 1 else [4, 5, 6, 7]", b"cpus = [cpu]"),
    (b"target_scheduling(a.foreground_policy, a.threads)",
     b"target_scheduling(a.foreground_policy, a.threads, a.cpu)"),
    (b"and a.cpu == 4",
     b"and a.cpu in (4, 5, 6, 7) and a.threads == 1 and a.foreground_policy == 'other'"),
)


def generate(base, destination):
    source = base.read_bytes()
    digest = hashlib.sha256(source).hexdigest()
    if digest != BASE_SHA256:
        raise ValueError(f"{base}: SHA-256 mismatch (expected {BASE_SHA256}, got {digest})")
    for anchor, replacement in REPLACEMENTS:
        count = source.count(anchor)
        if count != 1:
            raise ValueError(f"{base}: expected one {anchor!r} anchor, found {count}")
        source = source.replace(anchor, replacement, 1)
    compile(source, str(destination), "exec")

    with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
        staged = Path(directory) / "host_policy.py"
        staged.write_bytes(source)
        # Linking publishes the complete file and fails if the destination exists.
        os.link(staged, destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path, metavar="BASE.py")
    parser.add_argument("destination", type=Path, metavar="NEW.py")
    args = parser.parse_args()
    try:
        generate(args.base, args.destination)
    except (OSError, ValueError, SyntaxError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
