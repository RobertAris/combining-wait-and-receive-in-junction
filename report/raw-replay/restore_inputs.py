#!/usr/bin/env python3
"""Verify and restore the paper's raw replay inputs into a checkout."""

import argparse
import csv
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import tarfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


CHUNK_SIZE = 1024 * 1024
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
REGULAR_TYPES = (tarfile.REGTYPE, tarfile.AREGTYPE)
EXTENDED_HEADERS = (
    tarfile.XHDTYPE,
    tarfile.XGLTYPE,
    tarfile.SOLARIS_XHDTYPE,
    tarfile.GNUTYPE_LONGNAME,
)


class RestoreError(Exception):
    pass


@dataclass(frozen=True)
class Asset:
    asset: str
    bytes: int
    sha256: str
    files: int
    source_bytes: int


class StrictTarInfo(tarfile.TarInfo):
    @classmethod
    def fromtarfile(cls, archive):
        try:
            return super().fromtarfile(archive)
        except tarfile.EOFHeaderError:
            raise
        except tarfile.HeaderError as exc:
            # TarFile.next can treat malformed metadata after a valid member as EOF.
            raise tarfile.ReadError(str(exc)) from exc

    @classmethod
    def frombuf(cls, buf, encoding, errors):
        member = super().frombuf(buf, encoding, errors)
        if member.size < 0:
            raise tarfile.ReadError(f"negative size for {member.name!r}")
        if member.type in EXTENDED_HEADERS:
            # tarfile reads each extension header's payload into memory.
            if member.size > CHUNK_SIZE:
                raise tarfile.ReadError("oversized tar extended header")
        elif member.type not in REGULAR_TYPES:
            raise tarfile.ReadError(f"nonregular tar entry {member.name!r} ({member.type!r})")
        return member


def unique_json_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise RestoreError(f"duplicate assets.json key {key!r}")
        obj[key] = value
    return obj


def valid_digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)


def artifact_parts(path):
    parts = path.split("/")
    if (len(parts) < 2 or parts[0] != "artifacts" or "\0" in path
            or any(part in ("", ".", "..") for part in parts)):
        raise RestoreError(f"invalid artifact path {path!r}")
    return parts


def load_manifests(directory):
    with (directory / "assets.json").open(encoding="utf-8") as source:
        document = json.load(source, object_pairs_hook=unique_json_object)
    if not isinstance(document, dict) or document.keys() != {"assets"}:
        raise RestoreError("expected an assets.json object with an 'assets' field")
    if not isinstance(document["assets"], list):
        raise RestoreError("expected an assets.json list of archives")

    assets = {}
    for index, row in enumerate(document["assets"], start=1):
        if not isinstance(row, dict) or row.keys() != Asset.__annotations__.keys():
            raise RestoreError(f"invalid assets.json record {index}")
        asset = Asset(**row)
        name = asset.asset
        if (not isinstance(name, str) or not name.endswith(".tar.zst")
                or "/" in name or "\0" in name):
            raise RestoreError(f"invalid archive filename {name!r}")
        if name in assets:
            raise RestoreError(f"duplicate archive filename {name!r}")
        if (not valid_digest(asset.sha256) or any(
                type(value) is not int or value < 0
                for value in (asset.bytes, asset.files, asset.source_bytes))):
            raise RestoreError(f"invalid size, count or SHA256 for {name!r}")
        assets[name] = asset

    inputs = {}
    with (directory / "inputs.tsv").open(encoding="utf-8", newline="") as source:
        rows = csv.reader(source, delimiter="\t", strict=True)
        if next(rows, None) != ["path", "bytes", "sha256"]:
            raise RestoreError("expected inputs.tsv columns path, bytes, sha256")
        for row in rows:
            if len(row) != 3:
                raise RestoreError(f"invalid inputs.tsv record at line {rows.line_num}")
            path, size, digest = row
            artifact_parts(path)
            if path in inputs:
                raise RestoreError(f"duplicate inputs.tsv path {path!r}")
            if not re.fullmatch(r"[0-9]+", size) or not valid_digest(digest):
                raise RestoreError(f"invalid size or SHA256 for {path!r}")
            inputs[path] = (int(size), digest)

    if (sum(asset.files for asset in assets.values()) != len(inputs)
            or sum(asset.source_bytes for asset in assets.values())
            != sum(size for size, _ in inputs.values())):
        raise RestoreError("assets.json file and source byte totals must match inputs.tsv")
    return assets.values(), inputs


def stream_digest(source, destination=None):
    size = 0
    digest = hashlib.sha256()
    while chunk := source.read(CHUNK_SIZE):
        size += len(chunk)
        digest.update(chunk)
        if destination is not None:
            destination.write(chunk)
    return size, digest.hexdigest()


def verify_bytes(actual, expected):
    size, digest = actual
    expected_size, expected_digest = expected
    if size != expected_size:
        raise RestoreError(f"expected {expected_size} bytes, got {size}")
    if digest != expected_digest:
        raise RestoreError(f"SHA256 mismatch (expected {expected_digest}, got {digest})")


