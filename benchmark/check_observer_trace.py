"""Exercise readiness, process identity and streaming trace with known Linux proc records."""
from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import tempfile
import time
from unittest.mock import patch

from check_host_accounting import record
import observe_server as observe


def check(folder, *, wrong_thread=False, combined=False):
    folder.mkdir()
    processes = {"runtime": 101, "iokernel": 202}
    executable = folder/"expected-executable"
    executable.touch()
    for name,pid in processes.items():
        d=folder/str(pid)
        d.mkdir()
        (d/"exe").symlink_to(executable)
        leader=pid-1 if wrong_thread and name=="iokernel" else pid
        (d/"status").write_text(f"Name:\tfixture\nTgid:\t{leader}\n")
        (d/"stat").write_text(record(pid, name, 150, 20, 1234))
    real_open=os.open
    def open_fixture(path,flags,*args,**kwargs):
        if isinstance(path,str) and path.startswith("/proc/"):
            path=folder/path.split("/")[-1]
        return real_open(path,flags,*args,**kwargs)
    stream=io.StringIO()
    report={"errors":[],"markers":[],"clock_ticks_per_second":100,
            "samples":{k:{} for k in ("readiness","start","end")}}
    with ExitStack() as stack, patch.object(os,"open",side_effect=open_fixture):
        expected=observe.executable_identity(executable.stat())
        sources={name: observe.ProcessSource(stack,pid,expected) for name,pid in processes.items()}
        trace=observe.CpuTrace(stream, 20)
        protocol=observe.Protocol(report,sources,lambda:0,folder,trace)
        def feed(b):
            now=time.monotonic_ns()
            protocol.feed(b,now,now)
        feed(b"LISTEN")
        feed(b"ING 8123\n")
        if wrong_thread:
            assert report["errors"] and not (folder/"processes.json").exists()
            return
        ids=json.loads((folder/"processes.json").read_text())
        assert all(ids[n]["pid"]==ids[n]["tgid"]==p for n,p in processes.items())
        if combined:
            feed(b"MEASURE_START\nMEASURE_END\n")
            assert report["errors"]
            return
        feed(b"MEASURE_START\n")
        for tick in (151,152,153):
            (folder/"101/stat").write_text(record(101, "runtime", tick, 20, 1234))
            protocol.sample_trace()
        feed(b"MEASURE_END\n")
        protocol.finish()
        assert not report["errors"],report
        rows=[json.loads(line) for line in stream.getvalue().splitlines()]
        assert len(rows)>=5 and [r["runtime"]["utime"] for r in rows][-3:]==[152,153,153]
        assert all(r["runtime"]["pid"]==101 and r["iokernel"]["starttime"]==1234
                   and r["monotonic_before_ns"]<=r["monotonic_after_ns"] for r in rows)


if __name__=="__main__":
    with tempfile.TemporaryDirectory() as temp:
        root=Path(temp)
        check(root/"valid")
        check(root/"nonleader",wrong_thread=True)
        check(root/"missed-start",combined=True)
    print("Process leader, split marker, queued END, monotonic tick trace and raw counters passed.")
