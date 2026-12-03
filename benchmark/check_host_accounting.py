"""Independent field and unit checks for Linux process CPU accounting."""

from observe_server import delta_cpu_ns, parse_proc_stat


def record(pid, name, user, system, start):
    # Columns begin at process state (Linux field 3). Use distinct adjacent
    # values so an off-by-one error cannot happen to return the correct result.
    fields = ["S"] + [str(x) for x in range(4, 53)]
    fields[14 - 3] = str(user)
    fields[15 - 3] = str(system)
    fields[22 - 3] = str(start)
    return f"{pid} ({name}) " + " ".join(fields) + "\n"


def rejects(function, *args):
    try:
        function(*args)
    except ValueError:
        return
    raise AssertionError(f"accepted invalid input to {function.__name__}")


if __name__ == "__main__":
    text = record(145, "junction (test) )", 31, 21, 912)
    first = parse_proc_stat(text)
    assert first["pid"] == 145 and first["comm"] == "junction (test) )"
    assert (first["utime"], first["stime"], first["starttime"]) == (31, 21, 912)
    later = parse_proc_stat(record(145, "junction (test) )", 34, 22, 912))
    assert delta_cpu_ns(first, later, 100) == 40_000_000
    assert delta_cpu_ns(first, later, 250) == 16_000_000
    assert delta_cpu_ns(first, first, 100) == 0
    for replacement in (dict(later, pid=146), dict(later, starttime=913),
                        dict(later, utime=30), dict(later, stime=19)):
        rejects(delta_cpu_ns, first, replacement, 100)
    rejects(delta_cpu_ns, first, later, 0)
    rejects(parse_proc_stat, "145 (process) S 2 3")
    print("PID identity, start time, process names, tick fields and counter units passed.")