@contextmanager
def destination_directory(checkout_fd, parents):
    # Keep each lookup relative to an already-open directory and refuse symlinks.
    directory_fd = os.dup(checkout_fd)
    try:
        for part in parents:
            try:
                os.mkdir(part, dir_fd=directory_fd)
            except FileExistsError:
                pass
            child_fd = os.open(part, DIRECTORY_FLAGS, dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = child_fd
        yield directory_fd
    finally:
        os.close(directory_fd)


def install_member(archive, member, parts, expected, checkout_fd):
    name = parts[-1]
    with destination_directory(checkout_fd, parts[:-1]) as parent_fd:
        try:
            os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise RestoreError("destination already exists")

        temporary = ".restore-" + secrets.token_hex(16)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        temporary_fd = os.open(temporary, flags, 0o600, dir_fd=parent_fd)
        try:
            with os.fdopen(temporary_fd, "wb") as destination:
                with archive.extractfile(member) as source:
                    verify_bytes(stream_digest(source, destination), expected)

            # A hard link publishes the verified file atomically and fails if
            # a destination appeared while the contents were being copied.
            os.link(temporary, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd,
                    follow_symlinks=False)
        finally:
            os.unlink(temporary, dir_fd=parent_fd)


def restore_tar(stream, asset, inputs, seen, checkout_fd):
    files = 0
    source_bytes = 0
    with tarfile.open(fileobj=stream, mode="r|", tarinfo=StrictTarInfo,
                      bufsize=64 * 1024) as archive:
        for member in archive:
            path = member.name
            try:
                if member.sparse is not None:
                    raise RestoreError("sparse tar entry")
                # tarfile strips trailing slashes from paths supplied by PAX.
                if member.pax_headers.get("path", path) != path:
                    raise RestoreError("noncanonical PAX path")
                parts = artifact_parts(path)
                if path not in inputs:
                    raise RestoreError("undeclared tar entry")
                if path in seen:
                    raise RestoreError("duplicate tar entry")
                expected = inputs[path]
                if member.size != expected[0]:
                    raise RestoreError(f"expected {expected[0]} bytes, header declares {member.size}")

                files += 1
                source_bytes += member.size
                if files > asset.files or source_bytes > asset.source_bytes:
                    raise RestoreError("archive exceeds declared files or source bytes")
                install_member(archive, member, parts, expected, checkout_fd)
                seen.add(path)
            except (OSError, RestoreError, tarfile.TarError) as exc:
                raise RestoreError(f"{path!r}: {exc}") from exc

        # Iteration stops at the first zero block. Check the second block and
        # drain remaining padding so concatenated members cannot go unnoticed.
        zeros = bytes(tarfile.BLOCKSIZE)
        if archive.fileobj.read(len(zeros)) != zeros:
            raise RestoreError("missing second tar end block")
        while padding := archive.fileobj.read(CHUNK_SIZE):
            if padding.count(0) != len(padding):
                raise RestoreError("unexpected data after tar end blocks")

    if (files, source_bytes) != (asset.files, asset.source_bytes):
        raise RestoreError(f"expected {asset.files} files and {asset.source_bytes} source bytes, "
                           f"got {files} files and {source_bytes} source bytes")


def restore_asset(path, asset, inputs, seen, checkout_fd):
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as source:
            original = os.fstat(source.fileno())
            if not stat.S_ISREG(original.st_mode):
                raise RestoreError("archive is not a regular file")
            if original.st_size != asset.bytes:
                raise RestoreError(f"expected {asset.bytes} archive bytes, got {original.st_size}")
            verify_bytes(stream_digest(source), (asset.bytes, asset.sha256))
            source.seek(0)

            with subprocess.Popen(["zstd", "-dc"], stdin=source,
                                  stdout=subprocess.PIPE) as decompressor:
                restore_tar(decompressor.stdout, asset, inputs, seen, checkout_fd)
                status = decompressor.wait()
                if status != 0:
                    raise RestoreError(f"zstd exited with status {status}")

            current = os.fstat(source.fileno())
            if (current.st_size, current.st_mtime_ns, current.st_ctime_ns) != (
                    original.st_size, original.st_mtime_ns, original.st_ctime_ns):
                raise RestoreError("archive changed during verification or decompression")
    except (OSError, ValueError, RestoreError, tarfile.TarError) as exc:
        raise RestoreError(f"{path}: {exc}") from exc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("asset_dir", metavar="ASSET_DIR", type=Path,
                        help="directory containing the tar.zst assets (requires zstd)")
    parser.add_argument("checkout", metavar="CHECKOUT", type=Path,
                        help="existing checkout directory for the restored artifacts")
    parser.add_argument("--manifest-dir", metavar="DIR", type=Path,
                        default=Path(__file__).resolve().parent,
                        help="directory containing assets.json and inputs.tsv (default: script directory)")
    args = parser.parse_args()

    try:
        assets, inputs = load_manifests(args.manifest_dir)
        seen = set()
        checkout_fd = os.open(args.checkout, DIRECTORY_FLAGS)
        try:
            for asset in assets:
                restore_asset(args.asset_dir / asset.asset, asset, inputs, seen, checkout_fd)
        finally:
            os.close(checkout_fd)
        missing = inputs.keys() - seen
        if missing:
            raise RestoreError(f"missing {len(missing)} declared paths, including {min(missing)!r}")
    except (OSError, ValueError, csv.Error, RestoreError) as exc:
        print(f"{parser.prog}: {exc}", file=sys.stderr)
        return 1

    print(f"Restored {len(seen)} verified files from {len(assets)} archives.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
