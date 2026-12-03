// Native wait-and-receive prototype. See wait_recv.h for scope.
#include "junction/net/wait_recv.h"

#include <algorithm>
#include <array>
#include <limits>
#include <map>
#include <memory>
#include <new>
#include <span>
#include <type_traits>

#include "junction/base/error.h"
#include "junction/bindings/timer.h"
#include "junction/fs/file.h"
#include "junction/kernel/proc.h"
#include "junction/net/tcp_socket.h"
#include "junction/net/wait_recv_core.h"

namespace junction {
namespace {

constexpr size_t kMaxBorrowBytes = 32768;

// Registration/API calls belong to one Junction thread. Network notifications
// can run concurrently, so only queue state is protected by lock_. The lock
// order is PollSource -> lock_; never call receive/Attach/Detach under lock_.
class WaitRecvSet final : public File {
 public:
  explicit WaitRecvSet(size_t byte_budget)
      : File(FileType::kSpecial, 0, FileMode::kRead),
        owner_(thread_self()), process_(&myproc()), byte_budget_(byte_budget) {}

  ~WaitRecvSet() override {
    ReleaseLeases();
    while (!registrations_.empty()) Remove(registrations_.begin()->first);
  }

  bool IsOwner() const {
    return thread_self() == owner_ && &myproc() == process_;
  }

  bool HasBorrowedBatch() const { return lease_count_ != 0; }

  long Release() {
    if (!HasBorrowedBatch()) return -ENOENT;
    ReleaseLeases();
    return 0;
  }

  long Add(int fd, void *buffer, size_t capacity, uint64_t user_data) {
    if (!buffer || capacity == 0 ||
        capacity > static_cast<size_t>(std::numeric_limits<int64_t>::max()))
      return -EINVAL;
    uintptr_t begin = reinterpret_cast<uintptr_t>(buffer);
    if (capacity > std::numeric_limits<uintptr_t>::max() - begin) return -EINVAL;
    if (registrations_.contains(fd)) return -EEXIST;

    auto file = myproc().get_file_table().Dup(fd);
    if (!file) return -EBADF;
    if (!most_derived_cast<TCPSocket>(file.get())) return -ENOTSOCK;
    auto socket = std::static_pointer_cast<TCPSocket>(std::move(file));
    if (!socket->CanRegisterForWaitRecv()) return -ENOTCONN;
    for (const auto &[unused, other] : registrations_) {
      if (other->socket.get() == socket.get()) return -EEXIST;
      // Distinct connections must not overwrite one another's receive buffers.
      uintptr_t other_begin = reinterpret_cast<uintptr_t>(other->buffer.data());
      if (begin < other_begin + other->buffer.size() &&
          other_begin < begin + capacity)
        return -EINVAL;
    }

    auto registration = std::make_unique<Registration>(
        *this, std::move(socket), buffer, capacity, user_data);
    Registration &r = *registration;
    registrations_.emplace(fd, std::move(registration));
    // Attach immediately reports any existing readiness through the callback.
    r.socket->get_poll_source().Attach(r.observer);
    return 0;
  }

  long Remove(int fd) {
    auto it = registrations_.find(fd);
    if (it == registrations_.end()) return -ENOENT;
    Registration &r = *it->second;
    // Detach waits out any callback before the registration is freed.
    r.observer.Detach();
    {
      rt::SpinGuard guard(lock_);
      queue_.Remove(r);
    }
    registrations_.erase(it);
    return 0;
  }

  long Borrow(junction_wait_recv_span *out, size_t capacity,
              int64_t timeout_us) {
    try {
      return Wait(out, capacity, timeout_us);
    } catch (...) {
      // A partial return on interruption keeps its reported spans valid.
      // An exception cannot publish the batch.
      ReleaseLeases();
      throw;
    }
  }

