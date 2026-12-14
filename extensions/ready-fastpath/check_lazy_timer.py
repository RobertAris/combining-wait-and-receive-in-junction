#!/usr/bin/env python3
"""Apply, exercise, and reverse the lazy-timer patch offline."""

from hashlib import sha256
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BASELINE = HERE.parent / "borrowed" / "baseline-source"
NET = Path("junction/net")
FROZEN = {
    NET / "wait_recv.cc": "c773d3bc3d1799ccefe3373fdf125b2ea7e027b63d988f9e2b08c8a88bc40644",
    NET / "wait_recv_core.h": "0f3f8e260afd8a6a2a12414d60828b8c620a8cf634ba7326daf4e718dfe720bc",
}
RUNTIME_HEADERS = (
    "junction/base/error.h",
    "junction/bindings/timer.h",
    "junction/fs/file.h",
    "junction/kernel/proc.h",
    "junction/net/tcp_socket.h",
)

# The patched production translation unit and its public/core headers are
# compiled intact. Only the surrounding Junction runtime is replaced.
RUNTIME = r"""
#pragma once

#include <cassert>
#include <cerrno>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <functional>
#include <map>
#include <memory>
#include <span>
#include <utility>
#include <variant>
#include <vector>

namespace junction {
namespace fake {
struct TimerEntry {
  uint64_t at;
  std::function<void()> fire;
};

struct Script {
  uint64_t now = 1000;
  bool locked = false;
  bool interrupted = false;
  unsigned waits = 0;
  unsigned parks = 0;
  unsigned wakes = 0;
  unsigned timers_constructed = 0;
  unsigned timers_destroyed = 0;
  TimerEntry *active_timer = nullptr;
  std::vector<uint64_t> arms;
  std::deque<std::function<void()>> park_events;
};
inline Script script;
}  // namespace fake

class Time {
 public:
  explicit Time(uint64_t micros) : micros_(micros) {}
  static Time Now() { return Time(fake::script.now); }
  uint64_t Microseconds() const { return micros_; }

 private:
  uint64_t micros_;
};

namespace rt {
class Spin {
 public:
  void Lock() {
    assert(!fake::script.locked);
    fake::script.locked = true;
  }
  void Unlock() {
    assert(fake::script.locked);
    fake::script.locked = false;
  }
};
class SpinGuard {
 public:
  explicit SpinGuard(Spin &lock) : lock_(lock) { lock_.Lock(); }
  ~SpinGuard() { lock_.Unlock(); }

 private:
  Spin &lock_;
};
struct ThreadWaker {
  void Wake() {
    assert(fake::script.locked);
    ++fake::script.wakes;
  }
};

template <typename Predicate>
bool WaitInterruptible(Spin &lock, ThreadWaker &, Predicate ready) {
  auto &script = fake::script;
  assert(script.locked);
  ++script.waits;
  while (!ready()) {
    if (script.interrupted) return false;
    assert(!script.park_events.empty());
    auto event = std::move(script.park_events.front());
    script.park_events.pop_front();
    ++script.parks;
    lock.Unlock();
    event();
    lock.Lock();
  }
  return true;
}

template <typename Callable>
class Timer {
 public:
  explicit Timer(Callable &&callback)
      : callback_(std::forward<Callable>(callback)) {
    ++fake::script.timers_constructed;
  }
  Timer(const Timer &) = delete;
  Timer &operator=(const Timer &) = delete;
  ~Timer() {
    auto &script = fake::script;
    assert(!script.locked);
    if (script.active_timer == &entry_) script.active_timer = nullptr;
    ++script.timers_destroyed;
  }
  void StartAt(Time time) {
    auto &script = fake::script;
    assert(script.locked && !script.active_timer);
    entry_.at = time.Microseconds();
    script.arms.push_back(entry_.at);
    script.active_timer = &entry_;
  }

 private:
  Callable callback_;
  fake::TimerEntry entry_{0, [this] { callback_(); }};
};
}  // namespace rt

struct Error {
  int number;
  int code() const { return number; }
};
inline Error MakeError(int code) { return {code}; }

// Linux internal restart codes are absent from the host errno headers.
inline constexpr int ERESTARTSYS = 512;
inline constexpr int ERESTARTNOINTR = 513;
inline constexpr int ERESTARTNOHAND = 514;

template <typename T>
class Status {
 public:
  Status(T value) : value_(std::move(value)) {}
  Status(Error error) : value_(error) {}
  explicit operator bool() const { return std::holds_alternative<T>(value_); }
  const T &operator*() const { return std::get<T>(value_); }
  Error error() const { return std::get<Error>(value_); }

 private:
  std::variant<T, Error> value_;
};
template <typename T>
int MakeCError(const Status<T> &status) { return -status.error().code(); }

enum class FileType { kSpecial };
enum class FileMode { kRead };
class File {
 public:
  File(FileType, int, FileMode) {}
  virtual ~File() = default;
};
template <typename T>
T *most_derived_cast(File *file) { return dynamic_cast<T *>(file); }

class FileTable {
 public:
  int Insert(std::shared_ptr<File> file, bool) {
    int fd = next_fd_++;
    files_.emplace(fd, std::move(file));
    return fd;
  }
  std::shared_ptr<File> Dup(int fd) {
    auto entry = files_.find(fd);
    return entry == files_.end() ? nullptr : entry->second;
  }
  void Close(int fd) { files_.erase(fd); }

 private:
  int next_fd_ = 0;
  std::map<int, std::shared_ptr<File>> files_;
};
struct Process {
  FileTable files;
  FileTable &get_file_table() { return files; }
};
inline Process &myproc() {
  static Process process;
  return process;
}
struct thread_t {};
inline thread_t *thread_self() {
  static thread_t owner;
  return &owner;
}

inline constexpr unsigned kPollIn = 1, kPollErr = 2, kPollHUp = 4, kPollRDHUp = 8;
struct Poller {
  explicit Poller(std::function<void(unsigned)> callback)
      : callback(std::move(callback)) {}
  void Detach() {
    assert(!fake::script.locked && attached);
    *attached = nullptr;
    attached = nullptr;
  }
  std::function<void(unsigned)> callback;
  Poller **attached = nullptr;
};
class PollSource {
 public:
  void Attach(Poller &poller) {
    assert(!fake::script.locked && !poller_);
    poller_ = &poller;
    poller.attached = &poller_;
    if (events_) poller_->callback(events_);
  }
  void Set(unsigned events) {
    assert(!fake::script.locked);
    events_ = events;
    if (poller_) poller_->callback(events_);
  }

 private:
  unsigned events_ = 0;
  Poller *poller_ = nullptr;
};

struct SockAddrPtr {};
class TCPSocket : public File {
 public:
  struct Read {
    int result;
    std::function<void()> during = {};
  };

  TCPSocket() : File(FileType::kSpecial, 0, FileMode::kRead) {}
  bool CanRegisterForWaitRecv() const { return true; }
  PollSource &get_poll_source() { return source_; }
  Status<size_t> ReadFrom(std::span<std::byte> buffer, SockAddrPtr,
                          bool peek, bool nonblocking) {
    assert(!fake::script.locked && !peek && nonblocking);
    assert(buffer.size() == 4 && !reads.empty());
    auto read = std::move(reads.front());
    reads.pop_front();
    if (read.during) read.during();
    if (read.result < 0) return MakeError(-read.result);
    assert(static_cast<size_t>(read.result) <= buffer.size());
    return static_cast<size_t>(read.result);
  }
  std::deque<Read> reads;

 private:
  PollSource source_;
};
}  // namespace junction
"""

