"""Stage, acquire and independently replay the control-first 4 KiB echo study."""

import argparse
from collections import Counter
from dataclasses import asdict, dataclass
import fcntl
import hashlib
import inspect
import json
from pathlib import Path
import re
import sys
import time
from types import ModuleType, SimpleNamespace

sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
PIN = '40cddd49116ba2600d4cdfac4c1601e86b89520c17b15c6aef38e3fd1dc59878'
PROTOCOL = 'extensions/sharded/prefault-calibration.md'


def source_digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def private_runner():
    """Bind study hooks only in a private copy of the exact deeper runner."""
    path = HERE / 'deeper_capacity.py'
    source = path.read_bytes()
    if hashlib.sha256(source).hexdigest() != PIN:
        raise ValueError(f'pinned runner differs: {path}')
    module = ModuleType('_prefault_deeper')
    module.__file__ = str(path)
    sys.modules[module.__name__] = module  # dataclass resolves its defining module
    exec(compile(source, str(path), 'exec'), vars(module))
    return module


deep = private_runner()
base = deep.base
require = base.require
change = deep.change
canonical = deep.canonical
digest = deep.digest
ROOT = base.ROOT / 'prefault-4096-16mib'
PROFILE = 'echo-prefault-4096-v1'
NS = 1_000_000_000
RATES = (400_000, 416_000)
REPS = (1, 2, 3)
MAX_PHASE = 4_000_000
MAX_TOTAL = 5_000_000
SHARDS = 8
ACTIVE = 64
FRAME = 4096
CLOCK = 'CLOCK_MONOTONIC_RAW'
CAP = deep.CAP
PREP_U64 = ('epoch_ns', 'finished_ns', 'cleared_ns', 'page_size', 'frame_bytes',
            'index_bytes', 'frame_offset', 'index_offset', 'frame_writes', 'index_writes')


@dataclass(frozen=True)
class Case(base.Case):
    arm: str

    @property
    def ident(self):
        return 'prefault-' + super().ident + '-' + self.arm

    @property
    def port(self):
        lane = (('linux', 520_000, 'A'), ('linux', 520_000, 'B'),
                ('linux', 500_000, 'B'), ('direct', 400_000, 'B'),
                ('native', 400_000, 'B'), ('direct', 416_000, 'B'),
                ('native', 416_000, 'B')).index((self.mode, self.rate, self.arm))
        return 42700 + lane * 3 + self.rep


def schedule():
    for rep in REPS:
        for arm in ('AB' if rep % 2 else 'BA'):
            yield Case('linux', FRAME, 520_000, rep, arm)
    for rep in REPS:
        yield Case('linux', FRAME, 500_000, rep, 'B')
    for rep in REPS:
        for rate in (RATES if rep % 2 else RATES[::-1]):
            for mode in (base.ARMS if rep % 2 else base.ARMS[::-1]):
                yield Case(mode, FRAME, rate, rep, 'B')


CASES = tuple(enumerate(schedule(), 1))
CONTROL_END = 6
RESERVE_END = 9


def slots_per_shard(count):
    local_count, active = count // SHARDS, ACTIVE // SHARDS
    per_connection, remainder = divmod(local_count, active)
    limit = CAP // FRAME
    return (min(per_connection + 1, limit) * remainder
            + min(per_connection, limit) * (active - remainder))


# The generated stage owns this ABI. Neither the pinned C sources nor other
# generated senders use it. The gate storage is statically bounded to one phase.
C_TYPES = '''
#include <stdatomic.h>

struct wr_prefault_gate {
    _Atomic uint32_t ready;
    _Atomic uint64_t cleared;
};

struct wr_prefault_proof {
''' + ''.join(f'    uint64_t {field};\n' for field in PREP_U64) + '''    int32_t cpu;
    uint32_t shard, arm;
};

void wr_prefault_init(struct wr_prefault_gate *gate)
{
    atomic_init(&gate->ready, 0);
    atomic_init(&gate->cleared, 0);
}

size_t wr_prefault_gate_size(void) { return sizeof(struct wr_prefault_gate); }
size_t wr_prefault_proof_size(void) { return sizeof(struct wr_prefault_proof); }
uint32_t wr_prefault_count_limit(void) { return MAX_REQUESTS; }

'''

