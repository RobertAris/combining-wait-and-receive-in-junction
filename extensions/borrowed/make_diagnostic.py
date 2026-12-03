"""Generate a separate instrumented echo ELF's source from the benchmark source."""
from pathlib import Path

base=Path(__file__).resolve().parent
code=(base/'echo_server.c').read_text()
def insert(anchor, replacement):
    global code
    if code.count(anchor)!=1:raise ValueError('diagnostic anchor missing or ambiguous: '+anchor)
    code=code.replace(anchor,replacement)

anchor='static bool native_batch(struct server *server)'
insert(anchor,r'''
struct diagnostic_batch {
    uint64_t acquired, hold_start, hold_end, release_start, released;
    uint64_t payload, backing;
    unsigned int small, large;
    bool measured;
};
static struct diagnostic_batch diagnostic_rows[250000];
static size_t diagnostic_count;

static uint64_t diagnostic_clock(void)
{
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t) != 0) {
        perror("diagnostic clock");
        exit(1);
    }
    return (uint64_t)t.tv_sec * UINT64_C(1000000000) + (uint64_t)t.tv_nsec;
}
''' + anchor)
anchor='    uint64_t payload = 0, backing = 0;'
insert(anchor,'''    struct diagnostic_batch d = {.acquired = diagnostic_clock(),
        .measured = server->warmup_completed == server->options.warmup};
'''+anchor)
anchor='            backing += borrowed ? results.spans[i].backing_bytes : 0;'
insert(anchor,anchor+'''
            if (borrowed) {
                if (results.spans[i].backing_bytes <= 128) ++d.small;
                else ++d.large;
            }''')
anchor='    bool ok = !has_data || hold_batch(server->options.hold_us);'
insert(anchor,'    d.hold_start = diagnostic_clock();\n'+anchor+'\n    d.hold_end = diagnostic_clock();')
anchor='    if (stats->outstanding && !release_batch(server))\n        ok = false;'
insert(anchor,'''    d.release_start = diagnostic_clock();
'''+anchor+'''
    d.released = diagnostic_clock();
    if (has_data && ok) {
        if (diagnostic_count == sizeof(diagnostic_rows)/sizeof(diagnostic_rows[0])) {
            fputs("diagnostic output capacity exceeded\\n", stderr);
            return false;
        }
        d.payload = payload;
        d.backing = backing;
        diagnostic_rows[diagnostic_count++] = d;
    }''')
anchor='    const struct lease_stats *stats = &server->leases;'
insert(anchor,r'''    for (size_t j=0; j<diagnostic_count; ++j) {
        const struct diagnostic_batch *d = &diagnostic_rows[j];
        if (fprintf(stderr, "DIAG,%d,%u,%u,%" PRIu64 ",%" PRIu64 ",%" PRIu64
                ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 "\n",
                d->measured, d->small, d->large, d->payload, d->backing, d->acquired,
                d->hold_start, d->hold_end, d->release_start, d->released) < 0)
            return false;
    }
''' +anchor)
(base/'diagnostic_echo.c').write_text(code)
