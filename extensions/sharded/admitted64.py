#!/usr/bin/env python3
"""Stage, acquire and replay the isolated count-admitted 64-byte capacity study."""

import base64
import inspect
import json
import linecache
from pathlib import Path
import platform
import struct
import subprocess
import sys
import tempfile
from types import ModuleType

sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
WRAPPER = HERE / 'admitted64.py'
FROZEN = HERE / 'deeper_capacity.py'
METHOD = HERE / 'count-limit-64.md'
FROZEN_SHA = '40cddd49116ba2600d4cdfac4c1601e86b89520c17b15c6aef38e3fd1dc59878'
METHOD_SHA = 'db2b9761fa33fdb1a39ebdc9fe79d1dec81762ec28da2cc54e0d2198a6e41faf'
PHASE_LIMIT = 4_500_000
TOTAL_LIMIT = 6_300_000
SHARD_LIMIT = 562_500
C_COUNT = '    MAX_REQUESTS = 4000000,'
C_ADMITTED = '    MAX_REQUESTS = 4500000,'
PREVIOUS_STUDIES = ('fixed-64', 'deeper-4096-16mib')
ADMISSION_RECORD = 'remote-admission.json'


def load_profile():
    """Specialize the pinned study in a private module for acquisition and replay."""
    import hashlib

    source = FROZEN.read_bytes()
    if hashlib.sha256(source).hexdigest() != FROZEN_SHA:
        raise ValueError(f'pinned input differs: {FROZEN}')
    text = source.decode()
    edits = (
        ("ROOT = base.ROOT / 'deeper-4096-16mib'", "ROOT = base.ROOT / 'admitted-64-16mib'"),
        ('RATES = (400000, 416000, 432000)', 'RATES = (560000, 640000, 720000)'),
        ('class Case(base.Case):\n', '''class Case(base.Case):
    @property
    def ident(self):
        return 'admitted64-' + super().ident

'''),
        ('return 42500 +', 'return 43300 +'),
        ("yield Case('linux', 4096,", "yield Case('linux', 64,"),
        ('yield Case(arm, 4096,', 'yield Case(arm, 64,'),
        ('frames_per_connection=CAP // 4096', 'frames_per_connection=CAP // 64'),
        ('size=4096, active=64', 'size=64, active=64'),
        ("            for k, shard in enumerate(phase['shards']):\n"
         "                base.require(shard['file']",
         "            rows_per_connection = (phase['count'] + want['active'] - 1) // want['active']\n"
         "            for k, shard in enumerate(phase['shards']):\n"
         "                high_water = shard['engine_stats']['high_water']\n"
         "                base.require(shard['file']"),
        ("0 <= shard['engine_stats']['high_water'] <= CAP // 4096",
         'type(high_water) is int and (phase["count"] <= k or high_water >= 1) and 0 <= high_water <= min(CAP // 64, rows_per_connection)'),
        ("    parser.add_argument('--root', type=Path, default=ROOT)", "    parser.add_argument('--root', type=Path, default=ROOT)\n    parser.add_argument('--stage-sha256')"),
        ("    root = args.root.resolve()\n    base.require", "    root = args.root.resolve()\n    if args.action in ('run', 'replay'):\n        require_observed_stage(root, args.stage_sha256)\n    elif args.stage_sha256 is not None:\n        parser.error('stage hash requires run or replay')\n    base.require"),
        ("                print(record['prefix'])", "                print(record['prefix'])\n                print('observed_stage_sha256', base.sha(root / 'staged-plan.json'), flush=True)"),
        ('def plan(files):\n', 'def plan(files):\n'
         '    for name, sha in LIVE_PINS.items():\n'
         '        pinned(REPO / name, sha)\n'),
        ("'/followup/echo-deeper-generator/'", "'/followup/echo-admitted64-generator/'"),
        ("f'/followup/echo-deeper/", "f'/followup/echo-admitted64/"),
        # The unchanged unit pattern is required by the shared stack inventory scanner.
        ("base.ROOT / '64', base.run_case.e / 'sharded'", "base.ROOT / '64', base.run_case.e / 'sharded',\n"
         '        *(base.ROOT / name for name in PREVIOUS_STUDIES)'),
        ('    action, path, boot, cutoff, manifest, expected_json = sys.argv[1:]',
         '    action, path, boot, cutoff, manifest, expected_json, commands = sys.argv[1:]'),
        ("    print(json.dumps(dict(build=proof, sidecar_sha256=sha(sidecar))))",
         '''    import base64
    guard(5)
    with tempfile.TemporaryDirectory(prefix='admitted-preflight-') as tmp:
        admission = admission_probe(path, json.loads(commands), tmp)
    data = library.read_bytes()
    if hashlib.sha256(data).hexdigest() != proof['library']:
        raise SystemExit('compiled sender changed during admission check')
    guard()
    print(json.dumps(dict(build=proof, sidecar_sha256=sha(sidecar),
                          admission=dict(library_sha256=proof['library'], report=admission),
                          library_bytes=base64.b64encode(data).decode('ascii'))))'''),
        ("    _, stack, remote = live_helpers(hosts)\n", "    preflight(hosts, files, expected)\n"
         "    _, stack, remote = live_helpers(hosts)\n"),
        ("canonical(expected).decode()]\n    program = inspect.getsource(build_on_client)",
         "canonical(expected).decode(), canonical(probe_commands(hosts)).decode()]\n"
         "    program = inspect.getsource(admission_probe) + '\\n' + inspect.getsource(build_on_client)"),
        ("    check_deployment(root, hosts, identity, record)\n    archive_input(root / 'client-stage.json'",
         "    check_deployment(root, hosts, identity, record)\n"
         "    archive_staged_build(root, files, record, built)\n    archive_input(root / 'client-stage.json'"),
        ("    validate_stage(record, root / 'generator' / SIDECAR, host, files, expected, vanilla)\n",
         "    validate_stage(record, root / 'generator' / SIDECAR, host, files, expected, vanilla)\n"
         "    check_staged_build(root, files, record)\n"),
        ('result = dict(plan=plan(files), stage_sha256=',
         'result = dict(plan=staged_plan(files, stage), stage_sha256='),
        ("            row['status'] = 'missing_client_metadata'",
         "            row['status'] = setup_status(folder, copy, hosts, trial, receipt)"),
        ("            elif not meta['complete'] or receipt['client_exit'] != 0:",
         "            elif engine_rejected(meta):\n"
         "                row['status'] = 'engine_admission_rejected'\n"
         "            elif not meta['complete'] or receipt['client_exit'] != 0:"),
    )
    for old, new in edits:
        if text.count(old) != 1:
            raise ValueError(f'frozen study anchor drift: {old.splitlines()[0]}')
        text = text.replace(old, new, 1)

    # Give inspect.getsource the specialized build entry point sent to the client.
    filename = str(FROZEN) + ' [admitted64]'
    linecache.cache[filename] = (len(text), None, text.splitlines(keepends=True), filename)
    module = ModuleType('_admitted64_profile')
    module.__file__ = str(WRAPPER)
    sys.modules[module.__name__] = module
    exec(compile(text, filename, 'exec'), vars(module))
    return module


