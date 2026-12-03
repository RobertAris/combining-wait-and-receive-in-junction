"""Stage the application and generator on the authorized pair after release."""
import base64
import datetime
import json
import os
import stat
import shlex
import subprocess
import time
from pathlib import Path

repo = Path(__file__).resolve().parents[2]
ops = repo / 'artifacts/extension-2026-12-02/operations'
raw = ops.parent / 'burst'
BOOTS = {
    'server': '55c9e9ad-ad82-4822-b0e4-807c6e312591',
    'client': '02ba7db3-2e78-4005-91de-e9711f73217c',
}
SOURCES = {
    'server': ['host_service.py', 'verified_compress.c', 'linux_policy.py'],
    'client': ['mc_probe.c', 'mc_stats.py', 'mc_coordinated.c', 'client_group.py'],
}
LAUNCH_AT = datetime.datetime.fromisoformat('2026-12-03T07:15:00-05:00').timestamp()


def ssh(h, args):
    return ['ssh', '-T', '-oBatchMode=yes', '-oConnectTimeout=8',
            '-oServerAliveInterval=5', '-oServerAliveCountMax=2', h['ssh'],
            shlex.join(list(map(str, args)))]


# The command itself checks the boot before opening any destination for writing.
# stdin carries only the source bundle. There is no writable SCP destination.
prepare = r"""
from pathlib import Path
import base64, fcntl, hashlib, json, os, stat, subprocess, sys, tempfile, time

def regular(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError(f'expected regular file: {path}')
    return os.fdopen(fd, 'rb')

def sha(path):
    with regular(path) as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()

def run(cmd, cwd=None):
    r = subprocess.run(cmd, cwd=cwd, text=True, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, timeout=120)
    print(' '.join(map(str, cmd)) + '\n' + r.stdout, flush=True)
    r.check_returncode()
    return r.stdout

def publish(src, dst):
    if dst.is_symlink():
        raise ValueError(f'refusing artifact symlink: {dst}')
    try:
        os.link(src, dst)
    except FileExistsError:
        if sha(src) != sha(dst):
            raise ValueError(f'existing artifact differs and was preserved: {dst}')

def prepare_stage(root, role, boot, latest_start, boot_file=Path('/proc/sys/kernel/random/boot_id')):
    with regular(boot_file) as f:
        observed = f.read().decode().strip()
    if observed != boot:
        raise ValueError(f'wrong {role} boot: {observed}')
    if time.time() >= latest_start:
        raise ValueError('outside staging window')
    sources = json.load(sys.stdin)
    expected = {
        'server': {'host_service.py', 'verified_compress.c', 'linux_policy.py'},
        'client': {'mc_probe.c', 'mc_stats.py', 'mc_coordinated.c', 'client_group.py'}
    }
    if set(sources) != expected[role] or root.resolve() != root:
        raise ValueError('unexpected source bundle or staging root')
    root.mkdir(mode=0o700, exist_ok=True, parents=True)
    dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(dir_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with tempfile.TemporaryDirectory(prefix='.stage-', dir=root) as pending:
            build(root, role, sources, Path(pending))
    finally:
        os.close(dir_fd)

def build(root, role, sources, pending):
    updated_sources = []
    for name, content in sources.items():
        with (pending / name).open('xb') as f:
            f.write(base64.b64decode(content, validate=True))
        target = root / name
        if target.is_symlink():
            raise ValueError(f'refusing source symlink: {target}')
        if target.exists():
            if sha(target) == sha(pending / name):
                continue
            if name == 'linux_policy.py':
                raise ValueError(f'existing policy source differs and was preserved: {target}')
        updated_sources.append(name)

    flags = ['-O2', '-std=c11', '-Wall', '-Wextra', '-Werror']
    if role == 'server':
        apt = root / 'apt'
        if apt.resolve() != apt or (root / 'service-bin').is_symlink():
            raise ValueError('unexpected package or service directory')
        debs = list(apt.glob('memcached_*.deb'))
        if not debs:
            run(['apt-get', 'download', 'memcached'], cwd=pending)
            downloaded, = pending.glob('memcached_*.deb')
            apt.mkdir(exist_ok=True)
            deb = apt / downloaded.name
            publish(downloaded, deb)
        else:
            deb, = debs
        if deb.is_symlink():
            raise ValueError(f'refusing package symlink: {deb}')
        elf_rel = 'usr/bin/memcached'
        installed = root / 'service-bin'
        extracted = pending / 'service-bin'
        run(['dpkg-deb', '-x', deb, extracted])
        elf = extracted / elf_rel
        # An existing extracted package directory is kept byte for byte.
        if installed.exists() and sha(installed / elf_rel) != sha(elf):
            raise ValueError(f'existing extracted Memcached differs: {installed / elf_rel}')
        deps = root / 'deps/usr'
        private_lib = deps / 'lib/x86_64-linux-gnu'
        prefix = ['env', 'LD_LIBRARY_PATH=' + str(private_lib)]
        run(['cc', *flags, '-I' + str(deps / 'include'), 'verified_compress.c',
             '-l:libz.so.1', '-o', 'verified_compress'], cwd=pending)
        libs = run([*prefix, 'ldd', elf])
        if 'not found' in libs:
            raise ValueError('missing Memcached library')
        files = {str(installed / elf_rel): sha(elf), str(deb): sha(deb)}
        events = set()
        for line in libs.splitlines():
            for part in line.split():
                path = Path(part)
                if not path.is_absolute():
                    continue
                resolved = path.resolve(strict=True)
                digest = sha(resolved)
                files[str(path)] = files[str(resolved)] = digest
                if path.name.startswith('libevent') or resolved.name.startswith('libevent'):
                    events.add(digest)
        if len(events) != 1:
            raise ValueError('cannot identify unique Memcached libevent from ldd')
        for relative in ('baseline/build/junction/junction_run', 'baseline/lib/caladan/iokerneld'):
            exe = root.parent / relative
            files[str(exe)] = sha(exe)
        run([*prefix, elf, '-V'])
        run(['dpkg-deb', '-f', deb, 'Package', 'Version', 'Architecture', 'Depends'])
        binaries = ['verified_compress']
    else:
        binaries = ['mc_probe', 'mc_coordinated']
        for name in binaries:
            run(['cc', *flags, name + '.c', '-o', name], cwd=pending)
        files = {str(root / (name + '.c')): sha(pending / (name + '.c')) for name in binaries}
    files.update({str(root / name): sha(pending / name) for name in binaries})

    manifest = root / 'software.json'
    if manifest.is_symlink():
        raise ValueError(f'refusing manifest symlink: {manifest}')
    if manifest.exists():
        with regular(manifest) as f:
            if json.load(f) != files:
                raise ValueError(f'existing software manifest differs and was preserved: {manifest}')
    for name in binaries:
        publish(pending / name, root / name)
    if role == 'server' and not installed.exists():
        extracted.rename(installed)
    for name in updated_sources:
        (pending / name).replace(root / name)
    if not manifest.exists():
        with (pending / 'software.json').open('x') as f:
            json.dump(files, f, indent=2)
            f.write('\n')
        publish(pending / 'software.json', manifest)
    print(json.dumps(files), flush=True)

if __name__ == '__main__':
    prepare_stage(Path(sys.argv[1]), sys.argv[2], sys.argv[3], float(sys.argv[4]))
"""


