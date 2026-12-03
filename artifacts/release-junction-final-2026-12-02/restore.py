"""Verify and restore the original Junction release evidence beside its source."""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import tarfile
import tempfile


METADATA = Path(__file__).resolve().parent
BLOCK_BYTES = 4 * 1024 * 1024


def digest(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def join_archive(assets, archive, target):
    archive_hash = hashlib.sha256()
    with target.open('wb') as joined:
        for part in archive['parts']:
            path = assets / part['name']
            if path.stat().st_size != part['bytes']:
                raise ValueError(f'Wrong asset size for {path}')
            part_hash = hashlib.sha256()
            with path.open('rb') as source:
                while data := source.read(BLOCK_BYTES):
                    part_hash.update(data)
                    archive_hash.update(data)
                    joined.write(data)
            if part_hash.hexdigest() != part['sha256']:
                raise ValueError(f'Part digest mismatch for {path}')
    if target.stat().st_size != archive['bytes'] or archive_hash.hexdigest() != archive['sha256']:
        raise ValueError(f'Joined archive digest mismatch for {archive["name"]}')


def member_destination(root, name):
    relative = PurePosixPath(name)
    if (relative.is_absolute() or not relative.parts or
            relative.parts[0] not in {'artifacts', 'scratch'} or
            any(part in {'.git', '..'} for part in relative.parts) or
            name != str(relative)):
        raise ValueError(f'Invalid archive member name {name!r}')
    dest = root / relative
    for path in (dest, *dest.parents):
        if path == root:
            break
        if path.is_symlink():
            raise ValueError(f'Unexpected symlink at {path}')
    return dest


def extract_file(tar, member, destination, expected):
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            payload_hash = hashlib.sha256()
            with tar.extractfile(member) as source:
                while data := source.read(BLOCK_BYTES):
                    payload_hash.update(data)
                    output.write(data)
            if payload_hash.hexdigest() != expected:
                raise ValueError(f'Member digest mismatch for {member.name}')
            output.flush()
            os.chmod(temporary, member.mode & 0o777)
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)


def restore_archive(root, joined, archive):
    manifest = METADATA / archive['member_manifest']
    if digest(manifest) != archive['member_manifest_sha256']:
        raise ValueError(f'Member manifest digest mismatch for {manifest.name}')
    expected = {}
    for line in manifest.read_text().splitlines():
        sha256, name = line.split('  ', 1)
        member_destination(root, name)
        if name in expected:
            raise ValueError(f'Duplicate manifest member {name}')
        expected[name] = sha256
    if len(expected) != archive['member_count']:
        raise ValueError(f'Member count mismatch for {archive["name"]}')

    seen = set()
    with subprocess.Popen(['zstd', '-qdc', '--', str(joined)], stdout=subprocess.PIPE) as zstd:
        try:
            with tarfile.open(fileobj=zstd.stdout, mode='r|', bufsize=BLOCK_BYTES) as tar:
                for member in tar:
                    name = member.name
                    if name not in expected or name in seen:
                        raise ValueError(f'Unexpected archived member {name}')
                    if not member.isfile() and not member.islnk():
                        raise ValueError(f'Unsupported archive member type for {name}')
                    if member.islnk() and (member.linkname not in seen or
                                          expected[member.linkname] != expected[name]):
                        raise ValueError(f'Invalid hard link for {name}')
                    path = member_destination(root, name)
                    if path.exists():
                        if not path.is_file() or digest(path) != expected[name]:
                            raise ValueError(f'Conflicting existing file {path}')
                    else:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        if member.islnk():
                            path.hardlink_to(member_destination(root, member.linkname))
                        else:
                            extract_file(tar, member, path, expected[name])
                    seen.add(name)
            while zstd.stdout.read(BLOCK_BYTES):
                pass
            if zstd.wait() != 0:
                raise RuntimeError(f'Decompression failed for {joined}')
        finally:
            if zstd.poll() is None:
                zstd.kill()
    if seen != set(expected):
        raise ValueError(f'Missing archive members for {archive["name"]}')
    print(f'{archive["name"]} verified and restored {len(seen):,} file paths', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--assets', type=Path, required=True, help='directory holding the downloaded release parts')
    parser.add_argument('--root', type=Path, default=METADATA.parents[1], help='path to the checked-out release sources')
    args = parser.parse_args()
    root = args.root.resolve()
    if not (root / 'junction.lock.json').is_file():
        parser.error('--root must contain the checked-out original Junction source tree')
    release = json.loads((METADATA / 'release-index.json').read_text())
    with tempfile.TemporaryDirectory(prefix='junction-release-') as temp:
        for archive in release['archives']:
            joined = Path(temp) / archive['name']
            join_archive(args.assets.resolve(), archive, joined)
            restore_archive(root, joined, archive)
            joined.unlink()


if __name__ == '__main__':
    main()