def derive_generator():
    """Change the three count guards and update the 16 MiB source/build pins."""
    files, deep = original_generator()
    method = study.pinned(METHOD, METHOD_SHA)
    frozen = study.pinned(FROZEN, FROZEN_SHA)
    c_path = 'sharded/source/phase_engine.c'
    h_path = 'sharded/source/phase_engine.h'
    fast_path = 'bench/fast_client.py'
    builder_path = 'sharded/build_engine.py'
    client_path = 'sharded/client.py'
    change = study.change
    files[c_path] = change(files[c_path].decode(), C_COUNT, C_ADMITTED).encode()
    fast = change(files[fast_path].decode(), 'MAX_PHASE_REQUESTS = 4_000_000',
                  'MAX_PHASE_REQUESTS = 4_500_000')
    files[fast_path] = change(fast, 'MAX_TOTAL_REQUESTS = 5_000_000',
                              'MAX_TOTAL_REQUESTS = 6_300_000').encode()
    new_sha = study.digest(files[c_path])
    builder = change(files[builder_path].decode(), deep['phase_engine.c'], new_sha)

    # Compute the result independently by applying just the count edit to the
    # frozen builder's generated C. The builder checks this result at build time.
    original_c = study.pinned(study.REPO / 'benchmark/phase_engine.c',
                              study.SOURCE_PINS['benchmark/phase_engine.c']).decode()
    original_builder = {}
    exec(compile(study.pinned(HERE / 'build_engine.py',
                              study.SOURCE_PINS['extensions/sharded/build_engine.py']),
                 'pinned build_engine.py', 'exec'), original_builder)
    deep_c = study.deeper_engine(original_builder['_shard_source'](original_c)) + study.C_PROOF
    study.base.require(study.digest(deep_c.encode()) == deep['generated_c_sha256_before_receipt'],
                       '16 MiB generated source drift')
    generated = study.digest(change(deep_c, C_COUNT, C_ADMITTED).encode())
    builder = change(builder, '    receipt = {',
                     f'    if hashlib.sha256(source.encode()).hexdigest() != {generated!r}:\n'
                     '        raise ValueError("unexpected generated C source")\n'
                     '    receipt = {')
    files[builder_path] = builder.encode()
    client = change(files[client_path].decode(), deep['phase_engine.c'], new_sha)
    client = change(client, '        raise ValueError("unexpected sharded phase engine ABI or source pin")\n',
                    '        raise ValueError("unexpected sharded phase engine ABI or source pin")\n'
                    f'    if (receipt.get("generated_c_sha256_before_receipt") != {generated!r}\n'
                    f'            or receipt.get("generated_h_sha256") != {deep["generated_h_sha256"]!r}):\n'
                    '        raise ValueError("unexpected sharded phase engine generated source")\n')
    files[client_path] = client.encode()
    files.update({'provenance/admitted64.py': WRAPPER.read_bytes(),
                  'provenance/count-limit-64.md': method, 'provenance/deeper_capacity.py': frozen})
    expected = dict(deep, **{
        'phase_engine.c': new_sha,
        'phase_engine.h': study.digest(files[h_path]),
        'build_engine.py': study.digest(files[builder_path]),
        'generated_c_sha256_before_receipt': generated,
    })
    return files, deep, expected