def source_bytes(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as src:
        if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
            raise ValueError(f'expected regular source file: {path}')
        return src.read()


def main():
    if not (ops / 'original-physical-finished.json').exists():
        raise RuntimeError('Original physical work still owns the pair')
    if time.time() >= LAUNCH_AT:
        raise RuntimeError('no new staging after 07:15 ET')
    hosts = json.loads(source_bytes(ops / 'current-placement.json'))
    for role, boot in BOOTS.items():
        host = hosts[role]
        observed = subprocess.check_output(
            ssh(host, ['cat', '/proc/sys/kernel/random/boot_id']), text=True, timeout=12).strip()
        if host['boot'] != boot or observed != boot:
            raise RuntimeError(f'wrong {role} boot: {observed}')
    bundles = {
        role: json.dumps({name: base64.b64encode(source_bytes(repo / 'follow-up/burst' / name)).decode()
                          for name in names})
        for role, names in SOURCES.items()
    }
    raw.mkdir(exist_ok=True, parents=True)
    for role, boot in BOOTS.items():
        host = hosts[role]
        base = host['root'] + '/followup'
        name = role + '-stage-' + str(time.time_ns())
        args = ['timeout', '-k', '2s', '270s', 'python3', '-c', prepare, base, role, boot, LAUNCH_AT]
        with (raw / (name + '.log')).open('x') as f:
            subprocess.run(ssh(host, args), input=bundles[role], text=True, stdout=f,
                           stderr=subprocess.STDOUT, check=True, timeout=275)
        with (raw / (name + '-software.json')).open('xb') as f:
            subprocess.run(ssh(host, ['cat', base + '/software.json']), stdout=f,
                           check=True, timeout=25)
        try:
            (raw / (role + '-software.json')).hardlink_to(raw / (name + '-software.json'))
        except FileExistsError:
            pass


if __name__ == '__main__':
    main()
