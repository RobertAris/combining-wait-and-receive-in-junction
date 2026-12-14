#include <algorithm>
#include <array>
#include <charconv>
#include <cstddef>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <initializer_list>
#include <iostream>
#include <limits>
#include <optional>
#include <stdexcept>
#include <string>
#include <string_view>
#include <system_error>
#include <utility>
#include <vector>

namespace {

namespace fs = std::filesystem;
using Ns = std::uint64_t;

constexpr std::size_t kShards = 8;
constexpr std::size_t kSockets = 64;
constexpr std::size_t kRowBytes = 40;
constexpr std::size_t kMaxRows = 4'000'000;
constexpr Ns kSecondNs = 1'000'000'000;
constexpr std::uint32_t kUnscheduled = 0;
constexpr std::uint32_t kOk = 1;
constexpr std::uint32_t kOverload = 2;
constexpr std::uint32_t kCorrupt = 4;
constexpr std::size_t kStatusCount = 10;

struct Config {
  fs::path directory;
  std::string phase;
  std::size_t rows;
  std::size_t width;
  bool one_socket_group;
  std::uint32_t frame_bytes;
  Ns rate;
  Ns epoch;
  Ns wall_end;
  Ns drain_end;

  std::size_t shard_for(std::size_t i) const {
    // Each shard's rows are in ascending global order for all four shapes.
    return (one_socket_group ? i / 8 : i) % kShards;
  }

  std::size_t socket_for(std::size_t i) const {
    return (one_socket_group ? i / 8 : i) % kSockets;
  }
};

Ns parse_integer(std::string_view arg, const char* name) {
  Ns value = 0;
  const auto end = arg.data() + arg.size();
  const auto parsed = std::from_chars(arg.data(), end, value);
  if (parsed.ec != std::errc{} || parsed.ptr != end) {
    throw std::runtime_error(std::string("invalid integer for ") + name);
  }
  return value;
}

Config parse_config(int argc, char** argv) {
  if (argc != 9) {
    throw std::runtime_error(
        "usage: score_rows directory warmup|measure spaced|one8|across8|across32 "
        "N rate frame_bytes epoch_ns drain_end_ns");
  }
  const std::string phase = argv[2];
  if (phase != "warmup" && phase != "measure") {
    throw std::runtime_error("invalid phase");
  }
  const std::string_view shape = argv[3];
  std::size_t width = 0;
  if (shape == "spaced") {
    width = 1;
  } else if (shape == "one8" || shape == "across8") {
    width = 8;
  } else if (shape == "across32") {
    width = 32;
  } else {
    throw std::runtime_error("invalid arrival shape");
  }
  const Ns rows = parse_integer(argv[4], "N");
  const Ns rate = parse_integer(argv[5], "rate");
  const Ns frame_bytes = parse_integer(argv[6], "frame_bytes");
  const Ns epoch = parse_integer(argv[7], "epoch_ns");
  const Ns drain_end = parse_integer(argv[8], "drain_end_ns");
  if (rows == 0 || rows > kMaxRows || rows % 512 != 0) {
    throw std::runtime_error("N must be a positive multiple of 512 at most 4000000");
  }
  if (frame_bytes != 64 && frame_bytes != 4096) {
    throw std::runtime_error("frame_bytes must be 64 or 4096");
  }
  if (rate == 0 || rate > kSecondNs) {
    throw std::runtime_error("rate must be in [1, 1000000000]");
  }
  if (epoch == 0) {
    throw std::runtime_error("epoch_ns must be positive");
  }
  // The row cap bounds all products by N * kSecondNs. Check the largest
  // clock addition once, which also bounds every group's intended timestamp.
  const Ns duration = rows * kSecondNs / rate;
  if (duration > std::numeric_limits<Ns>::max() - epoch) {
    throw std::runtime_error("wall cutoff overflows");
  }
  const Ns wall_end = epoch + duration;
  if (drain_end < wall_end) {
    throw std::runtime_error("drain end precedes wall cutoff");
  }
  if (!fs::is_directory(argv[1])) {
    throw std::runtime_error("input path must be a directory");
  }
  return {argv[1], phase, static_cast<std::size_t>(rows), width, shape == "one8",
          static_cast<std::uint32_t>(frame_bytes), rate, epoch, wall_end, drain_end};
}

struct Row {
  Ns release;
  Ns first_attempt;
  Ns full_write;
  Ns complete;
  std::uint32_t bytes_sent;
  std::uint32_t status;
};

template <typename UInt>
UInt little_endian(const unsigned char* src) {
  UInt value = 0;
  for (std::size_t byte = 0; byte < sizeof(value); ++byte) {
    value |= static_cast<UInt>(src[byte]) << (8 * byte);
  }
  return value;
}

class ShardReader {
 public:
  void open(fs::path path, std::size_t rows) {
    path_ = std::move(path);
    if (!fs::is_regular_file(path_) || fs::file_size(path_) != rows * kRowBytes) {
      throw std::runtime_error(path_.string() + ": expected a regular file of exact size");
    }
    input_.open(path_, std::ios::binary);
    if (!input_) {
      throw std::runtime_error(path_.string() + ": cannot open file");
    }
    remaining_ = rows;
  }

