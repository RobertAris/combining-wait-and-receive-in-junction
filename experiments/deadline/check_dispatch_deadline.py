#!/usr/bin/env python3
"""Check the copied dispatcher with a deterministic clock and socket/park callbacks."""

import argparse
import os
from pathlib import Path
import runpy
import subprocess
import tempfile


CASES = {
    "arm_time": "parked expiry uses the first clock sample",
    "stale_zero": "expiry after a stale read returns zero and leaves unserved sockets queued",
    "stale_partial": "expiry after a stale read returns prior records and preserves FIFO order",
    "stale_racing_arrival": "arrival during a stale read survives the expired call",
    "repark": "a stale read and spurious wake preserve the first deadline",
    "poll_infinite": "poll and infinite calls skip stale sockets without a per-socket clock read",
    "useful_reads": "an immediately useful batch has no per-socket expiry check",
    "long_timeout": "the absolute timer supports very long and saturating deadlines",
}
MEASURED_FAILURES = {"arm_time", "stale_zero", "stale_partial", "stale_racing_arrival", "long_timeout"}

# Only the fake runtime changes. Production code is compiled directly from
# --source-root. The timer samples the clock a second time for Start(duration),
# as does the real Junction rt::Timer, and uses the supplied time for StartAt.
TIMER = """
  void Start(int64_t duration) {
    uint64_t now = Time::Now().Microseconds();
    StartAt(Time(now + static_cast<uint64_t>(duration)));
  }
  void StartAt(Time time) {
"""
DRIVER = r"""
bool ArmTime() {
  Fixture f;
  script.timer_setup_delay = 40;
  script.park_events = {[] { Advance(script.active_timer->at); }};
  auto count = f.Wait(100);
  std::printf("count=%lld returned_at=%llu armed_at=%llu\n",
              static_cast<long long>(count), static_cast<unsigned long long>(script.now),
              static_cast<unsigned long long>(script.arms.at(0)));
  return count == 0 && script.now == 1100 && script.parks == 1 &&
         script.arms == std::vector<uint64_t>{1100};
}

bool StaleZero() {
  Fixture f;
  auto stale = f.Add(kPollHUp);
  // The deadline passes before the timer callback gets scheduled. Other data is ready.
  stale->reads = {{-EAGAIN, [] { script.now = 1010; }}};
  auto ready = f.Add(kPollIn);
  ready->reads = {{1, [&] { ready->get_poll_source().Set(0); }}};
  auto first = f.Wait(10, 1);
  auto second = f.Wait(0, 1);
  std::printf("first=%lld second=%lld\n", static_cast<long long>(first),
              static_cast<long long>(second));
  return first == 0 && second == 1 && f.results[0].user_data == 2 &&
         f.results[0].result == 1 && script.parks == 0;
}

bool StalePartial() {
  Fixture f;
  auto hot = f.Add(kPollIn);
  auto stale = f.Add(kPollHUp);
  auto pending = f.Add(kPollIn);
  hot->reads = {{1}, {2, [&] { hot->get_poll_source().Set(0); }}};
  stale->reads = {{-EAGAIN, [] { Advance(1011); }}};
  pending->reads = {{3, [&] { pending->get_poll_source().Set(0); }}};
  auto first = f.Wait(10, 3);
  bool first_ok = first == 1 && f.results[0].user_data == 1 && f.results[0].result == 1;
  auto second = f.Wait(0, 3);
  std::printf("first=%lld second=%lld\n", static_cast<long long>(first),
              static_cast<long long>(second));
  return first_ok && second == 2 && f.results[0].user_data == 3 &&
         f.results[0].result == 3 && f.results[1].user_data == 1 &&
         f.results[1].result == 2 && script.parks == 0;
}

bool StaleRacingArrival() {
  Fixture f;
  auto s = f.Add(kPollHUp);
  auto other = f.Add(kPollIn);
  s->reads = {{-EAGAIN, [&] {
    Advance(1011);
    s->get_poll_source().Set(0);
    s->get_poll_source().Set(kPollIn);
  }}, {2, [&] { s->get_poll_source().Set(0); }}};
  other->reads = {{1, [&] { other->get_poll_source().Set(0); }}};
  auto first = f.Wait(10, 2);
  auto second = f.Wait(0, 2);
  std::printf("first=%lld second=%lld\n", static_cast<long long>(first),
              static_cast<long long>(second));
  return first == 0 && second == 2 && f.results[0].user_data == 2 &&
         f.results[0].result == 1 && f.results[1].user_data == 1 && f.results[1].result == 2;
}

bool Repark() {
  Fixture f;
  auto s = f.Add(kPollHUp);
  s->reads = {{-EAGAIN, [] { Advance(1010); }}, {-EAGAIN, [] { Advance(1040); }}};
  script.park_events = {
    [] { Advance(1020); },
    [&] { Advance(1030); s->get_poll_source().Set(kPollIn); },
    [] { Advance(1100); },
  };
  return f.Wait(100) == 0 && script.now == 1100 &&
         script.arms == std::vector<uint64_t>{1100} && script.parks == 3 &&
         s->reads.empty();
}

bool PollInfinite() {
  for (int64_t timeout : {0, -1}) {
    Fixture f;
    unsigned at_first_read = 0;
    f.Add(kPollHUp)->reads = {{-EAGAIN, [&] { at_first_read = script.clock_reads; }}};
    f.Add(kPollHUp)->reads = {{-EAGAIN, [] { Advance(2000); }}};
    f.Add(kPollIn)->reads = {{3}};
    if (f.Wait(timeout, 1) != 1 || f.results[0].user_data != 3 ||
        f.results[0].result != 3 || script.parks != 0 || !script.arms.empty() ||
        script.clock_reads != at_first_read)
      return false;
  }
  return true;
}

bool UsefulReads() {
  Fixture f;
  unsigned at_first_read = 0;
  f.Add(kPollIn)->reads = {{1, [&] { at_first_read = script.clock_reads; Advance(1020); }}};
  f.Add(kPollIn)->reads = {{2}};
  f.Add(kPollIn)->reads = {{3}};
  auto count = f.Wait(10, 3);
  return count == 3 && f.results[0].result == 1 && f.results[1].result == 2 &&
         f.results[2].result == 3 && script.clock_reads == at_first_read &&
         script.parks == 0;
}

bool LongTimeout() {
  constexpr uint64_t max = std::numeric_limits<uint64_t>::max();
  constexpr auto duration = std::numeric_limits<int64_t>::max();
  for (uint64_t start : {uint64_t{1000}, max - 3}) {
    Fixture f;
    script.now = start;
    f.Add(kPollIn)->reads = {{1}};
    if (f.Wait(duration, 1) != 1) return false;
    uint64_t expected = start == 1000 ? start + static_cast<uint64_t>(duration) : max;
    std::printf("start=%llu armed_at=%llu expected=%llu\n",
                static_cast<unsigned long long>(start),
                static_cast<unsigned long long>(script.arms.at(0)),
                static_cast<unsigned long long>(expected));
    if (script.arms != std::vector<uint64_t>{expected}) return false;
  }
  return true;
}
}  // namespace

int main(int argc, char **argv) {
  if (argc != 2) return 2;
  const std::pair<const char *, bool (*)()> cases[] = {
    {"arm_time", ArmTime}, {"stale_zero", StaleZero}, {"stale_partial", StalePartial},
    {"stale_racing_arrival", StaleRacingArrival}, {"repark", Repark},
    {"poll_infinite", PollInfinite}, {"useful_reads", UsefulReads}, {"long_timeout", LongTimeout},
  };
  for (const auto &[name, check] : cases)
    if (std::string_view(name) == argv[1]) return check() ? 0 : 42;
  return 2;
}
"""