  template <typename Result>
  long Wait(Result *results, size_t capacity, int64_t timeout_us) {
    if (!results) return -EFAULT;
    if (capacity == 0 || capacity > JUNCTION_WAIT_RECV_MAX_RESULTS ||
        timeout_us < -1)
      return -EINVAL;

    detail::WaitRecvDeadline deadline(timeout_us, Time::Now().Microseconds());
    bool expired = false;
    // Set expired even when the owner is receiving rather than parked. The
    // absolute deadline is also checked before parking; stale events cannot
    // restart the timeout or lose a timer wakeup.
    rt::Timer timer([this, &expired] {
      rt::SpinGuard guard(lock_);
      expired = true;
      waker_.Wake();
    });
    if (timeout_us > 0) timer.Start(Duration(timeout_us));

    struct FinishBatch {
      WaitRecvSet &set;
      detail::WaitRecvNode *taken{nullptr};
      ~FinishBatch() {
        rt::SpinGuard guard(set.lock_);
        if (taken) set.queue_.Complete(*taken);
        set.queue_.EndBatch();
      }
    } finish{*this};

    constexpr bool borrow = std::is_same_v<Result, junction_wait_recv_span>;
    size_t remaining = kMaxBorrowBytes;
    size_t count = 0;
    while (true) {
      {
        rt::SpinGuard guard(lock_);
        finish.taken = queue_.Take();
      }
      if (finish.taken) {
        auto &r = static_cast<Registration &>(*finish.taken);
        size_t limit = std::min(byte_budget_, r.buffer.size());
        const tcp_rx_lease *lease = nullptr;
        auto received = [&] {
          if constexpr (borrow) {
            // Each lease takes one result slot, so the capacity check also
            // bounds the number of handles in this fixed array.
            tcp_rx_lease &slot = leases_[lease_count_];
            slot = {};
            auto status = r.socket->BorrowRx(std::min(limit, remaining), slot);
            if (status && *status > 0) {
              ++lease_count_;
              remaining -= *status;
              lease = &slot;
            }
            return status;
          } else {
            return r.socket->ReadFrom(r.buffer.first(limit), SockAddrPtr{},
                                      false, true);
          }
        }();
        int error = received ? 0 : received.error().code();
        bool stale = error == EAGAIN || error == EWOULDBLOCK;
        bool interrupted = error == EINTR || error == ERESTARTSYS ||
                           error == ERESTARTNOINTR || error == ERESTARTNOHAND;
        bool terminal = !stale && !interrupted && (!received || *received == 0);
        {
          rt::SpinGuard guard(lock_);
          queue_.Complete(r, terminal, stale);
          finish.taken = nullptr;
        }
        if (interrupted) return count ? static_cast<long>(count) : -EINTR;
        if (!stale) {
          // Per-connection terminal failures are records, not call failures.
          int64_t value = received ? static_cast<int64_t>(*received)
                                   : -(error >= ERESTARTSYS ? EIO : error);
          if constexpr (borrow) {
            results[count++] = {r.user_data, value,
                                lease ? lease->data : nullptr,
                                lease ? lease->backing_bytes : 0};
          } else {
            results[count++] = {r.user_data, value};
          }
          if (count == capacity || (borrow && remaining == 0)) return count;
        }
        continue;
      }

      // Return immediately after useful work; never wait to fill a batch.
      if (count) return count;
      {
        rt::SpinGuard guard(lock_);
        queue_.EndBatch();
        if (timeout_us == 0 || expired ||
            deadline.Expired(Time::Now().Microseconds()))
          return 0;
        if (!queue_.Empty()) continue;
        if (!rt::WaitInterruptible(lock_, waker_, [this, &expired, &deadline] {
              return !queue_.Empty() || expired ||
                     deadline.Expired(Time::Now().Microseconds());
            }))
          return -EINTR;
      }
    }
    // timer cancellation/destruction occurs after all queue-lock scopes exit.
  }

 private:
  void ReleaseLeases() noexcept {
    // Registrations keep all participating sockets alive until release.
    while (lease_count_ != 0) tcp_release_rx(&leases_[--lease_count_]);
  }

