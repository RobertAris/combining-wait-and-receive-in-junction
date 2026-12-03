"""Reconstruct both sched.c patches and test the real CPU scan and selection offline."""

import errno
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile


HERE = Path(__file__).resolve().parent
STOCK = HERE.parents[1] / (
    "artifacts/extension-2026-12-02/burst/junction-focus/ctrl-inputs/sched.c"
)
STOCK_SHA256 = "f5fbaa6afaaab4cb9654ff868fa16e663f0ed7999736a5bdd44da797709af36c"
SHARED_SHA256 = "e4cd12ca12d1d127ee1914551cc0e6c72fe502c8720a6d7b2516a291564e6b4d"
SCAN = "static int sched_scan_node(int node)\n{"

# A single-word bitmap with the upstream end-of-search sentinel and checked access.
# Each invocation starts with fresh globals, as at iokernel startup.
STUBS = r"""
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

enum { NCPU = 16, NNUMA = 2 };
typedef unsigned int bitmap_t[1];
static bitmap_t sched_allowed_cores, input_allowed_cores;
static bool allowed_cores_supplied;
static unsigned int sched_siblings[NCPU], sched_ctrl_core, sched_dp_core;
static unsigned int sched_cores_tbl[NCPU];
static int sched_cores_nr, cpu_count = NCPU, numa_count = NNUMA, managed_numa_node;
static struct { bool noht, nobw; } cfg;
static struct { bitmap_t cores; } socket_state[NNUMA];
static struct cpu_info {
    int package;
    bitmap_t thread_siblings_mask;
} cpu_info_tbl[NCPU];
static const int ias_ops = 0, numa_ops = 1;
static const int *sched_ops;

static void bitmap_init(bitmap_t map, int count, bool value)
{
    assert(count >= 0 && count <= NCPU);
    *map = value ? (1u << count) - 1u : 0;
}

static bool bitmap_test(const bitmap_t map, unsigned int cpu)
{
    assert(cpu < NCPU);
    return (*map & (1u << cpu)) != 0;
}

static void bitmap_set(bitmap_t map, unsigned int cpu)
{
    assert(cpu < NCPU);
    *map |= 1u << cpu;
}

static void bitmap_clear(bitmap_t map, unsigned int cpu)
{
    assert(cpu < NCPU);
    *map &= ~(1u << cpu);
}

static int bitmap_find_next_set(const bitmap_t map, int count, int start)
{
    for (int cpu = start; cpu < count; cpu++)
        if (bitmap_test(map, cpu))
            return cpu;
    return count;
}

static int bitmap_popcount(const bitmap_t map, int count)
{
    int bits = 0;
    for (int cpu = 0; cpu < count; cpu++)
        bits += bitmap_test(map, cpu);
    return bits;
}

#define bitmap_for_each_set(map, count, cpu) \
    for ((cpu) = bitmap_find_next_set(map, count, 0); (cpu) < (count); \
         (cpu) = bitmap_find_next_set(map, count, (cpu) + 1))

#define log_err(...) do { fprintf(stderr, __VA_ARGS__); fputc('\n', stderr); } while (0)
#define log_info(...) ((void)0)

static int pin_calls, pin_tid, pin_result;
static unsigned int pin_cpu;

int pin_thread(int tid, unsigned int cpu)
{
    assert(cpu < NCPU);
    pin_calls++;
    pin_tid = tid;
    pin_cpu = cpu;
    return pin_result;
}
"""

