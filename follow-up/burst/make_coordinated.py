"""Build the multi-service client's explicit common-clock origin from the validated single-service client."""
from pathlib import Path
base=Path(__file__).resolve().parent;s=(base/'mc_probe.c').read_text()
old='''            t0 = now + LEAD_NS;
            failure = run_schedule(conns, rows, count, wire, t0);'''
assert s.count(old)==1
s=s.replace(old,'''            uint64_t requested;
            const char *origin = getenv("MC_COMMON_EPOCH_NS");
            if (!origin || !decimal(origin, &requested) || requested <= now ||
                requested - now > UINT64_C(5000000000) ||
                requested > UINT64_MAX - DRAIN_NS - rows[count-1].offset) {
                failure = "common_epoch_missed_or_invalid";
            } else {
                t0 = requested;
                failure = run_schedule(conns, rows, count, wire, t0);
            }''')
(base/'mc_coordinated.c').write_text(s)