C_PREPARE = '''
/* malloc does not promise page alignment. Touch the actual first and following
 * pages of the allocation and include the last byte without double-counting it. */
static size_t wr_touch_pages(void *data, size_t bytes, size_t page, size_t offset)
{
    volatile unsigned char *ptr = data;
    size_t last = 0, writes = 1;
    ptr[0] = 0;
    for (size_t i = page - offset; i < bytes; i += page) {
        ptr[i] = 0;
        last = i;
        ++writes;
    }
    if (last != bytes - 1) {
        ptr[bytes - 1] = 0;
        ++writes;
    }
    return writes;
}

static int wr_prefault_cpu(void)
{
#ifdef __linux__
    return sched_getcpu();
#else
    return -1; /* Portable offline fixture only. */
#endif
}

static bool wr_prepare_ring(struct phase *phase, unsigned char *frames,
                            uint32_t *indices, size_t slots, uint32_t arm,
                            int32_t cpu, struct wr_prefault_gate *gate,
                            struct wr_prefault_proof *proof)
{
    long page = sysconf(_SC_PAGESIZE);
    const uint64_t epoch = phase->stats->start_ns;
    if (page < 4096 || page > 65536 || (page & (page - 1)) || !slots || arm > 1)
        return fail(phase, -1, WR_IO_ERROR, EINVAL);
    *proof = (struct wr_prefault_proof){
        .epoch_ns = epoch, .page_size = (size_t)page,
        .frame_bytes = slots * phase->frame_size, .index_bytes = slots * sizeof(*indices),
        .frame_offset = (uintptr_t)frames % (size_t)page,
        .index_offset = (uintptr_t)indices % (size_t)page,
        .shard = phase->shard_id, .arm = arm,
    };
    if (arm == 1) {
        proof->frame_writes = wr_touch_pages(frames, proof->frame_bytes, page, proof->frame_offset);
        proof->index_writes = wr_touch_pages(indices, proof->index_bytes, page, proof->index_offset);
    }
    proof->cpu = wr_prefault_cpu();
    if (!read_clock(phase, CLOCK_MONOTONIC_RAW, &proof->finished_ns))
        return false;
#ifdef __linux__
    if (proof->cpu < 0)
        return fail(phase, -1, WR_IO_ERROR, EINVAL);
#endif
    if (proof->cpu != cpu)
        return fail(phase, -1, WR_IO_ERROR, EINVAL);
    if (proof->finished_ns >= epoch)
        return fail(phase, -1, WR_IO_ERROR, ETIMEDOUT);

    /* The last prepared shard publishes clearance. Until then no shard enters
     * the original timing loop. A missing or failed shard closes the entire phase. */
    const uint32_t bit = 1u << phase->shard_id;
    const uint32_t all = (1u << phase->shards) - 1;
    uint32_t prior = atomic_fetch_or_explicit(&gate->ready, bit, memory_order_acq_rel);
    if ((prior | bit) == all) {
        uint64_t cleared;
        if (!read_clock(phase, CLOCK_MONOTONIC_RAW, &cleared))
            return false;
        uint64_t waiting = 0;
        atomic_compare_exchange_strong(&gate->cleared, &waiting, cleared);
    }
    for (;;) {
        uint64_t cleared = atomic_load_explicit(&gate->cleared, memory_order_acquire);
        if (cleared > 0 && cleared < epoch) {
            proof->cleared_ns = cleared;
            return true;
        }
        uint64_t now;
        if (!read_clock(phase, CLOCK_MONOTONIC_RAW, &now))
            return false;
        if (cleared >= epoch)
            return fail(phase, -1, WR_IO_ERROR, ETIMEDOUT);
        if (now >= epoch) {
            uint64_t waiting = 0;
            if (atomic_compare_exchange_strong(&gate->cleared, &waiting, UINT64_MAX))
                return fail(phase, -1, WR_IO_ERROR, ETIMEDOUT);
            continue;
        }
        const struct timespec delay = {.tv_nsec = 100000};
        if (nanosleep(&delay, NULL) < 0 && errno != EINTR)
            return fail(phase, -1, WR_IO_ERROR, errno);
    }
}

'''


def timed_source(source, header):
    # The generator uses one clock for the epoch, preparation and every row.
    # THREAD_CPUTIME stays on its existing clock.
    source = source.replace('CLOCK_MONOTONIC', CLOCK)
    header = header.replace('CLOCK_MONOTONIC', CLOCK)
    source = change(source, '#if WR_PHASE_SPARSE_POLL == 1 && defined(__linux__) && !defined(_GNU_SOURCE)',
                    '#if defined(__linux__) && !defined(_GNU_SOURCE)')
    source = change(source, '#include <time.h>', '#include <time.h>\n#include <unistd.h>\n'
                    '#ifdef __linux__\n#include <sched.h>\n#endif')
    old = 'struct wr_row *rows, struct wr_phase_stats *stats)'
    new = ('struct wr_row *rows, struct wr_phase_stats *stats,\n'
           '                 uint32_t arm, int32_t cpu, struct wr_prefault_gate *gate,\n'
           '                 struct wr_prefault_proof *proof)')
    source = change(source, old, new)
    header = change(header, old, new)
    header = change(header, 'int wr_run_shard(', 'struct wr_prefault_gate;\n'
                    'struct wr_prefault_proof;\nint wr_run_shard(')
    source = change(source, 'int wr_run_shard(', C_TYPES + C_PREPARE + 'int wr_run_shard(')
    source = change(source, '    if (!fds || !stats || (count && !rows) || epoch_ns == 0 ||',
                    '    if (!fds || !stats || !gate || !proof || (count && !rows) || epoch_ns == 0 ||')
    source = change(source, '        run_timed(&phase);',
                    '        if (wr_prepare_ring(&phase, frames, indices, slots, arm, cpu, gate, proof))\n'
                    '            run_timed(&phase);')
    return source, header


PY_ABI = '''
class PrepProof(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in ''' + repr(PREP_U64) + '''] + [
        ('cpu', ctypes.c_int32), ('shard', ctypes.c_uint32), ('arm', ctypes.c_uint32),
    ]


'''