DRIVER = r"""
int main(int argc, char **argv)
{
    assert(argc == 8);
    allowed_cores_supplied = strcmp(argv[1], "implicit") != 0;
    if (allowed_cores_supplied)
        *input_allowed_cores = strtoul(argv[1], NULL, 16);
    bool two = strcmp(argv[2], "two") == 0;
    bool missing_sibling = strcmp(argv[2], "missing-sibling") == 0;
    bool missing_pair = strcmp(argv[2], "missing-pair") == 0;
    bool unscanned = strcmp(argv[2], "unscanned") == 0;
    if (unscanned) numa_count = 1;
    if (two) {
        cpu_count = 2;
        numa_count = 1;
    }
    managed_numa_node = atoi(argv[3]);
    cfg.noht = atoi(argv[4]);
    cfg.nobw = atoi(argv[5]);
    sched_ops = atoi(argv[6]) ? &ias_ops : &numa_ops;
    pin_result = atoi(argv[7]);

    /* CPUs 0..7 have nonadjacent SMT siblings at 8..15.
     * Both siblings are on the same node, with 6/14 and 7/15 on node 1.
     */
    for (int cpu = 0; cpu < cpu_count; cpu++) {
        struct cpu_info *info = &cpu_info_tbl[cpu];
        info->package = unscanned ? (cpu == 3 || cpu == 11) : (!two && cpu % 8 >= 6);
        if ((missing_sibling && cpu == 0) ||
            (missing_pair && (cpu == 3 || cpu == 11)))
            continue;
        bitmap_set(info->thread_siblings_mask, cpu);
        if (!two)
            bitmap_set(info->thread_siblings_mask, cpu ^ 8);
    }

    int ret = sched_init();
    printf("result %d\npin %d %d %u\n", ret, pin_calls, pin_tid, pin_cpu);
    if (ret == 0) {
        printf("roles %u %u\nmask %x\napp", sched_ctrl_core, sched_dp_core,
               *sched_allowed_cores);
        for (int i = 0; i < sched_cores_nr; i++)
            printf(" %u", sched_cores_tbl[i]);
        printf("\n");
    }
    return 0;
}
"""


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def reconstruct(directory, stock, patch):
    source = directory / "iokernel/sched.c"
    source.parent.mkdir(parents=True)
    source.write_bytes(stock)

    def apply(*args):
        # Apply to an independent plain directory, without a checkout or index.
        return subprocess.run(
            ["git", "apply", *args, "-"], cwd=directory, input=patch,
            check=True, stdout=subprocess.PIPE,
        ).stdout

    stats = apply("--numstat").splitlines()
    if len(stats) != 1 or stats[0].split(b"\t")[2:] != [b"iokernel/sched.c"]:
        raise AssertionError(f"Expected a patch to iokernel/sched.c only, got {stats!r}")
    apply()
    patched = source.read_bytes()
    apply("--reverse")
    if source.read_bytes() != stock:
        raise AssertionError("Patch reversal did not recover the pinned stock source")
    return patched


def build(directory, source):
    # The pinned sched.c ends after sched_init. Compile both functions verbatim.
    _, marker, body = source.decode().partition(SCAN)
    if not marker or SCAN in body or "int sched_init(void)\n{" not in body:
        raise AssertionError("Could not locate the scheduler scanner and initializer")
    fixture = directory / "fixture.c"
    fixture.write_text(STUBS + marker + body + DRIVER)
    executable = directory / "fixture"
    subprocess.run(
        ["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", str(fixture),
         "-o", str(executable)],
        check=True,
    )
    return executable


def cpu_mask(cpus):
    mask = 0
    for cpu in cpus:
        mask |= 1 << cpu
    return f"{mask:x}"


def check_case(executable, name, cpus, *, share=None, noht=1, nobw=1, ias=1,
               node=-1, topology="smt", pin_result=0, rc=0, error="",
               roles=None, app=(), pin=None):
    env = os.environ.copy()
    env.pop("CALADAN_SHARE_CONTROL", None)
    if share is not None:
        env["CALADAN_SHARE_CONTROL"] = share
    allowed = "implicit" if cpus is None else cpu_mask(cpus)
    result = subprocess.run(
        [str(executable), allowed, topology, str(node), str(noht), str(nobw),
         str(ias), str(pin_result)],
        env=env, check=True, capture_output=True, text=True,
    )
    expected = [f"result {rc}", "pin 0 0 0" if pin is None else f"pin 1 0 {pin}"]
    if rc == 0:
        ctrl, dp = roles
        expected.extend(
            [f"roles {ctrl} {dp}", f"mask {cpu_mask(app)}",
             " ".join(["app", *map(str, app)])]
        )
    actual = result.stdout.splitlines()[-len(expected):]
    diagnostic = result.stderr.strip()
    if actual != expected or diagnostic != error:
        raise AssertionError(
            f"{executable.parent.name}/{name}: expected {expected!r}, {error!r}; "
            f"got {result.stdout!r}, {diagnostic!r}"
        )