  Row read() {
    if (next_ == buffered_) {
      buffered_ = std::min(remaining_, kBufferRows);
      const auto bytes = static_cast<std::streamsize>(buffered_ * kRowBytes);
      if (buffered_ == 0 || !input_.read(reinterpret_cast<char*>(buffer_.data()), bytes)) {
        throw std::runtime_error(path_.string() + ": short read or I/O error");
      }
      remaining_ -= buffered_;
      next_ = 0;
    }
    const auto* p = buffer_.data() + next_++ * kRowBytes;
    return {little_endian<Ns>(p), little_endian<Ns>(p + 8),
            little_endian<Ns>(p + 16), little_endian<Ns>(p + 24),
            little_endian<std::uint32_t>(p + 32), little_endian<std::uint32_t>(p + 36)};
  }

  void finish() {
    if (remaining_ != 0 || next_ != buffered_ ||
        input_.peek() != std::ifstream::traits_type::eof() || !input_.eof() || input_.bad()) {
      throw std::runtime_error(path_.string() + ": unexpected stream length or I/O error");
    }
  }

 private:
  static constexpr std::size_t kBufferRows = 256;
  fs::path path_;
  std::ifstream input_;
  std::array<unsigned char, kBufferRows * kRowBytes> buffer_;
  std::size_t next_ = 0;
  std::size_t buffered_ = 0;
  std::size_t remaining_ = 0;
};

const char* invalid_row(const Row& row, Ns intended, const Config& config) {
  if (row.status >= kStatusCount || row.bytes_sent > config.frame_bytes) {
    return "invalid status or byte count";
  }
  if ((row.release == 0) != (row.status == kUnscheduled)) {
    return "release timestamp disagrees with row status";
  }
  // The sender drops overloaded arrivals at release, before enqueueing them.
  if ((row.status == kUnscheduled || row.status == kOverload) &&
      (row.first_attempt != 0 || row.full_write != 0 || row.complete != 0 ||
       row.bytes_sent != 0)) {
    return "unscheduled or overloaded row has send or completion data";
  }
  if ((row.bytes_sent != 0 && row.first_attempt == 0) ||
      (row.full_write != 0) != (row.bytes_sent == config.frame_bytes) ||
      (row.complete != 0 && row.full_write == 0) ||
      (row.complete != 0) != (row.status == kOk) ||
      (row.status == kCorrupt && row.bytes_sent == 0)) {
    return "inconsistent stages, status, or byte count";
  }
  // The sender checks the deadline before recording a release, attempt, or reply.
  if (row.release >= config.drain_end || row.first_attempt >= config.drain_end ||
      row.complete >= config.drain_end) {
    return "release, first attempt, or completion is at or beyond the drain deadline";
  }
  // Full writes are timestamped after send returns and may fall exactly at drain_end.
  // Zero represents an unobserved stage. Fixed-window tallies use the separate wall cutoff.
  Ns previous = intended;
  for (const Ns timestamp : {row.release, row.first_attempt, row.full_write, row.complete}) {
    if (timestamp != 0) {
      if (timestamp < previous || timestamp > config.drain_end) {
        return "timestamp is out of order or outside the scheduled/drain bounds";
      }
      previous = timestamp;
    }
  }
  return nullptr;
}

std::size_t nearest_rank(std::size_t count, std::size_t percentile) {
  return (count * percentile + 99) / 100;
}

std::optional<Ns> value_at_rank(std::vector<Ns>& samples, std::size_t rank) {
  if (rank == 0 || rank > samples.size()) {
    return std::nullopt;
  }
  const auto nth = samples.begin() + static_cast<std::ptrdiff_t>(rank - 1);
  std::nth_element(samples.begin(), nth, samples.end());
  return *nth;
}

struct Summary {
  std::size_t count;
  std::optional<Ns> p50;
  std::optional<Ns> p99;
  std::optional<Ns> max;
};

Summary summarize(std::vector<Ns>& samples) {
  if (samples.empty()) {
    return {0, std::nullopt, std::nullopt, std::nullopt};
  }
  return {samples.size(), value_at_rank(samples, nearest_rank(samples.size(), 50)),
          value_at_rank(samples, nearest_rank(samples.size(), 99)),
          *std::max_element(samples.begin(), samples.end())};
}

struct GroupStage {
  std::size_t observed = 0;
  Ns earliest = std::numeric_limits<Ns>::max();
  Ns latest = 0;

