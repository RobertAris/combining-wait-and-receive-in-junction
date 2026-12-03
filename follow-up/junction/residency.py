"""Offline reduction of CPU4 sched_switch rows from perf script --ns."""

import re


# Standalone diagnostics start with a record type or a loss message.
_LOSS_RECORD = re.compile(
    r"[ \t]*(?:PERF_RECORD_LOST(?:_SAMPLES)?"
    r"|lost[ \t]+(?:[0-9]+[ \t]+)?(?:events|samples|chunks)"
    r"|dropped[ \t]+[0-9]+[ \t]+(?:events|samples)|failed to keep up)\b",
    re.IGNORECASE,
)
_HEADER = re.compile(
    r"[ \t]*(.*?)[ \t]+(-1|[0-9]+)(?:[ \t]*/[ \t]*|[ \t]+)(-1|[0-9]+)[ \t]+\[([0-9]+)\]"
    r"[ \t]+([0-9]+)\.([0-9]{9}):[ \t]+(\S+):[ \t]*(.+)"
)
# Both payloads print comm verbatim. Match the field markers so spaces and
# colons in the names cannot be mistaken for TID separators.
_VERBOSE_PREV = re.compile(
    r"[ \t]+prev_pid=([0-9]+)[ \t]+prev_prio=-?[0-9]+[ \t]+prev_state=\S+"
    r"[ \t]+==>[ \t]+next_comm="
)
_VERBOSE_NEXT = re.compile(r"[ \t]+next_pid=([0-9]+)[ \t]+next_prio=-?[0-9]+$")
_COMPACT_PREV = re.compile(r":([0-9]+)[ \t]+\[-?[0-9]+\][ \t]+\S+[ \t]+==>[ \t]+")
_COMPACT_NEXT = re.compile(r":([0-9]+)[ \t]+\[-?[0-9]+\]$")


def _switch_tids(detail, line_number):
    tids = None
    for prefix, prev_field, next_field in (
        ("prev_comm=", _VERBOSE_PREV, _VERBOSE_NEXT),
        ("", _COMPACT_PREV, _COMPACT_NEXT),
    ):
        if not detail.startswith(prefix):
            continue
        prev = prev_field.search(detail, len(prefix))
        if prev is None:
            continue
        following = next_field.search(detail, prev.end())
        if following is None:
            continue
        if tids is not None or prev_field.search(detail, prev.end(), following.start()):
            raise ValueError(f"line {line_number}: ambiguous sched_switch payload")
        tids = int(prev[1]), int(following[1])
    if tids is None:
        raise ValueError(f"line {line_number}: undecodable sched_switch payload")
    return tids


def describe(lines, left_ns, right_ns, foreground_tid, worker_tid):
    """Summarize ownership and complete handoffs within [left_ns, right_ns).

    Provide one CPU's complete, ordered perf script output as text lines. Rows
    at equal timestamps retain trace order. Every handoff switch must be in the
    window. The complete idle gaps give an upper bound on potentially avoidable
    idle time for those handoffs. CPU ownership alone cannot establish whether
    the worker was runnable. Loss indications or observable gaps raise ValueError.
    """
    if any(type(value) is not int for value in (left_ns, right_ns, foreground_tid, worker_tid)):
        raise ValueError("window bounds and task TIDs must be integers")
    if not 0 <= left_ns < right_ns:
        raise ValueError("expected a nonempty monotonic window")
    if foreground_tid <= 0 or worker_tid <= 0 or foreground_tid == worker_tid:
        raise ValueError("expected distinct positive foreground and worker TIDs")

    categories = {foreground_tid: "foreground", worker_tid: "worker", 0: "idle"}
    residency = dict(foreground=0, worker=0, idle=0, other=0)
    last_stamp = owner = idle_start = None
    switches = direct = idle_gaps = idle_ns = 0

    for number, line in enumerate(lines, 1):
        if not isinstance(line, str):
            raise ValueError(f"line {number}: expected a text line")
        if not line.strip():
            continue
        row = line.removesuffix("\n").removesuffix("\r").rstrip(" \t")
        if any(char in row for char in "\r\n\x00\ufffd"):
            raise ValueError(f"line {number}: invalid characters in perf script row")
        header = _HEADER.fullmatch(row)
        if header is None:
            if _LOSS_RECORD.match(row):
                raise ValueError(f"line {number}: perf reported lost events or samples")
            raise ValueError(f"line {number}: expected a perf script row")
        comm, pid, tid, cpu, seconds, nanos, event, detail = header.groups()
        if len(comm.encode("utf-8", "surrogateescape")) > 15:
            raise ValueError(f"line {number}: extra diagnostic text or invalid task comm")
        if int(cpu) != 4 or event != "sched:sched_switch":
            raise ValueError(f"line {number}: expected a CPU4 sched_switch event")
        stamp = int(seconds) * 1_000_000_000 + int(nanos)
        prev, following = _switch_tids(detail, number)
        exiting_kworker = (comm == ":-1" and pid == tid == "-1"
                           and prev not in categories
                           and re.fullmatch(r"kworker/dying:\d+ \[\d+\] X ==> swapper/4:0 \[\d+\]", detail))
        if (not exiting_kworker and (int(pid) < 0 or int(tid) != prev)) or prev == following:
            raise ValueError(f"line {number}: inconsistent sched_switch TIDs")

        if last_stamp is None:
            if stamp > left_ns:
                raise ValueError("missing switch at or before the window start")
        else:
            if stamp < last_stamp:
                raise ValueError(f"line {number}: switch timestamp moved backwards")
            if prev != owner:
                raise ValueError(f"line {number}: discontinuity in CPU4 ownership")
            overlap = min(stamp, right_ns) - max(last_stamp, left_ns)
            if overlap > 0:
                residency[categories.get(prev, "other")] += overlap

        if left_ns <= stamp < right_ns:
            switches += 1
            if prev == foreground_tid and following == worker_tid:
                direct += 1
            if idle_start is not None and following == worker_tid:
                idle_gaps += 1
                idle_ns += stamp - idle_start
            # Only the immediate successor of a foreground-to-idle switch
            # can complete its handoff, and both rows must be in the window.
            idle_start = stamp if prev == foreground_tid and following == 0 else None
        last_stamp, owner = stamp, following

    if last_stamp is None or last_stamp < right_ns:
        raise ValueError("missing switch at or after the window end")

    return dict(
        residency_ns=residency,
        window_ns=right_ns - left_ns,
        switches_in_window=switches,
        lc_to_worker_direct=direct,
        lc_to_worker_idle_gaps=idle_gaps,
        lc_to_worker_idle_ns=idle_ns,
    )
