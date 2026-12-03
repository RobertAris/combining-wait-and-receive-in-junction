"""Generate the separate per-completed-echo hold control from the primary source."""
from pathlib import Path
base=Path(__file__).resolve().parent;s=(base/'echo_server.c').read_text()
def once(old,new):
    global s
    if s.count(old)!=1:raise ValueError(old)
    s=s.replace(old,new)
a='static bool echo_frame(struct server *server, int fd, const unsigned char *frame)'
once(a,'static bool hold_batch(uint64_t hold_us);\nstatic uint64_t frame_hold_calls;\n\n'+a)
a='    // Bracket guest sampling with host markers. The host start marker leads'
once(a,'''    if (!hold_batch(server->options.hold_us))
        return false;
    ++frame_hold_calls;
'''+a)
once('    bool ok = !has_data || hold_batch(server->options.hold_us);','    bool ok = true;')
a='    const struct lease_stats *stats = &server->leases;'
once(a,'''    if (frame_hold_calls != server->warmup_completed + server->measured_completed)
        return false;
    if (fprintf(stderr, "FRAME_HOLDS %" PRIu64 "\\n", frame_hold_calls) < 0)
        return false;
'''+a)
(base/'frame_control.c').write_text(s)
