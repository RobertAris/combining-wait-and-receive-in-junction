#!/usr/bin/env python3
"""Fold Linux perf script --ns callchains for one process's main thread."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re


_IDS = re.compile(r"([0-9]+)/([0-9]+)(?:[ \t]+|$)")
_HEADER = re.compile(
    r"([^ \t]+)[ \t]+([0-9]+)\.([0-9]{9}):(?:[ \t]+(.*))?"
)
# perf prints a CPU mode followed by an event-specific misc modifier.
_MISC = re.compile(r"[KUHGg?](?:M|E|Sp?)?")
_PERIOD = re.compile(r"[0-9]+")
_FRAME = re.compile(r"([0-9a-fA-F]{1,16})[ \t]+(.+)")
_UNKNOWN = "[unknown]"
_ESCAPE = str.maketrans({"\\": r"\\", ";": r"\x3b", "\n": r"\n", "\r": r"\r"})


def _blocks(lines, path):
    block = []
    for number, raw in enumerate(lines, 1):
        line = raw.removesuffix("\n").removesuffix("\r")
        text = line.strip()
        if text:
            if block and _IDS.match(text):
                raise ValueError(f"{path}:{number}: missing blank line before sample")
            if block or not text.startswith("#"):
                block.append((number, line))
        elif block:
            yield block
            block = []
    if block:
        yield block


def _location(location):
    # Work back from the DSO so C++ signatures and DSOs such as (x (deleted))
    # retain their parentheses.
    depth = 0
    if location.endswith(")"):
        for index in range(len(location) - 1, 0, -1):
            char = location[index]
            if char == ")":
                depth += 1
            elif char == "(":
                depth -= 1
                if depth == 0:
                    symbol = location[:index].rstrip()
                    dso = location[index + 1:-1].strip()
                    if symbol and dso and location[index - 1].isspace():
                        return symbol, dso
                    break
    return None


def _frames(block, path):
    # perf indents each frame, while a literal newline in a symbol can leave
    # a hex-looking token at the start of the next line. Read the terminal DSO
    # after assembling the frame so parentheses inside the symbol stay intact.
    continuation = []
    for number, line in reversed(block[1:]):
        indented = line.startswith((" ", "\t"))
        token = line.lstrip(" \t")
        frame = _FRAME.fullmatch(token) if indented else None
        if frame is None:
            if indented and re.match(r"[0-9][^ \t]*[ \t]", token):
                raise ValueError(f"{path}:{number}: malformed perf PC")
            continuation.append((number, line))
            continue
        terminal = _location(frame[2].rstrip())
        if continuation and terminal:
            next_location = _location(continuation[-1][1].strip())
            next_is_frame_like = next_location and len(next_location[0].split()) >= 2
            dso = terminal[1]
            # A single-token basename is also a valid executable name. Retain
            # common C++ signature fragments that end on this line.
            single_basename = re.fullmatch(r"[A-Za-z0-9_.+-]+", dso) and dso not in {
                "void", "bool", "char", "short", "int", "long", "float", "double", "unsigned", "signed"
            }
            if (single_basename or "/" in dso or dso.startswith("[") or dso == "inlined" or ".so" in dso
                    or dso in {"memcached", "junction_run", "guest-libc", "host-libc", "libevent"}
                    or next_is_frame_like):
                raise ValueError(f"{path}:{number}: unexpected continuation after a terminal DSO")
        parts = [frame[2], *(text for _, text in reversed(continuation))]
        location = _location("\n".join(parts).rstrip())
        continuation.clear()
        if location is None:
            raise ValueError(f"{path}:{number}: malformed perf symbol or DSO")
        yield number, int(frame[1], 16), *location
    if continuation:
        raise ValueError(f"{path}:{continuation[-1][0]}: malformed perf frame")


def _record_chain(result, block, path, user):
    if len(block) == 1:
        raise ValueError(f"{path}:{block[0][0]}: missing callchain")

    stack = []
    physical = []
    real_pc = None
    dso = None
    unresolved = 0
    has_inline = False
    # perf prints leaf first and places inline names before their real frame.
    for number, pc, symbol, mapping in _frames(block, path):
        inlined = mapping == "inlined"
        if inlined:
            if real_pc != pc:
                raise ValueError(f"{path}:{number}: inline frame lacks a following same-PC real frame")
            has_inline = True
        else:
            real_pc = pc
            if mapping == "//anon" or (mapping.startswith("[") and mapping.endswith("]")):
                dso = mapping
            else:
                dso = mapping.rsplit("/", 1)[-1]
            if not dso:
                raise ValueError(f"{path}:{number}: missing DSO name")

        resolved = symbol != _UNKNOWN and dso != _UNKNOWN
        if not inlined:
            physical.append(resolved)
        unresolved += not resolved
        encoded_dso = dso.translate(_ESCAPE).replace("!", r"\x21")
        stack.append(f"{encoded_dso}!{symbol.translate(_ESCAPE)}")

    if not user:
        result["nonuser_samples"] += 1
        return

    result["user_samples"] += 1
    result["resolved_leaves"] += resolved
    # The last real frame above is the sampled frame. Recursive real frames
    # at the same PC still occupy separate physical positions.
    result["with_caller"] += any(physical[:-1])
    result["physical_depths"][str(len(physical))] += 1
    result["unresolved_frames"] += unresolved
    result["inline_samples"] += has_inline
    result["folded"][";".join(stack)] += 1
    result["leaves"][stack[-1]] += 1


def fold(path, pid, lo_ns, hi_ns, period):
    """Count samples with PID and TID both equal to pid within (lo_ns, hi_ns).

    Only user chains contribute to folded stacks and frame metrics. Depth bins
    count recorded real frames, including unresolved markers, and use JSON
    string keys. A selected sample with malformed data raises ValueError.
    """
    if type(period) is not int or period <= 0:
        raise ValueError("period must be a positive integer")
    if type(pid) is not int or pid < 0:
        raise ValueError("pid must be a non-negative integer")
    if type(lo_ns) is not int or type(hi_ns) is not int or lo_ns >= hi_ns:
        raise ValueError("time bounds must be increasing integers")

    result = dict.fromkeys(
        ("user_samples", "nonuser_samples", "resolved_leaves", "with_caller",
         "unresolved_frames", "inline_samples"), 0
    )
    result.update(folded=Counter(), leaves=Counter(), physical_depths=Counter())
    with open(path, encoding="utf-8", newline="\n") as source:
        for block in _blocks(source, path):
            number, line = block[0]
            line = line.strip()
            ids = _IDS.match(line)
            if ids is None:
                raise ValueError(f"{path}:{number}: missing perf PID/TID")
            if (int(ids[1]), int(ids[2])) != (pid, pid):
                continue
            header = _HEADER.fullmatch(line, ids.end())
            if header is None:
                raise ValueError(f"{path}:{number}: malformed perf sample header")
            mode, seconds, nanoseconds, recorded_period = header.groups()
            time_ns = int(seconds) * 1_000_000_000 + int(nanoseconds)
            if not lo_ns < time_ns < hi_ns:
                continue
            if not _MISC.fullmatch(mode):
                raise ValueError(f"{path}:{number}: malformed perf misc field {mode!r}")
            if (recorded_period is None or not _PERIOD.fullmatch(recorded_period)
                    or int(recorded_period) != period):
                raise ValueError(f"{path}:{number}: expected sample period {period}")
            _record_chain(result, block, path, user=mode[0] == "U")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stacks", metavar="STACKS")
    parser.add_argument("pid", type=int, metavar="PID")
    parser.add_argument("lo_ns", type=int, metavar="LO_NS")
    parser.add_argument("hi_ns", type=int, metavar="HI_NS")
    parser.add_argument("period", type=int, metavar="PERIOD")
    parser.add_argument("output", type=Path, metavar="OUT.json")
    args = parser.parse_args()
    try:
        result = fold(args.stacks, args.pid, args.lo_ns, args.hi_ns, args.period)
    except ValueError as exc:
        parser.error(str(exc))
    args.output.write_text(json.dumps(result, sort_keys=True, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