FIXTURE = r"""
#include "fake_runtime.h"
#include "junction/net/wait_recv.h"

#include <array>
#include <cstdio>
#include <initializer_list>
#include <limits>

namespace {
using namespace junction;
using fake::script;

void Advance(uint64_t now) {
  assert(!script.locked && now >= script.now);
  script.now = now;
  auto *timer = script.active_timer;
  if (timer && now >= timer->at) {
    script.active_timer = nullptr;
    timer->fire();
  }
}

struct Fixture {
  Fixture() {
    script = {};
    set = junction_wait_recv_dispatch(JUNCTION_WAIT_RECV_CREATE, 4, 0, 0, 0, 0);
    assert(set >= 0);
  }
  ~Fixture() {
    auto &files = myproc().get_file_table();
    files.Close(set);
    for (int fd : sockets) files.Close(fd);
  }

  std::shared_ptr<TCPSocket> Add(unsigned events) {
    auto socket = std::make_shared<TCPSocket>();
    socket->get_poll_source().Set(events);
    int fd = myproc().get_file_table().Insert(socket, false);
    size_t index = sockets.size();
    auto &buffer = buffers.at(index);
    assert(junction_wait_recv_dispatch(JUNCTION_WAIT_RECV_ADD, set, fd,
        reinterpret_cast<intptr_t>(buffer.data()), buffer.size(), index + 1) == 0);
    sockets.push_back(fd);
    return socket;
  }

  int64_t Wait(int64_t timeout, size_t cap = JUNCTION_WAIT_RECV_MAX_RESULTS) {
    return junction_wait_recv_dispatch(JUNCTION_WAIT_RECV_WAIT, set,
        reinterpret_cast<intptr_t>(results.data()), cap, timeout, 0);
  }
  void Result(size_t index, uint64_t user_data, int64_t value) const {
    assert(results.at(index).user_data == user_data);
    assert(results.at(index).result == value);
  }

  int set;
  std::vector<int> sockets;
  std::array<std::array<std::byte, 8>, 3> buffers;
  std::array<junction_wait_recv_result, JUNCTION_WAIT_RECV_MAX_RESULTS> results{};
};

void ExpectWaits(std::initializer_list<uint64_t> arms, unsigned waits,
                 unsigned parks) {
  assert(script.arms == std::vector<uint64_t>(arms));
  assert(script.timers_constructed == arms.size());
  assert(script.timers_destroyed == arms.size());
  assert(script.waits == waits && script.parks == parks);
  assert(!script.active_timer && !script.locked && script.park_events.empty());
}

void AlreadyReady() {
  Fixture f;
  f.Add(kPollIn)->reads = {{3}, {1}};
  f.Add(kPollHUp)->reads = {{0}};
  f.Add(kPollErr)->reads = {{-ECONNRESET}};
  assert(f.Wait(100, 2) == 2);
  f.Result(0, 1, 3);
  f.Result(1, 2, 0);
  assert(f.Wait(100) == 2);
  f.Result(0, 3, -ECONNRESET);
  f.Result(1, 1, 1);
  ExpectWaits({}, 0, 0);
}

void StaleThenReadyWithoutParking() {
  Fixture f;
  auto socket = f.Add(kPollIn);
  socket->reads = {{-EAGAIN, [&] { socket->get_poll_source().Set(kPollIn); }},
                   {2}};
  assert(f.Wait(100) == 1);
  f.Result(0, 1, 2);
  ExpectWaits({}, 0, 0);
}

void StaleBeforeAndBetweenParks() {
  Fixture f;
  auto socket = f.Add(kPollIn);
  socket->reads = {{-EAGAIN, [] { Advance(1030); }},
                   {-EAGAIN, [] { Advance(1070); }}};
  script.park_events = {
      [] { Advance(1040); },  // Wake without readiness.
      [&] {
        Advance(1050);
        socket->get_poll_source().Set(kPollIn);
      },
      [] { Advance(1100); },
  };
  assert(f.Wait(100) == 0);
  assert(socket->reads.empty());
  assert(script.now == 1100 && script.wakes == 3);  // Attach, arrival, expiry.
  ExpectWaits({1100}, 2, 3);
}

void DeadlinePassesBeforeFirstPark() {
  Fixture f;
  f.Add(kPollIn)->reads = {{-EAGAIN, [] { Advance(1100); }}};
  assert(f.Wait(100) == 0);
  ExpectWaits({}, 0, 0);
}

void TimedWakeWithData() {
  Fixture f;
  auto socket = f.Add(0);
  socket->reads = {{2}};
  script.park_events = {[&] {
    Advance(1040);
    socket->get_poll_source().Set(kPollIn);
  }};
  assert(f.Wait(100) == 1);
  f.Result(0, 1, 2);
  assert(script.now == 1040);
  ExpectWaits({1100}, 1, 1);
}

void ZeroAndInfinite() {
  Fixture f;
  assert(f.Wait(0) == 0);
  auto socket = f.Add(kPollIn);
  socket->reads = {{1, [&] { socket->get_poll_source().Set(0); }}, {2}};
  assert(f.Wait(0) == 1);
  f.Result(0, 1, 1);
  ExpectWaits({}, 0, 0);

  script.park_events = {[&] {
    Advance(9000);
    socket->get_poll_source().Set(kPollIn);
  }};
  assert(f.Wait(-1) == 1);
  f.Result(0, 1, 2);
  ExpectWaits({}, 1, 1);
}

void EmptyTimeout() {
  Fixture f;
  script.park_events = {[] { Advance(1100); }};
  assert(f.Wait(100) == 0);
  assert(script.wakes == 1);
  ExpectWaits({1100}, 1, 1);
}

void InterruptedWait() {
  Fixture f;
  script.park_events = {[] {
    Advance(1040);
    script.interrupted = true;
  }};
  assert(f.Wait(100) == -EINTR);
  ExpectWaits({1100}, 1, 1);
}

void InterruptedRead() {
  Fixture f;
  f.Add(kPollIn)->reads = {{-ERESTARTSYS}, {3}};
  f.Add(kPollIn)->reads = {{-EINTR}, {-ERESTARTNOHAND}};
  assert(f.Wait(100) == -EINTR);
  assert(f.Wait(100) == -EINTR);
  assert(f.Wait(100) == 1);
  f.Result(0, 1, 3);
  ExpectWaits({}, 0, 0);
}

void SaturatedDeadline() {
  Fixture f;
  constexpr uint64_t max = std::numeric_limits<uint64_t>::max();
  script.now = max - 10;
  script.park_events = {[] { Advance(max - 1); }, [] { Advance(max); }};
  assert(f.Wait(20) == 0);
  assert(script.now == max && script.wakes == 1);
  ExpectWaits({max}, 1, 2);
}
}  // namespace

int main() {
  const struct {
    const char *name;
    void (*run)();
  } tests[] = {
      {"already ready, terminal records, and FIFO batch cap", AlreadyReady},
      {"stale readiness resolves before parking", StaleThenReadyWithoutParking},
      {"stale readiness and wakeups preserve the first deadline", StaleBeforeAndBetweenParks},
      {"deadline passes before first park", DeadlinePassesBeforeFirstPark},
      {"data wakes timed wait and cancels timer", TimedWakeWithData},
      {"zero and infinite waits", ZeroAndInfinite},
      {"empty timed wait", EmptyTimeout},
      {"interrupted timed wait", InterruptedWait},
      {"interrupted reads and partial batch", InterruptedRead},
      {"saturated absolute deadline", SaturatedDeadline},
  };
  for (const auto &test : tests) {
    test.run();
    std::printf("PASS %s\n", test.name);
    std::fflush(stdout);
  }
}
"""