def timed_client(source):
    source = change(source, 'EPOCH_LEAD_NS = 100_000_000', 'EPOCH_LEAD_NS = NS')
    source = source.replace('CLOCK_MONOTONIC', CLOCK)
    source = change(source, 'class ShardPhase:', PY_ABI + 'class ShardPhase:')
    source = change(source, '    return run, receipt', '''    run.argtypes += [ctypes.c_uint32, ctypes.c_int32, ctypes.c_void_p,
                     ctypes.POINTER(PrepProof)]
    gate_size = library.wr_prefault_gate_size
    gate_size.restype = ctypes.c_size_t
    proof_size = library.wr_prefault_proof_size
    proof_size.restype = ctypes.c_size_t
    if proof_size() != ctypes.sizeof(PrepProof) or not 1 <= gate_size() <= 64:
        raise ValueError("unexpected preparation ABI layout")
    gate_init = library.wr_prefault_init
    gate_init.argtypes = [ctypes.c_void_p]
    gate_init.restype = None

    def new_gate():
        # uint64 storage keeps the native atomic fields aligned.
        gate = (ctypes.c_uint64 * ((gate_size() + 7) // 8))()
        gate_init(gate)
        return gate

    run.new_gate = new_gate
    return run, receipt''')
    source = change(source, '        self.stats = fast.PhaseStats(error_connection=-1)',
                    '        self.stats = fast.PhaseStats(error_connection=-1)\n'
                    '        self.preparation = PrepProof()')
    source = change(source, '                report["native_entry_ns"] = clock_ns()',
                    '                report["monotonic_entry_ns"] = time.monotonic_ns()\n'
                    '                report["native_entry_ns"] = clock_ns()')
    source = change(source, '                    ctypes.byref(part.stats),',
                    '                    ctypes.byref(part.stats), int(args.prefault_arm == "B"),\n'
                    '                    cpu if cpu is not None else -1, phase.gate,\n'
                    '                    ctypes.byref(part.preparation),')
    source = change(source, '                report["native_return_ns"] = clock_ns()',
                    '                report["native_return_ns"] = clock_ns()\n'
                    '                report["monotonic_return_ns"] = time.monotonic_ns()')
    source = change(source, '            phase.epoch_ns = clock_ns() + EPOCH_LEAD_NS',
                    '            phase.gate = run.new_gate()\n'
                    '            phase.announced_ns = clock_ns()\n'
                    '            phase.epoch_ns = phase.announced_ns + EPOCH_LEAD_NS')
    source = change(source, '        report = part.report\n        report.update(_save_rows',
                    '        report = part.report\n'
                    '        report["preparation"] = {name: getattr(part.preparation, name)\n'
                    '                                 for name, _ in PrepProof._fields_}\n'
                    '        report.update(_save_rows')
    source = change(source, '        "epoch_ns": epoch,',
                    '        "epoch_ns": epoch,\n        "announced_ns": getattr(phase, "announced_ns", None),')
    source = change(source, '            "drain_ns": drain_ns, "epoch_lead_ns": EPOCH_LEAD_NS,',
                    '            "drain_ns": drain_ns, "epoch_lead_ns": EPOCH_LEAD_NS,\n'
                    '            "page_size": os.sysconf("SC_PAGE_SIZE"),')
    return change(source, '    args = parser.parse_args()',
                  '    parser.add_argument("--prefault-arm", choices=("A", "B"), required=True)\n'
                  '    args = parser.parse_args()')


def generator():
    files, expected = deep.generator()
    path = 'sharded/build_engine.py'
    builder = files[path].decode()
    scope = {'__name__': '_prefault_recipe'}
    # Independently apply the new transformation to the original sharded
    # transformation with its pre-receipt cap proof, just as the remote build does.
    original_path = 'extensions/sharded/build_engine.py'
    original = deep.pinned(REPO / original_path, deep.SOURCE_PINS[original_path])
    exec(compile(original, original_path, 'exec'), scope)
    source, header = scope['_engine_sources'](REPO / 'benchmark')
    source, header = timed_source(deep.deeper_engine(source), header)
    source += deep.C_PROOF
    builder = change(builder, '    source, header = _engine_sources(bench_dir)',
                     '    source, header = _engine_sources(bench_dir)\n'
                     '    source, header = timed_source(source, header)')
    helper = ('\nchange = _replace\nCLOCK = ' + repr(CLOCK) + '\nC_TYPES = ' + repr(C_TYPES)
              + '\nC_PREPARE = ' + repr(C_PREPARE) + '\n' + inspect.getsource(timed_source) + '\n')
    builder = change(builder, '\ndef build(bench_dir, library):',
                     helper + '\ndef build(bench_dir, library):')
    files[path] = builder.encode()
    path = 'sharded/client.py'
    files[path] = timed_client(files[path].decode()).encode()
    expected.update({
        'build_engine.py': digest(files['sharded/build_engine.py']),
        'generated_c_sha256_before_receipt': digest(source.encode()),
        'generated_h_sha256': digest(header.encode()),
    })
    return files, expected, source