def generator():
    files, _, expected = derive_generator()
    return files, expected


def recipe(files):
    derived, deep, expected = derive_generator()
    study.base.require(files == derived, 'generator inputs differ from the pinned derivation')
    return dict(original_recipe(files),
                phase_limit=PHASE_LIMIT, total_limit=TOTAL_LIMIT, max_rows_per_shard=SHARD_LIMIT,
                original_16mib_build=deep, admitted_build=expected,
                preflight_entry_sha256=study.digest(inspect.getsource(admission_probe).encode()))


def probe_commands(hosts):
    """Use the same command constructor as the frozen trial intent."""
    dirs = {role: host['root'] + '/followup/echo-admitted64/preflight' for role, host in hosts.items()}
    commands = []
    for case in study.schedule():
        cmd = study.base.commands(case, hosts, dirs, 1, 1)['client']
        commands.append([case.ident, cmd[cmd.index('--host'):]])
    return commands


def admission_probe(root, commands, scratch):
    """Exercise the actual parser/startup checks and native entry without a workload."""
    import ctypes
    import errno
    import runpy
    import sys
    from pathlib import Path

    root, scratch = Path(root), Path(scratch)
    client = runpy.run_path(str(root / 'sharded/client.py'))
    main = client['main']
    namespace = main.__globals__
    produce, phase = namespace['produce'], namespace['Phase']
    _, fast = client['_load_helpers'](root / 'bench')
    library = root / 'sharded/libshard.so'
    run, _ = client['bind_engine'](library, fast)
    cap = ctypes.CDLL(str(library)).wr_shard_outstanding_bytes
    cap.argtypes, cap.restype = [], ctypes.c_uint32
    io_error = fast.ROW_STATUSES.index('io_error')
    if cap() != 16 << 20 or (fast.MAX_PHASE_REQUESTS, fast.MAX_TOTAL_REQUESTS) != (4500000, 6300000):
        raise ValueError('derived startup limits differ from the plan')

    class BeforeAllocation(Exception):
        pass

    def capture_args(args):
        parsed.append(args)
        produce(args)

    def before_allocation(*args):
        raise BeforeAllocation

    def native(args, first_id, count, shard, shards, accept):
        # The pinned entry first validates the count and then examines only the
        # compact fds. A far-future epoch makes the real timed loop exit at its
        # startup guard, before it can use a socket or touch a row.
        fds = (ctypes.c_int * args.active)(*([0] * (args.active // shards)),
                                            *([-1] * (args.active - args.active // shards)))
        row, stats = fast.Row(), fast.PhaseStats()
        epoch = 1 << 62
        stats.start_ns = 7
        ret = run(fds, args.active, args.size, args.rate, first_id, count,
                  int(args.drain_seconds * 10**9), epoch, shard, shards,
                  ctypes.byref(row), ctypes.byref(stats))
        if accept:
            ok = (ret == 1 and stats.start_ns == epoch and stats.error_status == io_error
                  and stats.system_errno == errno.EINVAL and stats.error_connection == -1)
        else:
            ok = ret == -1 and stats.start_ns == 7
        if not ok:
            raise ValueError(f'native admission differs: count={count}, shard={shard}/{shards}, ret={ret}')

    namespace.update(produce=capture_args, Phase=before_allocation, ShardPhase=lambda fast, rows: rows)
    report = []
    for index, (ident, command) in enumerate(commands, 1):
        argv = command.copy()
        for option, path in [('--bench-dir', root / 'bench'), ('--library', library),
                             ('--output', scratch / f'case-{index}')]:
            argv[argv.index(option) + 1] = str(path)
        parsed = []
        original_argv = sys.argv
        try:
            sys.argv = [str(root / 'sharded/client.py'), *argv]
            main()
        except BeforeAllocation:
            args, = parsed
        else:
            raise ValueError('preflight did not reach the real allocation boundary')
        finally:
            sys.argv = original_argv
        geometry = (args.size, args.registered, args.active, args.shards, args.cpus, args.drain_seconds)
        if geometry != (64, 256, 64, 8, tuple(range(2, 10)), 4):
            raise ValueError(f'{ident}: mismatched startup geometry')
        entry = {'id': ident, 'total': args.warmup + args.count}
        for name, first_id, count in [('warmup', 0, args.warmup), ('measure', args.warmup, args.count)]:
            windows = phase(fast, name, first_id, count, args.shards).parts
            if (len(windows) != 8 or max(windows) > 562500 or sum(windows) != count
                    or windows != [count // 8] * 8):
                raise ValueError(f'{ident}: worker row-count mismatch')
            entry[name] = [count, windows[0]]
            for k in range(args.shards):
                native(args, first_id, count, k, args.shards, True)
        report.append(entry)

    for warmup, count, error in [(0, 4500001, 'each must be at most 4500000'),
                                 (1800001, 4500000, 'together must be at most 6300000')]:
        args.warmup, args.count = warmup, count
        try:
            fast._validate(args)
        except ValueError as exc:
            if error not in str(exc):
                raise
        else:
            raise ValueError(f'Python admitted invalid counts {warmup}, {count}')
    # Isolate the single-row excess from the divisibility guard, then prove an
    # aligned excess also fails when its per-worker count is below the C cap.
    native(args, 0, 4500001, 0, 1, False)
    native(args, 0, 4500008, 0, 8, False)
    return dict(cases=report, python_rejected=[[0, 4500001], [1800001, 4500000]],
                native_rejected=[[4500001, 1], [4500008, 8]])


def expected_admission():
    cases = [dict(id=case.ident, total=7 * case.rate,
                  warmup=[2 * case.rate, 2 * case.rate // 8],
                  measure=[5 * case.rate, 5 * case.rate // 8]) for case in study.schedule()]
    return dict(cases=cases, python_rejected=[[0, PHASE_LIMIT + 1], [1800001, PHASE_LIMIT]],
                native_rejected=[[PHASE_LIMIT + 1, 1], [PHASE_LIMIT + 8, 8]])


def preflight(hosts, files, expected):
    """Build the exact derivative and check all starts before the stage can use hosts."""
    with tempfile.TemporaryDirectory(prefix='admitted64-preflight-') as tmp:
        root = Path(tmp)
        for name, data in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        original = study.REPO / 'benchmark/fast_client.py'
        (root / 'original_fast_client.py').write_bytes(
            study.pinned(original, study.SOURCE_PINS['benchmark/fast_client.py']))
        subprocess.run([sys.executable, '-I', '-B', str(root / 'sharded/build_engine.py'),
                        str(root / 'sharded/source'), str(root / study.LIBRARY)],
                       check=True, timeout=65)
        if sys.platform == 'linux' and platform.machine() == 'x86_64':
            check_linux_library((root / study.LIBRARY).read_bytes(), expected)
        commands = probe_commands(hosts)
        program = inspect.getsource(admission_probe) + '''
import ctypes, json, runpy, sys
from pathlib import Path
from types import SimpleNamespace
path = Path(sys.argv[1])
receipt = ctypes.CDLL(str(path / 'sharded/libshard.so')).wr_shard_build_info
receipt.argtypes, receipt.restype = [], ctypes.c_char_p
report = admission_probe(path, json.loads(sys.argv[2]), path)
validate = runpy.run_path(str(path / 'original_fast_client.py'))['_validate']
for rate, error in [(760000, 'together must be at most 5000000'),
                    (950000, 'each must be at most 4000000')]:
    args = SimpleNamespace(host='10.10.1.1', port=43301, size=64, active=64,
                           registered=256, rate=rate, warmup=2*rate, count=5*rate, drain_seconds=4)
    try:
        validate(args)
    except ValueError as exc:
        if error not in str(exc):
            raise
    else:
        raise ValueError(f'original validator unexpectedly admitted {rate}/s')
print(json.dumps([json.loads(receipt()), report]))
'''
        result = subprocess.run([sys.executable, '-I', '-B', '-c', program,
                                 str(root), study.canonical(commands).decode()],
                                stdout=subprocess.PIPE, text=True, timeout=20)
        study.base.require(result.returncode == 0, f'admission preflight exited {result.returncode}')
    receipt, report = json.loads(result.stdout)
    local_expected = expected
    if sys.platform == 'darwin':
        local_expected = dict(expected, platform='darwin',
                              compiler_flags=expected['compiler_flags'][:-2] + ['-dynamiclib'])
    study.base.require(receipt == local_expected and report == expected_admission(),
                       'local compiled receipt or admission differs from the plan')
    return report


def staged_plan(files, stage):
    return dict(study.plan(files), compiled_sender=stage['library'],
                compiled_build=stage['build']['library_build'], admission=expected_admission(),
                remote_admission_sha256=study.digest(expected_admission_record(stage)),
                stage_sha256=study.digest(study.canonical(stage)))


def expected_admission_record(stage):
    return study.canonical(dict(library_sha256=stage['library'], report=expected_admission()))


def check_linux_library(data, build_receipt):
    """Inspect the CloudLab ELF and its dynamic exports without executing it."""
    def require(condition, detail):
        study.base.require(condition, f'archived Linux library: {detail}')

    def table(fmt, offset, count):
        layout = struct.Struct(fmt)
        end = offset + count * layout.size
        require(end <= len(data), 'truncated ELF table')
        return list(layout.iter_unpack(memoryview(data)[offset:end]))

    (ident, kind, machine, version, entry, phoff, shoff, _, ehsize,
     phsize, phnum, shsize, shnum, _) = table('<16sHHIQQQIHHHHHH', 0, 1)[0]
    require(ident[:7] == b'\x7fELF\x02\x01\x01' and (kind, machine, version, entry) == (3, 62, 1, 0)
            and (ehsize, phsize, shsize) == (64, 56, 64)
            and phoff >= ehsize and shoff >= ehsize and phnum > 0 and shnum > 0,
            'expected an ELF64 x86-64 shared object')
    programs = table('<IIQQQQQQ', phoff, phnum)
    loads = [p for p in programs if p[0] == 1]  # PT_LOAD
    require(loads and all(p[0] != 3 for p in programs), 'invalid shared-object load segments')
    for _, _, offset, addr, _, size, mem_size, align in loads:
        require(offset + size <= len(data) and size <= mem_size
                and (align < 2 or ((align & (align - 1)) == 0 and offset % align == addr % align)),
                'invalid ELF load segment')

    def mapped(addr, size, flags=4):
        for _, access, offset, start, _, length, _, _ in loads:
            if (access & flags) == flags and start <= addr and addr + size <= start + length:
                return offset + addr - start
        raise ValueError('archived Linux library: unmapped ELF data')

    segments = [p for p in programs if p[0] == 2]  # PT_DYNAMIC
    require(len(segments) == 1, 'expected one ELF dynamic segment')
    _, _, offset, addr, _, size, mem_size, _ = segments[0]
    require(size > 0 and size % 16 == 0 and size <= mem_size and mapped(addr, size) == offset,
            'invalid ELF dynamic segment')
    entries = table('<qQ', offset, size // 16)
    require(any(tag == 0 for tag, _ in entries), 'unterminated ELF dynamic table')
    tags = {}
    for tag, value in entries:
        if tag == 0:
            break
        tags[tag] = value

    sections = table('<IIQQQQIIQQ', shoff, shnum)
    dynsyms = [s for s in sections if s[1] == 11]  # SHT_DYNSYM
    require(len(dynsyms) == 1, 'expected one ELF dynamic symbol table')
    _, _, _, addr, offset, size, link, _, _, entsize = dynsyms[0]
    # Match the section metadata to DT_SYMTAB, DT_SYMENT, DT_STRTAB and DT_STRSZ.
    require(entsize == 24 and size % entsize == 0 and size >= entsize and 0 < link < shnum
            and tags.get(6) == addr and tags.get(11) == entsize and mapped(addr, size) == offset,
            'invalid ELF dynamic symbols')
    _, kind, _, addr, str_offset, str_size, *_ = sections[link]
    require(kind == 3 and str_size > 0 and tags.get(5) == addr and tags.get(10) == str_size
            and mapped(addr, str_size) == str_offset,
            'invalid ELF dynamic strings')
    strings = data[str_offset:str_offset + str_size]
    symbols = table('<IBBHQQ', offset, size // entsize)
    names = (b'wr_run_shard', b'wr_shard_build_info', b'wr_shard_outstanding_bytes')
    exports = {}
    for index, (name, info, visibility, section, addr, size) in enumerate(symbols):
        end = strings.find(b'\0', name)
        require(end >= 0, 'invalid ELF symbol name')
        key = strings[name:end]
        if key in names and info in (0x12, 0x22) and (visibility & 3) in (0, 3) and 0 < section < shnum:
            _, _, flags, start, offset, length, *_ = sections[section]
            require((flags & 6) == 6 and size > 0 and start <= addr and addr + size <= start + length
                    and mapped(addr, size, 5) == offset + addr - start,
                    'ELF export is outside executable code')
            exports[key] = index
    require(exports.keys() == set(names), 'missing required ELF exports')

    # Check that the dynamic loader can find the required symbols in its hash table.
    gnu_hash = tags.get(0x6ffffef5)
    if gnu_hash is not None:
        buckets, first, words, shift = table('<IIII', mapped(gnu_hash, 16), 1)[0]
        require(buckets > 0 and 0 < first < len(symbols) and words > 0 and (words & (words - 1)) == 0
                and shift < 32, 'invalid GNU ELF hash dimensions')
        hash_size = 16 + 8 * words + 4 * (buckets + len(symbols) - first)
        offset = mapped(gnu_hash, hash_size) + 16
        bloom = table('<Q', offset, words)
        bucket_table = table('<I', offset + 8 * words, buckets)
        chains = table('<I', offset + 8 * words + 4 * buckets, len(symbols) - first)
        require(chains[-1][0] & 1, 'unterminated GNU ELF hash chain')
        for name, index in exports.items():
            value = 5381
            for byte in name:
                value = (value * 33 + byte) & 0xffffffff
            bucket = bucket_table[value % buckets][0]
            mask = (1 << (value % 64)) | (1 << ((value >> shift) % 64))
            require(first <= bucket <= index and (bloom[(value // 64) % words][0] & mask) == mask
                    and not any(chain & 1 for (chain,) in chains[bucket - first:index - first])
                    and (chains[index - first][0] | 1) == (value | 1),
                    'required export missing from GNU ELF hash')
    else:
        sysv_hash = tags.get(4)
        require(sysv_hash is not None, 'missing ELF dynamic hash')
        buckets, chains = table('<II', mapped(sysv_hash, 8), 1)[0]
        require(buckets > 0 and chains == len(symbols), 'invalid ELF hash dimensions')
        links = table('<I', mapped(sysv_hash, 8 + 4 * (buckets + chains)) + 8, buckets + chains)
        for name, index in exports.items():
            value = 0
            for byte in name:
                value = (value << 4) + byte
                value ^= (value & 0xf0000000) >> 24
                value &= 0x0fffffff
            candidate = links[value % buckets][0]
            for _ in range(chains):
                if candidate == index or not 0 < candidate < chains:
                    break
                candidate = links[buckets + candidate][0]
            require(candidate == index, 'required export missing from ELF hash')

    receipt = json.dumps(build_receipt, sort_keys=True).encode() + b'\0'
    require(any(receipt in data[offset:offset + size]
                for _, access, offset, _, _, size, _, _ in loads if access & 4),
            'missing compiled build receipt')


def archive_staged_build(root, files, stage, built):
    observed = study.canonical(built['admission'])
    study.base.require(observed == expected_admission_record(stage), 'remote admission differs from plan or library')
    data = base64.b64decode(built['library_bytes'], validate=True)
    study.base.require(study.digest(data) == stage['library'], 'remote library digest mismatch')
    check_linux_library(data, stage['build']['library_build'])
    plan = study.canonical(staged_plan(files, stage))
    study.archive_input(root / 'generator' / study.LIBRARY, data)
    study.archive_input(root / ADMISSION_RECORD, observed)
    study.archive_input(root / 'staged-plan.json', plan)


def check_staged_build(root, files, stage):
    data = study.pinned(root / 'generator' / study.LIBRARY, stage['library'])
    check_linux_library(data, stage['build']['library_build'])
    study.pinned(root / ADMISSION_RECORD, study.digest(expected_admission_record(stage)))
    study.pinned(root / 'staged-plan.json', study.digest(study.canonical(staged_plan(files, stage))))


def require_observed_stage(root, expected):
    """Callers retain the staging process's printed hash outside the campaign."""
    import re
    if not isinstance(expected, str) or not re.fullmatch('[a-f0-9]{64}', expected):
        raise ValueError('run and replay require the observed --stage-sha256 from stage stdout')
    study.pinned(root / 'staged-plan.json', expected)


def setup_status(folder, capture, hosts, trial, receipt):
    log = folder / 'client-controller.log'
    if receipt['client_exit'] == 1 and log.is_file():
        count_errors = {
            f'ValueError: warmup must be nonnegative, count must be positive, and each must be at most {PHASE_LIMIT}',
            f'ValueError: warmup and count together must be at most {TOTAL_LIMIT}',
        }
        if count_errors.intersection(log.read_text(errors='replace').splitlines()):
            study.load_launches(capture, hosts, trial)
            return 'setup_count_rejected'
    return 'missing_client_metadata'


def engine_rejected(meta):
    return any(shard['result'] == -1 and shard['engine_stats']['start_ns'] == 0
               and f"{phase['name']} shard {shard['shard_id']}: engine rejected arguments" in meta['errors']
               for phase in meta['phases'] for shard in phase['shards'])


study = load_profile()
original_generator, original_recipe = study.generator, study.recipe
study.SOURCE_PINS = dict(study.SOURCE_PINS, **{
    'extensions/sharded/deeper_capacity.py': FROZEN_SHA,
    'extensions/sharded/count-limit-64.md': METHOD_SHA,
})
for hook in (generator, recipe, admission_probe, probe_commands, preflight,
             staged_plan, archive_staged_build, check_staged_build, require_observed_stage, setup_status, engine_rejected):
    setattr(study, hook.__name__, hook)
study.PREVIOUS_STUDIES = PREVIOUS_STUDIES

if __name__ == '__main__':
    study.main()