def run(directory, *args, timeout=60):
    subprocess.run(args, cwd=directory, check=True, timeout=timeout)


def main():
    with TemporaryDirectory(prefix="wait-recv-lazy-timer-") as directory:
        tree = Path(directory)
        (tree / NET).mkdir(parents=True)
        for source, digest in FROZEN.items():
            contents = (BASELINE / source).read_bytes()
            if sha256(contents).hexdigest() != digest:
                raise ValueError(f"Frozen v1 hash mismatch: {source}")
            (tree / source).write_bytes(contents)

        patch = HERE / "lazy-timer.patch"
        run(tree, "git", "apply", "--check", "--whitespace=error", patch)
        run(tree, "git", "apply", "--whitespace=error", patch)
        run(tree, "git", "apply", f"--include={NET / 'wait_recv_core_test.cc'}",
            ROOT / "patches/junction/wait-recv-v1.patch")
        shutil.copyfile(BASELINE / NET / "wait_recv.h", tree / NET / "wait_recv.h")

        (tree / "fake_runtime.h").write_text(RUNTIME)
        for name in RUNTIME_HEADERS:
            stub = tree / name
            stub.parent.mkdir(parents=True, exist_ok=True)
            stub.write_text('#include "fake_runtime.h"\n')
        (tree / "fixture.cc").write_text(FIXTURE)

        compiler = ("c++", "-std=c++20", "-Wall", "-Wextra", "-Werror", "-I", ".")
        run(tree, *compiler, NET / "wait_recv_core_test.cc", "-o", "core_test")
        run(tree, "./core_test", timeout=10)
        run(tree, *compiler, NET / "wait_recv.cc", "fixture.cc", "-o", "fixture")
        run(tree, "./fixture", timeout=10)

        run(tree, "git", "apply", "--reverse", "--check", patch)
        run(tree, "git", "apply", "--reverse", patch)
        for source, digest in FROZEN.items():
            if sha256((tree / source).read_bytes()).hexdigest() != digest:
                raise ValueError(f"Reverse patch failed to restore: {source}")
        print("PASS lazy-timer patch applies and reverses against frozen v1")


if __name__ == "__main__":
    main()