def replace_once(text, before, after):
    if text.count(before) != 1:
        raise ValueError(f"Unexpected deterministic runtime fixture at {before!r}")
    return text.replace(before, after, 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True, type=Path,
                        help="artifact repository containing extensions/ready-fastpath")
    parser.add_argument("--source-root", required=True, type=Path,
                        help="source tree containing the three junction/net/wait_recv files")
    parser.add_argument("--expect", choices=["corrected", "measured"], default="corrected",
                        help="required behavioral outcomes, default corrected")
    args = parser.parse_args()
    source = args.source_root.resolve()
    for name in ("wait_recv.h", "wait_recv.cc", "wait_recv_core.h"):
        if not (source / "junction/net" / name).is_file():
            parser.error(f"missing {name} in {source}/junction/net")
    kit = runpy.run_path(str(args.project_root / "extensions/ready-fastpath/check_lazy_timer.py"))
    runtime = replace_once(kit["RUNTIME"], "namespace rt {", "using Duration = int64_t;\nnamespace rt {")
    runtime = replace_once(runtime, "unsigned waits = 0;",
                           "unsigned clock_reads = 0; uint64_t timer_setup_delay = 0; unsigned waits = 0;")
    runtime = replace_once(runtime, "return Time(fake::script.now);",
                           "++fake::script.clock_reads; return Time(fake::script.now);")
    runtime = replace_once(runtime, "++fake::script.timers_constructed;",
                           "++fake::script.timers_constructed; fake::script.now += fake::script.timer_setup_delay;")
    runtime = replace_once(runtime, "  void StartAt(Time time) {", TIMER)
    runtime = replace_once(runtime, "assert(script.locked && !script.active_timer);",
                           "assert(!script.active_timer);")
    fixture = kit["FIXTURE"].partition("void ExpectWaits(")
    if not fixture[1]:
        raise ValueError("Missing base dispatcher fixture")
    expected = MEASURED_FAILURES if args.expect == "measured" else set()
    failures = set()
    with tempfile.TemporaryDirectory(prefix="wait-recv-dispatch-deadline-") as directory:
        tree = Path(directory)
        (tree/"fake_runtime.h").write_text(runtime)
        for name in kit["RUNTIME_HEADERS"]:
            stub = tree/name
            stub.parent.mkdir(parents=True, exist_ok=True)
            stub.write_text('#include "fake_runtime.h"\n')
        (tree/"fixture.cc").write_text('#include <string_view>\n' + fixture[0] + DRIVER)
        executable = tree/"check"
        subprocess.run([os.environ.get("CXX", "c++"), "-std=c++20", "-Wall", "-Wextra", "-Werror",
                        "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                        "-fno-omit-frame-pointer", "-I", tree, "-I", source,
                        source/"junction/net/wait_recv.cc", tree/"fixture.cc", "-o", executable],
                       cwd=tree, check=True, timeout=90)
        for name, description in CASES.items():
            result = subprocess.run([executable, name], cwd=tree, timeout=10, check=False)
            if result.returncode not in (0, 42):
                raise RuntimeError(f"{name} crashed or produced unexpected status {result.returncode}")
            if result.returncode == 42:
                failures.add(name)
            status = ("EXPECTED CONTROL FAILURE" if name in expected else "FAIL") if result.returncode else "PASS"
            print(f"{status}: {description}", flush=True)
    if failures != expected:
        raise SystemExit(f"Observed failures {sorted(failures)}, expected {sorted(expected)}")
    print(f"Verified {args.expect} source against {len(CASES)} deterministic cases.")


if __name__ == "__main__":
    main()