def admissions(files, source):
    echo = ModuleType('echo_client')
    echo.__file__ = 'bench/echo_client.py'
    exec(compile(files[echo.__file__], echo.__file__, 'exec'), vars(echo))
    # Use the actual pinned validator without swapping a process-wide import.
    helper = change(files['bench/fast_client.py'].decode(), 'import echo_client\n', '')
    namespace = {'echo_client': echo, '__name__': '_prefault_admission',
                 '__file__': 'bench/fast_client.py'}
    exec(compile(helper, namespace['__file__'], 'exec'), namespace)
    require(f'MAX_REQUESTS = {MAX_PHASE},' in source
            and namespace['MAX_PHASE_REQUESTS'] == MAX_PHASE
            and namespace['MAX_TOTAL_REQUESTS'] == MAX_TOTAL
            and echo.MAX_OUTSTANDING_BYTES == CAP, 'original sender admission limits changed')
    result = {}
    for _, case in CASES:
        args = SimpleNamespace(host='10.10.1.1', port=case.port, registered=256, active=ACTIVE,
                               rate=case.rate, warmup=2 * case.rate, count=5 * case.rate,
                               drain_seconds=4)
        namespace['_validate'](args)
        counts = (args.warmup, args.count)
        require(all(0 < count <= MAX_PHASE and count % SHARDS == 0 for count in counts)
                and ACTIVE % SHARDS == 0, 'phase count exceeds compiled sender admission')
        result[case.ident] = dict(warmup=args.warmup, measure=args.count,
                                  rows_per_shard=[count // SHARDS for count in counts],
                                  slots_per_shard=[slots_per_shard(count) for count in counts])
    return result


def prefix(host, files):
    return host['root'] + '/followup/echo-prefault-generator/' + digest(canonical(deep.recipe(files)))


def plan(files, admission):
    frozen = original_plan(files)
    frozen.update(profile=PROFILE, epoch_lead_ns=NS, timing_clock=CLOCK,
                  count_limits=dict(phase=MAX_PHASE, total=MAX_TOTAL),
                  reserve_rate={str(rate): rate * 5 // 4 for rate in RATES},
                  continuation_requires='three qualified B controls at 520000/s',
                  junction_requires='three qualified fresh B reserves at 500000/s')
    for entry in frozen['cases']:
        sequence = entry['sequence']
        entry.update(admission=admission[entry['id']],
                     phase=('controls' if sequence <= CONTROL_END else
                            'reserve' if sequence <= RESERVE_END else 'junction'))
    return frozen


def written_bytes(length, page, offset):
    last = length - 1
    pages = (offset + last) // page + 1
    return pages + int(last != 0 and (offset + last) % page != 0)


def assert_preparation(meta, trial, phase):
    """Verify C-owned preparation before crediting either arm's phase."""
    arm = trial['arm']
    cfg = meta['config']
    epoch = phase['epoch_ns']
    phase_name = phase['name']
    count, first_id = ((trial['warmup'], 0) if phase_name == 'warmup'
                       else (trial['count'], trial['warmup']))
    require(phase_name in ('warmup', 'measure') and phase['count'] == count
            and phase['first_global_id'] == first_id, f'{phase_name}: wrong phase grid')
    announced = phase['announced_ns']
    page = cfg['page_size']
    require(type(announced) is int and announced > 0
            and type(epoch) is int and epoch == announced + NS
            and type(page) is int and 4096 <= page <= 65536 and page & (page - 1) == 0
            and len(phase['shards']) == SHARDS, f'{phase_name}: bad epoch, page size or shard count')

    require(phase['last_intended_ns'] == epoch + (count - 1) * NS // trial['rate']
            and phase['grid_end_exclusive_ns'] == epoch + count * NS // trial['rate'],
            f'{phase_name}: phase boundaries differ from the schedule')
    slots = slots_per_shard(count)
    clearances = set()
    for k, shard in enumerate(phase['shards']):
        proof = shard['preparation']
        enter, returned = (shard[key] for key in ('native_entry_ns', 'native_return_ns'))
        start, end = (shard[key] for key in ('monotonic_entry_ns', 'monotonic_return_ns'))
        placement = dict(cpu=k + 2, affinity=[k + 2])
        require(all(type(proof[key]) is int for key in (*PREP_U64, 'arm', 'shard', 'cpu'))
                and (proof['epoch_ns'], proof['page_size'], proof['arm'], proof['shard'], proof['cpu'])
                == (epoch, page, int(arm == 'B'), k, k + 2)
                and shard['shard_id'] == shard['first_phase_index'] == k
                and shard['phase_index_stride'] == SHARDS and shard['placement_before'] == placement
                and shard['placement_after'] == placement,
                f'{phase_name} shard {k}: wrong arm, placement or preparation identity')
        require(all(type(t) is int for t in (enter, returned, start, end))
                and announced <= enter <= proof['finished_ns'] <= proof['cleared_ns'] < epoch
                and epoch <= returned <= phase['all_workers_done_ns'] and 0 < start < end
                and shard['engine_stats']['start_ns'] == epoch
                and 0 <= shard['engine_stats']['elapsed_ns'] <= returned - epoch,
                f'{phase_name} shard {k}: late or inconsistent preparation clocks')
        # The two clocks advance at nearly the same rate. The outer pair also
        # includes the two Python calls bracketing the native RAW interval.
        require(998 * (returned - enter) <= 1000 * (end - start),
                f'{phase_name} shard {k}: impossible physical clock bracket')
        clearances.add(proof['cleared_ns'])
        for label, want in (('frame', slots * FRAME), ('index', slots * 4)):
            offset = proof[label + '_offset']
            require(0 <= offset < page and proof[label + '_bytes'] == want
                    and proof[label + '_writes'] ==
                    (written_bytes(want, page, offset) if arm == 'B' else 0),
                    f'{phase_name} shard {k}: incorrect {label} page/byte proof')
    require(len(clearances) == 1, f'{phase_name}: shards lack common clearance')


def metadata_attestation(capture, trial, meta, stage):
    original_metadata(capture, trial, meta, stage)
    require(trial['arm'] in ('A', 'B') and trial['profile'] == PROFILE
            and trial['client_argv'][-2:] == ['--prefault-arm', trial['arm']]
            and meta['config']['prefault_arm'] == trial['arm']
            and meta['config']['epoch_lead_ns'] == NS and meta['raw_rows']['clock'] == CLOCK,
            'prefault arm, clock or setup lead mismatch')
    require(type(meta['complete']) is bool and type(meta['control_complete']) is bool,
            'invalid phase completeness flags')
    if meta['complete']:
        require([phase['name'] for phase in meta['phases']] == ['warmup', 'measure'],
                'full warmup and measurement outputs are required')
        workers = meta['workers']
        require(all(worker['shard_id'] == k and worker['requested_cpu'] == k + 2
                    and worker['connection_indices'] == list(range(k, ACTIVE, SHARDS))
                    and not worker['startup_error']
                    and type(worker['native_thread_id']) is int and worker['native_thread_id'] > 0
                    for k, worker in enumerate(workers))
                and len({worker['native_thread_id'] for worker in workers}) == SHARDS,
                'invalid requested or startup worker placement')
        for phase in meta['phases']:
            assert_preparation(meta, trial, phase)
        warm, measure = (phase['shards'] for phase in meta['phases'])
        require(meta['phases'][0]['all_workers_done_ns'] <= meta['phases'][1]['announced_ns']
                and max(shard['monotonic_return_ns'] for shard in warm)
                <= min(shard['monotonic_entry_ns'] for shard in measure),
                'warmup has not closed before the measured phase')


def physical_status(folder, hosts, trial, launches, measure=None):
    if measure is not None:
        # Port counters and launches use adjusted MONOTONIC. Each corresponding
        # native call is bracketed on that clock outside the RAW row interval.
        capture = base.load(folder / 'closed.json')['capture']
        metadata = base.load(folder / capture / 'client/raw/metadata.json')
        shards = metadata['phases'][1]['shards']
        measure = (min(x['monotonic_entry_ns'] for x in shards),
                   max(x['monotonic_return_ns'] for x in shards))
    return original_physical(folder, hosts, trial, launches, measure)


def load_launches(copy, hosts, trial):
    launches = original_launches(copy, hosts, trial)
    for role in base.ROLES:
        require(launches[role]['argv'] == trial[role + '_argv'],
                f'{role}: actual launch argv mismatch')
    return launches


def check_client_intervals(meta, launch_ns, seal_ns):
    require(launch_ns < seal_ns, 'client seal does not follow launch')
    for phase in meta['phases']:
        for k, shard in enumerate(phase['shards']):
            entry = shard.get('monotonic_entry_ns')
            returned = shard.get('monotonic_return_ns')
            if (phase['epoch_ns'] is None and 'monotonic_entry_ns' not in shard
                    and 'monotonic_return_ns' not in shard):
                continue
            require(type(entry) is int and type(returned) is int
                    and launch_ns <= entry < returned < seal_ns,
                    f"{phase['name']} shard {k}: client execution outside launch and unit-empty seal")


def diagnostics(raw, trial, meta, auditors):
    """Describe all preserved rows, including incomplete phases, outside gates."""
    np = auditors['numpy']
    dt = auditors['row_dtype']
    require([phase['name'] for phase in meta['phases']] == ['warmup', 'measure'],
            'missing full phase outputs')
    phases = {}
    prep_errors = {}
    for phase, count in zip(meta['phases'], (trial['warmup'], trial['count']), strict=True):
        name = phase['name']
        require(phase['count'] == count and len(phase['shards']) == SHARDS,
                f'{name}: wrong full phase row count')
        summary = []
        for k, shard in enumerate(phase['shards']):
            filename = f'{name}-shard-{k}.bin'
            path = raw / filename
            require(path.is_file(), f'{name} shard {k}: missing {filename}')
            require(shard['file'] == filename and path.stat().st_size == count // SHARDS * dt.itemsize
                    and base.sha(path) == shard['sha256'], f'{name} shard {k}: raw byte proof mismatch')
            data = np.memmap(path, dtype=dt, mode='r')
            released = data['release'] > 0
            states, totals = np.unique(data['status'], return_counts=True)
            item = dict(shard=k, scheduled=len(data), released=int(np.count_nonzero(released)),
                        completed=int(np.count_nonzero(data['status'] == 1)),
                        statuses={str(a): int(b) for a, b in zip(states, totals, strict=True)})
            epoch = phase['epoch_ns']
            if name == 'measure':
                intended = np.arange(k, count, SHARDS, dtype=np.int64) * NS // trial['rate']
                delay = data['release'].astype(np.int64) - (epoch or 0) - intended
                require(not item['released'] or epoch and np.all(delay[released] >= 0),
                        'invalid measured release clock')
                early = intended < NS // 2
                for window, select in (('first_half_second', early), ('last_four_and_half_seconds', ~early)):
                    sample = delay[select & released]
                    item[window] = dict(scheduled=int(np.count_nonzero(select)), released=len(sample),
                                        over_250us=int(np.count_nonzero(sample > 250_000)),
                                        p99_ns=int(np.partition(sample, (99 * len(sample) - 1) // 100)
                                                   [(99 * len(sample) - 1) // 100]) if len(sample) else None)
            summary.append(item)
        phases[name] = summary
        if phase['epoch_ns'] is not None or any(x['released'] for x in summary):
            try:
                assert_preparation(meta, trial, phase)
            except deep.REPLAY_ERRORS as exc:
                prep_errors[name] = base.describe_error(exc)
    return phases, prep_errors


def replay_trial(root, case, sequence, hosts, identity, stage, auditors):
    folder = root / case.ident
    row = deep.replay_case(folder, case, sequence, hosts, identity, stage, auditors)
    row['raw_evidence_verified'] = False
    if 'capture' not in row:
        return row
    capture = folder / row['capture']
    raw = capture / 'client/raw'
    try:
        closure = base.load(folder / 'closed.json')
        intent = base.load(folder / 'intent.json')
        require(row['started'] <= closure['finished'] < base.STOP_AT,
                'missing or out-of-window closure')
        for role, seal in closure['sealed'].items():
            require(seal['boot'] == hosts[role]['boot'] and seal['unit'] == intent['unit']
                    and type(seal['monotonic_ns']) is int and seal['monotonic_ns'] > 0,
                    f'{role}: wrong boot, unit or time in closure')
        # The serial ledger uses archive closure even when raw evidence cannot be verified.
        row['closure_verified'] = True
        if not (raw / 'metadata.json').is_file():
            return row
        meta = base.load(raw / 'metadata.json')
        phases, problems = diagnostics(raw, intent, meta, auditors)
        row.update(phase_counts=phases, preparation_errors=problems)
        if any(x['released'] for name in problems for x in phases[name]):
            raise ValueError('release rows lack valid pre-epoch shard preparation')
        if row['status'] in ('partial_capture', 'evidence_failed'):
            return row
        if 'launches' not in row:
            row['launches'] = load_launches(capture, hosts, intent)
        require(all(row['launches'][role]['monotonic_ns'] < closure['sealed'][role]['monotonic_ns']
                    for role in base.ROLES), 'closure does not follow both launches')
        check_client_intervals(meta, row['launches']['client']['monotonic_ns'],
                               closure['sealed']['client']['monotonic_ns'])
        exposed = any(shard['released'] > 0 for shard in phases['warmup'])
        row['raw_evidence_verified'] = (not problems and exposed and
                (meta['complete'] is True or row['status'] in ('warmup_ring_overflow','measured_ring_overflow')))
    except deep.REPLAY_ERRORS as error:
        row.update(valid=False, status='evidence_failed', evidence_error=base.describe_error(error))
    return row


def verified_capture(row):
    return row.get('closure_verified') is True and row.get('raw_evidence_verified') is True


def qualified(row):
    if (row['status'] != 'sustained' or not verified_capture(row)
            or row.get('complete') is not True or row.get('physical_clean') is not True
            or row.get('network_clean') is not True):
        return False
    return base.reserve(row) if row['mode'] == 'linux' else base.sustainable(row)


def gate(rows, cases):
    by_id = {r['id']: r for r in rows}
    return all(case.ident in by_id and qualified(by_id[case.ident]) for case in cases)


CONTROLS_B = [case for _, case in CASES[:CONTROL_END] if case.arm == 'B']
RESERVES_B = [case for _, case in CASES[CONTROL_END:RESERVE_END]]


def decision(rows, continuation_ok, junction_ok):
    controls = rows[:CONTROL_END]
    controls_verified = len(controls) == CONTROL_END and all(verified_capture(row) for row in controls)
    reference_520 = controls_verified and gate(rows, CONTROLS_B)
    reference_500 = gate(rows, RESERVES_B) and continuation_ok
    armed = reference_520 and reference_500 and junction_ok
    lookup = {(row['mode'], row['rate'], row['rep']): row for row in rows}
    arms = {}
    for mode in base.ARMS:
        rungs = []
        for rate, supported in zip(RATES, (reference_500, reference_520), strict=True):
            trials = [lookup.get((mode, rate, rep), {'status': 'unstarted'}) for rep in REPS]
            rungs.append(dict(rate=rate, reserve_rate=rate * 5 // 4, reserve_qualified=supported,
                              statuses=[row['status'] for row in trials],
                              sustainable=sum(qualified(row) for row in trials if 'mode' in row),
                              adverse=sum(row['status'] == 'measured_adverse'
                                          and verified_capture(row)
                                          and row.get('complete') is True
                                          and row.get('physical_clean') is True
                                          and base.adverse(row) for row in trials)))
        lower = max((r['rate'] for r in rungs
                     if armed and r['sustainable'] == 3 and r['reserve_qualified']), default=None)
        upper = min((r['rate'] for r in rungs
                     if lower is not None and r['rate'] > lower
                     and r['adverse'] == 3 and r['reserve_qualified']), default=None)
        arms[mode] = dict(lower=lower, upper=upper, rungs=rungs,
                          status='bracketed' if upper else 'lower_bound' if lower else 'unresolved')
    return dict(controls='go' if reference_520 else 'no-go',
                junction='go' if armed else 'no-go',
                continuation_receipt=continuation_ok, junction_receipt=junction_ok, arms=arms)


def ledger(root, rows):
    """Require an ordered prefix of intents, with positive predecessor closure."""
    base_time = 0
    gap = False
    tokens = set()
    for (_, case), row in zip(CASES, rows, strict=True):
        path = root / case.ident / 'intent.json'
        if not path.is_file():
            gap = True
            continue
        intent = base.load(path)
        require(not gap and intent['started'] >= base_time and intent['token'] not in tokens,
                f'{case.ident}: unordered, overlapping or duplicate intent')
        tokens.add(intent['token'])
        if row.get('closure_verified') is not True:
            gap = True
        else:
            base_time = row['finished']
            require(intent['started'] <= base_time < base.STOP_AT,
                    f'{case.ident}: invalid closure window')


def admission_record(root, rows, take, admitted_at):
    require(len(rows) >= take, 'missing predecessor trials')
    for row in rows[:take]:
        require(row.get('closure_verified') is True,
                f"{row['id']}: predecessor lacks a verified closed archive")
        if row.get('raw_evidence_verified') is not True:
            detail = row.get('evidence_error', {}).get('message', row['status'])
            raise ValueError(f"{row['id']}: predecessor raw evidence is unverified ({detail})")
    require(type(admitted_at) in (int, float)
            and max(row['finished'] for row in rows[:take]) <= admitted_at
            and base.can_start(admitted_at, 130), 'admission outside the launch or closure window')
    if len(rows) > take and 'started' in rows[take]:
        require(admitted_at <= rows[take]['started'], 'admission does not precede dependent trial')
    # Closure binds both archives. Digest relative evidence rather than replay
    # exception text so restored archives can be verified from another root.
    names = ('intent.json', 'closed.json', 'before.json', 'after.json', 'ports-before.json',
             'ports-after.json', 'server-seal.json', 'server-exit.json', 'client-exit.json')
    predecessors = {}
    for row in rows[:take]:
        folder = root / row['id']
        files = {name: base.sha(folder / name) for name in names if (folder / name).is_file()}
        require({'intent.json', 'closed.json'} <= files.keys(), 'missing predecessor artifacts')
        predecessors[row['id']] = dict(status=row['status'], sha256=files)
    return dict(profile=PROFILE, admitted_at=admitted_at, last_predecessor=take,
                plan_sha256=base.sha(root / 'fixed-plan.json'),
                stage_sha256=base.sha(root / 'client-stage.json'), predecessors=predecessors)


def admission_gate(root, rows, kind, *, create=False):
    if kind == 'reserve':
        take, controls = CONTROL_END, CONTROLS_B
    else:
        take, controls = RESERVE_END, RESERVES_B
    path = root / (kind + '-admission.json')
    require(gate(rows, controls), f'{kind}: all three B reference trials must qualify')
    if create and not path.exists():
        deep.archive_input(path, canonical(admission_record(root, rows, take, time.time())))
    require(path.is_file(), f'{kind}: missing admission receipt')
    receipt = base.load(path)
    expect = admission_record(root, rows, take, receipt['admitted_at'])
    require(path.read_bytes() == canonical(expect), f'{kind}: admission receipt mismatch')


def check_admission(root, rows, kind, *, create=False):
    try:
        admission_gate(root, rows, kind, create=create)
    except deep.REPLAY_ERRORS as error:
        return base.describe_error(error)
    return None


def observed_rows(root, hosts, identity, stage):
    auditors = deep.private_auditors()
    rows = [replay_trial(root, case, sequence, hosts, identity, stage, auditors)
            for sequence, case in CASES]
    ledger(root, rows)
    return rows


def report(root, frozen, rows):
    reserve_error = check_admission(root, rows, 'reserve')
    junction_error = (check_admission(root, rows, 'junction') if reserve_error is None
                      else '500000/s reserve stage was not admitted')
    result = dict(plan=frozen, stage_sha256=base.sha(root / 'client-stage.json'), trials=rows,
                  status_counts=dict(Counter(row['status'] for row in rows)),
                  decision=decision(rows, reserve_error is None, junction_error is None),
                  admission_errors=dict(reserve=reserve_error, junction=junction_error))
    raw = canonical(result)
    path = root / 'replay' / digest(raw) / 'summary.json'
    deep.archive_input(path, raw)
    return path, result['decision']


def adapt(name, edits):
    """Specialize exact anchors in the private pinned implementation."""
    source = inspect.getsource(getattr(deep, name))
    for old, new in edits:
        source = change(source, old, new)
    exec(compile(source, f'{deep.__file__}:{name} for {PROFILE}', 'exec'), vars(deep))


original_plan = deep.plan
original_metadata = deep.metadata_attestation
original_physical = deep.physical_status
original_launches = deep.load_launches


def bind_runner():
    deep.schedule = schedule
    deep.prefix = prefix
    deep.metadata_attestation = metadata_attestation
    deep.physical_status = physical_status
    deep.load_launches = load_launches
    deep.SOURCE_PINS = {
        **deep.SOURCE_PINS, 'extensions/sharded/deeper_capacity.py': PIN,
        'extensions/sharded/prefault_capacity.py': source_digest(Path(__file__)),
        PROTOCOL: '2aea46676b7d73ef3333b4cc9f5a0dd392dd277b27fafe3c48c9540b137f477f',
    }
    deep.LAUNCH_GATE = change(deep.LAUNCH_GATE, 'monotonic_ns=mono, files=files,',
                              'monotonic_ns=mono, files=files, argv=argv,')
    deep.PROFILE = PROFILE
    deep.CASES = CASES
    deep.slots_per_shard = slots_per_shard
    adapt('trial_record', [
        ("    base.require(len(token)", "    base.require((sequence, case) in CASES, 'unplanned case')\n"
         "    base.require(len(token)"),
        ('/followup/echo-deeper/', '/followup/echo-prefault/'),
        ('    deploy = role_hashes(', "    client += ['--prefault-arm', case.arm]\n"
         '    deploy = role_hashes('),
        ('    trial = dict(client_placement=', '    trial = dict(profile=PROFILE, client_placement='),
        ('    trial[\'launch_argv\'] = {}',
         "    trial['admission'] = dict(warmup=trial['warmup'], measure=trial['count'],\n"
         "        rows_per_shard=[trial[k] // 8 for k in ('warmup', 'count')],\n"
         "        slots_per_shard=[slots_per_shard(trial[k]) for k in ('warmup', 'count')])\n"
         "    trial['launch_argv'] = {}"),
    ])
    adapt('campaign_inputs', [
        ('def campaign_inputs(root, files, *, initialize=False):',
         'def campaign_inputs(root, files, expected_plan, *, initialize=False):'),
        ('    expected_plan = plan(files)\n', ''),
    ])
    adapt('run', [
        ('def run(root, hosts, identity, stage):\n    cases = list(enumerate(schedule(), 1))',
         'def run(root, hosts, identity, stage, cases):'),
        ('                token = uuid.uuid4().hex',
         "                token = 'fab1' + uuid.uuid4().hex[4:]"),
    ])


bind_runner()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT, help='campaign directory')
    parser.add_argument('action', choices=('plan', 'stage', 'controls', 'continuation', 'replay'))
    args = parser.parse_args()
    root = args.root.resolve()
    require(__debug__, 'assertions are required by the pinned replay and physical guards')
    files, expected, generated = generator()
    frozen = plan(files, admissions(files, generated))
    if args.action == 'plan':
        print(canonical(frozen).decode(), end='')
        return
    if args.action == 'replay':
        hosts, identity, vanilla = deep.campaign_inputs(root, files, frozen)
        stage = deep.load_stage(root, hosts['client'], files, expected, vanilla)
        rows = observed_rows(root, hosts, identity, stage)
        path, outcome = report(root, frozen, rows)
        print(json.dumps(dict(report=str(path), decision=outcome)))
        return

    # The lead owns the pair and invokes these actions in an exclusive epoch.
    require(root == ROOT.resolve(), 'live actions require the dedicated default campaign directory')
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / '.operator.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            hosts, identity, vanilla = deep.campaign_inputs(
                root, files, frozen, initialize=args.action == 'stage')
            if args.action == 'stage':
                stage = deep.stage(root, hosts, identity, vanilla, files, expected)
                print(stage['prefix'])
                return
            stage = deep.load_stage(root, hosts['client'], files, expected, vanilla)
            rows = observed_rows(root, hosts, identity, stage)
            if args.action == 'controls':
                deep.run(root, hosts, identity, stage, CASES[:CONTROL_END])
            else:
                error = check_admission(root, rows, 'reserve', create=True)
                if error is None:
                    deep.run(root, hosts, identity, stage, CASES[:RESERVE_END])
                    rows = observed_rows(root, hosts, identity, stage)
                    error = check_admission(root, rows, 'junction', create=True)
                    if error is None:
                        deep.run(root, hosts, identity, stage, CASES)
                if error is not None:
                    base.event(root, 'continuation-no-go', error)
                    print(error, file=sys.stderr)
            rows = observed_rows(root, hosts, identity, stage)
            path, outcome = report(root, frozen, rows)
            print(json.dumps(dict(report=str(path), decision=outcome)))
        except (KeyboardInterrupt, *deep.REPLAY_ERRORS) as error:
            base.event(root, 'campaign-error', base.describe_error(error))
            raise


if __name__ == '__main__':
    try:
        main()
    except deep.REPLAY_ERRORS as error:
        raise SystemExit(base.describe_error(error)) from error