  struct Registration : detail::WaitRecvNode {
    Registration(WaitRecvSet &set, std::shared_ptr<TCPSocket> socket,
                 void *buffer, size_t capacity, uint64_t user_data)
        : socket(std::move(socket)),
          buffer(static_cast<std::byte *>(buffer), capacity),
          user_data(user_data),
          observer([this, &set](unsigned int events) {
            rt::SpinGuard guard(set.lock_);
            set.queue_.Notify(*this,
                              events & (kPollIn | kPollErr | kPollHUp | kPollRDHUp));
            if (!set.queue_.Empty()) set.waker_.Wake();
          }) {}

    std::shared_ptr<TCPSocket> socket;
    std::span<std::byte> buffer;
    uint64_t user_data;
    Poller observer;
  };

  thread_t *owner_;
  Process *process_;
  size_t byte_budget_;
  rt::Spin lock_;
  rt::ThreadWaker waker_;
  detail::WaitRecvReadyQueue queue_;
  std::map<int, std::unique_ptr<Registration>> registrations_;
  std::array<tcp_rx_lease, JUNCTION_WAIT_RECV_MAX_RESULTS> leases_{};
  size_t lease_count_{0};
};

Status<std::shared_ptr<WaitRecvSet>> GetWaitRecvSet(int fd) {
  auto file = myproc().get_file_table().Dup(fd);
  if (!file) return MakeError(EBADF);
  if (!most_derived_cast<WaitRecvSet>(file.get())) return MakeError(EINVAL);
  auto set = std::static_pointer_cast<WaitRecvSet>(std::move(file));
  if (!set->IsOwner()) return MakeError(EPERM);
  return set;
}

}  // namespace

int64_t DispatchWaitRecv(int64_t operation, int64_t a1, int64_t a2,
                         int64_t a3, int64_t a4, int64_t a5) {
  try {
    if (operation == JUNCTION_WAIT_RECV_CREATE) {
      if (a1 <= 0) return -EINVAL;
      return myproc().get_file_table().Insert(
          std::make_shared<WaitRecvSet>(static_cast<size_t>(a1)), true);
    }
    if (a1 < 0 || a1 > std::numeric_limits<int>::max()) return -EBADF;
    auto set = GetWaitRecvSet(static_cast<int>(a1));
    if (!set) return MakeCError(set);
    switch (operation) {
      case JUNCTION_WAIT_RECV_ADD:
        if ((*set)->HasBorrowedBatch()) return -EBUSY;
        if (a2 < 0 || a2 > std::numeric_limits<int>::max()) return -EBADF;
        if (a4 <= 0) return -EINVAL;
        return (*set)->Add(static_cast<int>(a2), reinterpret_cast<void *>(a3),
                           static_cast<size_t>(a4), static_cast<uint64_t>(a5));
      case JUNCTION_WAIT_RECV_REMOVE:
        if ((*set)->HasBorrowedBatch()) return -EBUSY;
        if (a2 < 0 || a2 > std::numeric_limits<int>::max()) return -EBADF;
        return (*set)->Remove(static_cast<int>(a2));
      case JUNCTION_WAIT_RECV_WAIT:
      case JUNCTION_WAIT_RECV_BORROW:
        if ((*set)->HasBorrowedBatch()) return -EBUSY;
        if (a3 <= 0 || a3 > JUNCTION_WAIT_RECV_MAX_RESULTS) return -EINVAL;
        if (operation == JUNCTION_WAIT_RECV_BORROW)
          return (*set)->Borrow(reinterpret_cast<junction_wait_recv_span *>(a2),
                                static_cast<size_t>(a3), a4);
        return (*set)->Wait(reinterpret_cast<junction_wait_recv_result *>(a2),
                            static_cast<size_t>(a3), a4);
      case JUNCTION_WAIT_RECV_RELEASE:
        return (*set)->Release();
      default:
        return -EINVAL;
    }
  } catch (const std::bad_alloc &) {
    return -ENOMEM;
  }
}

}  // namespace junction

extern "C" int64_t junction_wait_recv_dispatch(int64_t operation, int64_t a1,
                                               int64_t a2, int64_t a3,
                                               int64_t a4, int64_t a5) {
  return junction::DispatchWaitRecv(operation, a1, a2, a3, a4, a5);
}