def check_variant(executable, variant):
    def case(name, cpus, **kwargs):
        check_case(executable, name, cpus, **kwargs)

    def reject(name, cpus, error, **kwargs):
        case(name, cpus, rc=-errno.EINVAL, error=error, **kwargs)

    case("default", [2, 3, 4], roles=(2, 3), app=(4,))
    case("stock SMT", [0, 4, 8, 12], noht=0, roles=(0, 8), app=(4, 12))
    reject("default two CPUs", [3, 4], "sched: 2 is not enough cores")
    if variant == "stock":
        return

    for disabled in ("0", ""):
        case(f"disabled {disabled!r}", [2, 3, 4], share=disabled, roles=(2, 3), app=(4,))
    reject("disabled two CPUs", [3, 4], "sched: 2 is not enough cores", share="0")
    case("shared three CPUs", [2, 3, 4], share="1", roles=(3, 3), app=(2, 4), pin=3)
    case("shared four CPUs with application SMT", [2, 3, 4, 12],
         share="1", roles=(3, 3), app=(2, 4), pin=3)
    case("shared three-CPU pin failure", [2, 3, 4], share="1", pin=3,
         pin_result=-errno.EPERM, rc=-errno.EPERM,
         error=f"sched: CALADAN_SHARE_CONTROL failed to pin to CPU 3: {-errno.EPERM}")
    reject("invalid opt-in", [3, 4], "sched: CALADAN_SHARE_CONTROL must be 0 or 1",
           share="01")
    for flag in ("noht", "nobw", "ias"):
        reject(f"missing {flag}", [3, 4],
               "sched: CALADAN_SHARE_CONTROL=1 requires noht, nobw, and IAS",
               share="1", **{flag: 0})
    reject("no explicit list", None, "sched: 2 is not enough cores", share="1", topology="two")
    reject("zero eligible", [7, 15], "sched: 0 is not enough cores", share="1", node=0)
    reject("one eligible", [3, 7], "sched: 1 is not enough cores", share="1", node=0)
    reject("one distinct CPU", [3, 3], "sched: 1 is not enough cores", share="1")

    if variant == "shared":
        reject("prior patch rejects two CPUs", [3, 4], "sched: 2 is not enough cores", share="1")
        return

    case("two CPUs", [3, 4], share="1", roles=(3, 3), app=(4,), pin=3)
    case("two CPUs with singleton sibling masks", [0, 1],
         share="1", topology="two", roles=(0, 0), app=(1,), pin=0)
    case("nonadjacent CPUs on different cores", [3, 7],
         share="1", roles=(3, 3), app=(7,), pin=3)
    case("two eligible after NUMA filtering", [3, 4, 7],
         share="1", node=0, roles=(3, 3), app=(4,), pin=3)
    reject("nonadjacent SMT siblings", [3, 11],
           "sched: CALADAN_SHARE_CONTROL requires two distinct physical cores", share="1")
    reject("SMT siblings on unscanned package", [3, 11],
           "sched: CALADAN_SHARE_CONTROL requires two distinct physical cores",
           share="1", topology="unscanned")
    for cpus in ([3, 11], [3, 4], [2, 11]):
        reject(f"missing sibling mask for selected CPUs {cpus}", cpus,
               "sched: CALADAN_SHARE_CONTROL requires valid CPU sibling masks",
               share="1", topology="missing-pair")
    case("two-CPU pin failure", [3, 7], share="1", pin=3,
         pin_result=-errno.EPERM, rc=-errno.EPERM,
         error=f"sched: CALADAN_SHARE_CONTROL failed to pin to CPU 3: {-errno.EPERM}")
    reject("dataplane CPU sentinel", [0, 4, 8, 12],
           "sched: no eligible dataplane core", topology="missing-sibling", noht=0)


def main():
    stock = STOCK.read_bytes()
    shared = (HERE / "control-share.patch").read_bytes()
    two = (HERE / "control-share-two.patch").read_bytes()
    if (sha256(stock), sha256(shared)) != (STOCK_SHA256, SHARED_SHA256):
        raise AssertionError("Saved stock scheduler or accepted shared-control patch hash changed")

    with tempfile.TemporaryDirectory(prefix="control-share-two-") as tmp:
        for variant, patch in (("stock", None), ("shared", shared), ("two", two)):
            directory = Path(tmp) / variant
            directory.mkdir()
            source = stock if patch is None else reconstruct(directory, stock, patch)
            check_variant(build(directory, source), variant)
            print(f"PASS {variant} sched.c sha256 {sha256(source)}", flush=True)
            if patch is not None:
                print(f"PASS {variant} reversible patch sha256 {sha256(patch)}", flush=True)


if __name__ == "__main__":
    main()