  void observe(Ns time) {
    if (time != 0) {
      ++observed;
      earliest = std::min(earliest, time);
      latest = std::max(latest, time);
    }
  }
};

struct GroupSpreads {
  std::size_t count = 0;
  std::vector<Ns> values;

  void record(const GroupStage& group, std::size_t width) {
    if (group.observed == width) {
      ++count;
      if (width > 1) {
        values.push_back(group.latest - group.earliest);
      }
    }
  }

  Summary summary() {
    // Every observed singleton group has exactly zero spread.
    if (count != 0 && values.empty()) {
      return {count, 0, 0, 0};
    }
    return summarize(values);
  }
};

struct Tallies {
  std::size_t rows_read = 0;
  std::size_t wall_releases = 0;
  std::size_t wall_first_attempts = 0;
  std::size_t wall_sends = 0;
  std::size_t wall_replies = 0;
  std::array<std::size_t, kStatusCount> status_counts{};
  std::array<std::size_t, kSockets> expected_counts_per_socket{};
  std::array<std::size_t, kSockets> wall_sends_per_socket{};
  std::array<std::size_t, kSockets> wall_replies_per_socket{};
  GroupSpreads releases;
  GroupSpreads first_attempts;
  GroupSpreads full_writes;
  std::vector<Ns> first_attempt_lateness;
  std::vector<Ns> full_write_lateness;
  std::vector<Ns> latency;
};

bool in_wall(Ns time, const Config& config) {
  return time != 0 && time >= config.epoch && time < config.wall_end;
}

Tallies score(const Config& config) {
  std::array<ShardReader, kShards> shards;
  for (std::size_t shard = 0; shard < shards.size(); ++shard) {
    const auto name = config.phase + "-shard-" + std::to_string(shard) + ".bin";
    shards[shard].open(config.directory / name, config.rows / kShards);
  }
  Tallies tallies;
  tallies.first_attempt_lateness.reserve(config.rows);
  tallies.full_write_lateness.reserve(config.rows);
  tallies.latency.reserve(config.rows);
  if (config.width > 1) {
    const auto groups = config.rows / config.width;
    tallies.releases.values.reserve(groups);
    tallies.first_attempts.values.reserve(groups);
    tallies.full_writes.values.reserve(groups);
  }
  for (std::size_t start = 0; start < config.rows; start += config.width) {
    const Ns intended = config.epoch + static_cast<Ns>(start) * kSecondNs / config.rate;
    GroupStage releases, first_attempts, full_writes;
    // Merge by scheduled index to keep only one arrival group's timestamps.
    for (std::size_t i = start; i < start + config.width; ++i) {
      const auto shard = config.shard_for(i);
      const Row row = shards[shard].read();
      if (const char* error = invalid_row(row, intended, config)) {
        throw std::runtime_error("shard " + std::to_string(shard) +
                                 ", scheduled index " + std::to_string(i) + ": " + error);
      }
      const auto socket = config.socket_for(i);
      ++tallies.rows_read;
      ++tallies.status_counts[row.status];
      ++tallies.expected_counts_per_socket[socket];
      tallies.wall_releases += in_wall(row.release, config);
      tallies.wall_first_attempts += in_wall(row.first_attempt, config);
      if (in_wall(row.full_write, config)) {
        ++tallies.wall_sends;
        ++tallies.wall_sends_per_socket[socket];
      }
      if (in_wall(row.complete, config)) {
        ++tallies.wall_replies;
        ++tallies.wall_replies_per_socket[socket];
      }
      // Cohort timing and latency describe all observed stages through drain.
      releases.observe(row.release);
      first_attempts.observe(row.first_attempt);
      full_writes.observe(row.full_write);
      if (row.first_attempt != 0) {
        tallies.first_attempt_lateness.push_back(row.first_attempt - intended);
      }
      if (row.full_write != 0) {
        tallies.full_write_lateness.push_back(row.full_write - intended);
      }
      if (row.complete != 0) {
        tallies.latency.push_back(row.complete - intended);
      }
    }
    tallies.releases.record(releases, config.width);
    tallies.first_attempts.record(first_attempts, config.width);
    tallies.full_writes.record(full_writes, config.width);
  }
  for (auto& shard : shards) {
    shard.finish();
  }
  return tallies;
}

struct LatencyRank {
  std::optional<Ns> lower;
  std::optional<Ns> upper;
  std::optional<Ns> successful;
};

LatencyRank latency_rank(std::vector<Ns>& observed, std::size_t scheduled,
                         std::size_t percentile) {
  const auto rank = nearest_rank(scheduled, percentile);
  const auto missing = scheduled - observed.size();
  const auto successful = value_at_rank(observed, nearest_rank(observed.size(), percentile));
  if (missing == 0) {
    return {successful, successful, successful};
  }
  // Unverified rows contribute zero to the lower-bound population and
  // infinity to the upper-bound population. No per-socket follow-up is known.
  const auto lower = rank <= missing ? std::optional<Ns>{0}
                                     : value_at_rank(observed, rank - missing);
  return {lower, value_at_rank(observed, rank), successful};
}

void print_value(std::ostream& out, std::optional<Ns> value) {
  if (value) {
    out << *value;
  } else {
    out << "null";
  }
}

void print_summary(std::ostream& out, const Summary& summary) {
  out << "{\"count\":" << summary.count << ",\"p50\":";
  print_value(out, summary.p50);
  out << ",\"p99\":";
  print_value(out, summary.p99);
  out << ",\"max\":";
  print_value(out, summary.max);
  out << '}';
}

template <std::size_t Size>
void print_array(std::ostream& out, const std::array<std::size_t, Size>& counts) {
  out << '[' << counts.front();
  for (std::size_t i = 1; i < Size; ++i) {
    out << ',' << counts[i];
  }
  out << ']';
}

void print_bounds(std::ostream& out, const LatencyRank& rank) {
  out << '[';
  print_value(out, rank.lower);
  out << ',';
  print_value(out, rank.upper);
  out << ']';
}

void print_result(std::ostream& out, const Config& config, Tallies& tallies) {
  const auto validated = tallies.latency.size();
  const auto groups = config.rows / config.width;
  const auto p50 = latency_rank(tallies.latency, config.rows, 50);
  const auto p99 = latency_rank(tallies.latency, config.rows, 99);
  out << "{\"scheduled\":" << config.rows
      << ",\"wall_duration_ns\":" << config.wall_end - config.epoch
      << ",\"rows_read\":" << tallies.rows_read
      << ",\"bytes_read\":" << tallies.rows_read * kRowBytes
      << ",\"wall_releases\":" << tallies.wall_releases
      << ",\"wall_first_attempts\":" << tallies.wall_first_attempts
      << ",\"wall_sends\":" << tallies.wall_sends
      << ",\"wall_replies\":" << tallies.wall_replies
      << ",\"validated\":" << validated
      << ",\"bytes_validated\":" << static_cast<std::uint64_t>(validated) * config.frame_bytes
      << ",\"complete_after_wall\":" << validated - tallies.wall_replies
      << ",\"status_counts\":";
  print_array(out, tallies.status_counts);  // Indexed by raw status code, 0 through 9.
  out << ",\"expected_counts_per_socket\":";
  print_array(out, tallies.expected_counts_per_socket);
  out << ",\"wall_sends_per_socket\":";
  print_array(out, tallies.wall_sends_per_socket);
  out << ",\"wall_replies_per_socket\":";
  print_array(out, tallies.wall_replies_per_socket);
  out << ",\"groups_total\":" << groups
      << ",\"incomplete_groups\":{\"release\":" << groups - tallies.releases.count
      << ",\"first_attempt\":" << groups - tallies.first_attempts.count
      << ",\"full_write\":" << groups - tallies.full_writes.count
      << "},\"release_group_spread_ns\":";
  print_summary(out, tallies.releases.summary());
  out << ",\"first_attempt_group_spread_ns\":";
  print_summary(out, tallies.first_attempts.summary());
  out << ",\"full_write_group_spread_ns\":";
  print_summary(out, tallies.full_writes.summary());
  out << ",\"first_attempt_lateness_ns\":";
  print_summary(out, summarize(tallies.first_attempt_lateness));
  out << ",\"full_write_lateness_ns\":";
  print_summary(out, summarize(tallies.full_write_lateness));
  out << ",\"latency_all_ns\":{\"p50\":";
  print_bounds(out, p50);
  out << ",\"p99\":";
  print_bounds(out, p99);
  out << "},\"latency_success_ns\":{\"count\":" << validated << ",\"p50\":";
  print_value(out, p50.successful);
  out << ",\"p99\":";
  print_value(out, p99.successful);
  out << "}}\n";
}

}  // namespace

int main(int argc, char** argv) {
  try {
    const Config config = parse_config(argc, argv);
    Tallies tallies = score(config);
    print_result(std::cout, config, tallies);
    return std::cout.flush() ? 0 : 1;
  } catch (const std::exception& error) {
    std::cerr << "score_rows: " << error.what() << '\n';
    return 1;
  }
}
