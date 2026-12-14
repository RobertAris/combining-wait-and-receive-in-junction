// wait_recv_core.h - allocation-free readiness batching and timeout policy
#pragma once

#include <cassert>
#include <cstdint>
#include <limits>
#include <optional>

namespace junction::detail {

class WaitRecvReadyQueue;

// A registration must remain at a stable address until it has been removed.
// The containing object owns the socket and buffer; this node owns neither.
class WaitRecvNode {
 public:
  WaitRecvNode() = default;
  ~WaitRecvNode() { assert(state_ == State::kIdle); }
  WaitRecvNode(const WaitRecvNode &) = delete;
  WaitRecvNode &operator=(const WaitRecvNode &) = delete;
  WaitRecvNode(WaitRecvNode &&) = delete;
  WaitRecvNode &operator=(WaitRecvNode &&) = delete;

 private:
  friend class WaitRecvReadyQueue;
  enum class State { kIdle, kReady, kTaken, kDeferred };

  WaitRecvNode *prev_{nullptr};
  WaitRecvNode *next_{nullptr};
  WaitRecvReadyQueue *owner_{nullptr};
  State state_{State::kIdle};
  bool enabled_{true};
  bool ready_{false};
  uint64_t generation_{0};
  uint64_t taken_generation_{0};
};

// Every operation, including readiness callbacks, requires the caller's lock.
// A completed registration is deferred until EndBatch(), so it cannot consume
// multiple records in one call. Unserved registrations stay ahead of it.
class WaitRecvReadyQueue {
 public:
  WaitRecvReadyQueue() = default;
  ~WaitRecvReadyQueue() {
    assert(ready_.head == nullptr && deferred_.head == nullptr && taken_ == 0);
  }
  WaitRecvReadyQueue(const WaitRecvReadyQueue &) = delete;
  WaitRecvReadyQueue &operator=(const WaitRecvReadyQueue &) = delete;
  WaitRecvReadyQueue(WaitRecvReadyQueue &&) = delete;
  WaitRecvReadyQueue &operator=(WaitRecvReadyQueue &&) = delete;

  void Notify(WaitRecvNode &node, bool ready) {
    CheckOwner(node);
    if (!node.enabled_) return;
    node.ready_ = ready;
    ++node.generation_;
    if (node.state_ == State::kIdle && ready) {
      Append(ready_, node, State::kReady);
    } else if (node.state_ == State::kReady && !ready) {
      Erase(ready_, node);
    }
  }

  // Take transfers a ready registration to the caller, which may drop its lock
  // while receiving. It must then reacquire the lock and call Complete().
  WaitRecvNode *Take() {
    WaitRecvNode *node = ready_.head;
    if (!node) return nullptr;
    Erase(ready_, *node);
    node->state_ = State::kTaken;
    node->taken_generation_ = node->generation_;
    ++taken_;
    return node;
  }

  void Complete(WaitRecvNode &node, bool terminal = false, bool stale = false) {
    CheckOwner(node);
    assert(node.state_ == State::kTaken);
    --taken_;
    node.state_ = State::kIdle;
    if (terminal) {
      node.ready_ = false;
      node.enabled_ = false;
      return;
    }
    // EAGAIN invalidates the readiness we consumed, but must not erase a new
    // arrival notified while the receive was in progress.
    if (stale && node.generation_ == node.taken_generation_)
      node.ready_ = false;
    Append(deferred_, node, State::kDeferred);
  }

  void EndBatch() {
    assert(taken_ == 0);
    while (deferred_.head) {
      WaitRecvNode &node = *deferred_.head;
      Erase(deferred_, node);
      if (node.enabled_ && node.ready_)
        Append(ready_, node, State::kReady);
    }
  }

  // Removal is permanent; reuse requires a new registration/node. The owner
  // must not remove a node while its receive is in progress.
  void Remove(WaitRecvNode &node) {
    CheckOwner(node);
    assert(node.state_ != State::kTaken);
    if (node.state_ == State::kReady)
      Erase(ready_, node);
    else if (node.state_ == State::kDeferred)
      Erase(deferred_, node);
    node.ready_ = false;
    node.enabled_ = false;
  }

  // Deferred registrations are not immediately available; call EndBatch()
  // before parking the event-loop thread or starting the next batch.
  [[nodiscard]] bool Empty() const { return ready_.head == nullptr; }

 private:
  using State = WaitRecvNode::State;
  struct List {
    WaitRecvNode *head{nullptr};
    WaitRecvNode *tail{nullptr};
  };

  void CheckOwner(WaitRecvNode &node) {
    assert(node.owner_ == nullptr || node.owner_ == this);
    node.owner_ = this;
  }

  static void Append(List &list, WaitRecvNode &node, State state) {
    assert(node.state_ == State::kIdle);
    node.prev_ = list.tail;
    node.next_ = nullptr;
    if (list.tail)
      list.tail->next_ = &node;
    else
      list.head = &node;
    list.tail = &node;
    node.state_ = state;
  }

  static void Erase(List &list, WaitRecvNode &node) {
    if (node.prev_)
      node.prev_->next_ = node.next_;
    else
      list.head = node.next_;
    if (node.next_)
      node.next_->prev_ = node.prev_;
    else
      list.tail = node.prev_;
    node.prev_ = node.next_ = nullptr;
    node.state_ = State::kIdle;
  }

  List ready_;
  List deferred_;
  unsigned int taken_{0};
};

// Preserve one absolute microsecond deadline across stale readiness and reparks.
// timeout_us == -1 means infinite; all other valid values are nonnegative.
class WaitRecvDeadline {
 public:
  WaitRecvDeadline(int64_t timeout_us, uint64_t now) {
    assert(timeout_us >= -1);
    if (timeout_us < 0) return;
    uint64_t duration = static_cast<uint64_t>(timeout_us);
    constexpr uint64_t max = std::numeric_limits<uint64_t>::max();
    deadline_ = duration > max - now ? max : now + duration;
  }

  [[nodiscard]] uint64_t Expiration() const {
    assert(deadline_);
    return *deadline_;
  }

  [[nodiscard]] bool Expired(uint64_t now) const {
    return deadline_ && now >= *deadline_;
  }

  [[nodiscard]] std::optional<int64_t> Remaining(uint64_t now) const {
    if (!deadline_) return std::nullopt;
    if (now >= *deadline_) return 0;
    uint64_t remaining = *deadline_ - now;
    constexpr uint64_t max = std::numeric_limits<int64_t>::max();
    return static_cast<int64_t>(remaining > max ? max : remaining);
  }

 private:
  std::optional<uint64_t> deadline_;
};

}  // namespace junction::detail
