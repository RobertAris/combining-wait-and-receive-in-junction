#!/usr/bin/env python3
"""Render the final physical DPDK matrix from the analyzer's summary.csv."""

import argparse
import csv
from fractions import Fraction
from itertools import product
import math
import os
from pathlib import Path
import re
import tempfile


PAYLOADS = (64, 4096)
REGISTERED = (64, 256)
ACTIVE = (1, 16, 64)
PLANNED_BLOCKS = 5
WARMUP_SECONDS = 5
VARIANTS = {
    "direct": ("Direct epoll", "o", "#0072B2"),
    "wrapper": ("Application wrapper", "s", "#D55E00"),
    "native": ("Native wait_recv", "^", "#007D63"),
}
METRICS = {
    "p99_us": "Intended-arrival p99 (µs)",
    "runtime_cpu_us_per_request": "Host Junction runtime CPU\n(µs/validated request)",
}
# The declared treatment produces these metrics, but a reduced header can omit them.
OTHER_METRICS = (
    "send_lag_p99_us", "achieved_rps", "guest_cpu_us_per_request",
    "iokernel_cpu_us_per_request", "release_lag_p999_us", "p99_from_release_us",
    "p99_shift_us", "p99_from_send_us", "client_thread_cpu_fraction", "client_max_outstanding",
)
STATS = ("min", "median", "max")
STUDY = {
    "purpose": "performance", "analysis_scope": "performance", "backend": "dpdk",
    "generator": "c-poll-v1", "pacing": "spin", "instrumentation": "release_ns",
}
INTEGER_FIELDS = (
    "seed", "registered", "active", "size", "rate", "count", "warmup",
    "planned_blocks", "valid_blocks", "paired_blocks",
)
MAX_U64 = (1 << 64) - 1
INTEGER = re.compile(r"-?(?:0|[1-9][0-9]*)")
NUMBER = re.compile(r"-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")


def metric_columns(metric):
    return tuple(f"{metric}_{stat}" for stat in STATS)


def summary_metrics(header):
    required = {*STUDY, *INTEGER_FIELDS, "library_sha256", "variant"}
    for metric in METRICS:
        required.update(metric_columns(metric))
    if len(header) != len(set(header)) or not required.issubset(header):
        raise ValueError("missing or duplicate summary columns")

    extra = set(header) - required
    metrics = [*METRICS]
    for metric in OTHER_METRICS:
        columns = set(metric_columns(metric))
        if extra.intersection(columns):
            if not columns.issubset(extra):
                raise ValueError(f"incomplete summary columns for {metric}")
            metrics.append(metric)
            extra.difference_update(columns)
    if extra:
        raise ValueError(f"unexpected summary columns: {', '.join(sorted(extra))}")
    return metrics


def read_integer(name, raw):
    if not INTEGER.fullmatch(raw):
        raise ValueError(f"{name} must be an integer")
    value = int(raw)
    # The study seed is a signed Python integer. The analyzer's case fields are uint64.
    if name != "seed":
        minimum = 1 if name in ("size", "registered", "active", "rate", "count") else 0
        if not minimum <= value <= MAX_U64:
            raise ValueError(f"{name} is out of range")
    return value


def read_range(row, metric, paired):
    raw = tuple(row[column] for column in metric_columns(metric))
    if paired == 0:
        if any(raw):
            raise ValueError(f"{metric} must be empty with zero paired blocks")
        return None
    if not all(NUMBER.fullmatch(value) for value in raw):
        raise ValueError(f"{metric} requires three finite numbers")

    low, median, high = (float(value) for value in raw)
    if not all(map(math.isfinite, (low, median, high))) or not low <= median <= high:
        raise ValueError(f"{metric} requires finite min <= median <= max")
    if (metric == "p99_us" and low <= 0) or (metric != "p99_shift_us" and low < 0):
        raise ValueError(f"{metric} has an invalid minimum")
    if metric in METRICS:
        if paired == 1 and low != high:
            raise ValueError(f"{metric} requires equal min, median, and max with one paired block")
        # Match the analyzer's statistics.median arithmetic for two floats.
        if paired == 2 and median != (low + high) / 2:
            raise ValueError(f"{metric} median must equal the midpoint with two paired blocks")
    return low, median, high


def read_summary(path):
    cells = {}
    rates = {size: set() for size in PAYLOADS}
    study_window = None
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        header = next(reader, [])
        metrics = summary_metrics(header)
        for values in reader:
            try:
                if len(values) != len(header):
                    raise ValueError("row does not match the summary header")
                row = dict(zip(header, values))
                for name, expected in STUDY.items():
                    if row[name] != expected:
                        raise ValueError(f"{name} must be {expected!r}")
                digest = row["library_sha256"]
                if not re.fullmatch(r"[0-9a-f]{64}", digest):
                    raise ValueError("library_sha256 must identify the compiled client engine")

                numbers = {name: read_integer(name, row[name]) for name in INTEGER_FIELDS}
                size, reg, active, rate = (numbers[name] for name in ("size", "registered", "active", "rate"))
                variant = row["variant"]
                if size not in PAYLOADS or reg not in REGISTERED or active not in ACTIVE or variant not in VARIANTS:
                    raise ValueError("unexpected payload, socket count, or variant")
                if numbers["warmup"] != WARMUP_SECONDS * rate:
                    raise ValueError(f"warmup must equal {WARMUP_SECONDS} * rate ({WARMUP_SECONDS} seconds)")

                window = (numbers["seed"], digest, Fraction(numbers["count"], rate))
                if study_window is None:
                    study_window = window
                if window != study_window:
                    raise ValueError("mixed seeds, client libraries, or measured phase durations")

                paired = numbers["paired_blocks"]
                if (numbers["planned_blocks"] != PLANNED_BLOCKS
                        or not paired <= numbers["valid_blocks"] <= PLANNED_BLOCKS):
                    raise ValueError("expected paired <= valid <= planned and five planned blocks")
                cell = cells.setdefault((size, reg, active, rate), {})
                if variant in cell:
                    raise ValueError("duplicate variant in a workload cell")
                if cell and next(iter(cell.values()))[0] != paired:
                    raise ValueError("variants disagree on the paired block count")
                ranges = {metric: read_range(row, metric, paired) for metric in metrics}
                cell[variant] = paired, ranges, numbers["valid_blocks"]
                rates[size].add(rate)
            except ValueError as error:
                raise ValueError(f"summary line {reader.line_num}: {error}") from error

    for size, levels in rates.items():
        if len(levels) != 3:
            raise ValueError(f"expected exactly three offered rates for {size}-byte payloads")
        for reg, active, rate in product(REGISTERED, ACTIVE, sorted(levels)):
            if cells.get((size, reg, active, rate), {}).keys() != VARIANTS.keys():
                raise ValueError(f"incomplete workload cell: {size} bytes, {reg} registered, "
                                 f"{active} active, {rate} requests/s")
            cell = cells[size, reg, active, rate]
            valid_counts = [row[2] for row in cell.values()]
            # A run contributes to a paired block only when all three variants validate.
            minimum_paired = max(0, sum(valid_counts) - 2 * PLANNED_BLOCKS)
            if cell["direct"][0] < minimum_paired:
                raise ValueError(f"paired count is impossible for the three valid counts {valid_counts}")
    return cells, {size: sorted(levels) for size, levels in rates.items()}


def plot_page(cells, size, registered, rates):
    from matplotlib.figure import Figure
    from matplotlib.lines import Line2D
    from matplotlib.ticker import LogLocator, MaxNLocator, NullLocator, StrMethodFormatter
    from matplotlib.transforms import ScaledTranslation

    figure = Figure(figsize=(7.4, 4.6), layout="none")
    axes = figure.subplots(2, 3, sharey="row")
    figure.subplots_adjust(left=0.138, right=0.983, top=0.836, bottom=0.220, wspace=0.16, hspace=0.58)
    figure.suptitle(f"DirectPath queue steering · {size:,}-byte payload · {registered} registered sockets", y=0.968)

    log_rates = [math.log(rate) for rate in rates]
    x_padding = 0.14 * (log_rates[-1] - log_rates[0])
    x_limits = math.exp(log_rates[0] - x_padding), math.exp(log_rates[-1] + x_padding)
    # Separate coincident series in display units while keeping their data x at the offered rate.
    shifts = [ScaledTranslation(points / 72, 0, figure.dpi_scale_trans) for points in (-4.5, 0, 4.5)]

    for row_axes, (metric, label) in zip(axes, METRICS.items()):
        latency = metric == "p99_us"
        row_axes[0].set_ylabel(label)
        if latency:
            row_axes[0].set_yscale("log")
        bounds = []
        for axis, active in zip(row_axes, ACTIVE):
            if latency:
                axis.set_title(f"{active} active {'socket' if active == 1 else 'sockets'}", pad=5)
            axis.set_xscale("log")
            tick_labels = []
            for rate in rates:
                cell = cells[size, registered, active, rate]
                paired = cell["direct"][0]
                tick_labels.append(f"{rate:,}\nn={paired}")
                if not paired:
                    continue
                for shift, (variant, (_, marker, color)) in zip(shifts, VARIANTS.items()):
                    low, median, high = cell[variant][1][metric]
                    transform = axis.transData + shift
                    axis.vlines(rate, low, high, color=color, linewidth=0.95, transform=transform)
                    axis.plot([rate, rate], [low, high], "_", color=color, markersize=4,
                              markeredgewidth=0.95, transform=transform)
                    axis.plot(rate, median, marker, color=color, markersize=4, transform=transform)
                    bounds.extend((low, high))
            axis.set_xticks(rates, tick_labels)
            axis.set_xlim(x_limits)
            axis.xaxis.set_minor_locator(NullLocator())
            axis.grid(axis="y", color="0.89", linewidth=0.6)
            axis.set_axisbelow(True)
            axis.spines[["top", "right"]].set_visible(False)

        # Shared limits aid comparisons across active socket counts. A little space
        # below zero keeps zero-valued CPU markers and whisker caps fully visible.
        if latency:
            if bounds:
                low, high = min(bounds), max(bounds)
                padding = max(0.08, 0.08 * (math.log(high) - math.log(low)))
                row_axes[0].set_ylim(low * math.exp(-padding), high * math.exp(padding))
            else:
                row_axes[0].set_ylim(1, 10)
            low, high = row_axes[0].get_ylim()
            decades = math.log10(high) - math.log10(low)
            if decades < 0.9:
                locator = MaxNLocator(nbins=4)
            else:
                locator = LogLocator(subs=(1, 2, 5) if decades < 2 else (1,), numticks=5)
            row_axes[0].yaxis.set_minor_locator(NullLocator())
            row_axes[0].yaxis.set_major_formatter(StrMethodFormatter("{x:g}"))
        else:
            high = max(bounds, default=0) or 1
            row_axes[0].set_ylim(-0.05 * high, 1.08 * high)
            locator = MaxNLocator(nbins=4)
        row_axes[0].yaxis.set_major_locator(locator)

    handles = [Line2D([], [], linestyle="none", marker=marker, color=color, markersize=4, label=label)
               for label, marker, color in VARIANTS.values()]
    figure.supxlabel("Offered load (requests/s)", x=0.56, y=0.105, fontsize=9)
    figure.legend(handles=handles, loc="lower center", bbox_to_anchor=(0.5, 0.042), ncol=3, frameon=False)
    figure.text(0.5, 0.026, "Points show median. Whiskers span observed min–max. n = matched blocks out of 5.",
                ha="center", va="center", fontsize=8)
    return figure


def write_pdf(cells, rates, output):
    import matplotlib
    from matplotlib.backends.backend_pdf import PdfPages

    # Keep the finished PDF in the destination directory so a hard link publishes
    # it atomically and refuses even a concurrently created destination.
    with tempfile.NamedTemporaryFile(prefix=".physical-grid-", suffix=".pdf", dir=output.parent) as staged:
        with matplotlib.rc_context():
            matplotlib.rcdefaults()
            matplotlib.rcParams.update({"font.size": 8.5, "pdf.fonttype": 42, "axes.linewidth": 0.7})
            metadata = {"Title": "Junction physical DPDK performance matrix", "Creator": Path(__file__).name}
            with PdfPages(staged, metadata=metadata) as pdf:
                for size, registered in product(PAYLOADS, REGISTERED):
                    pdf.savefig(plot_page(cells, size, registered, rates[size]))
        staged.flush()
        os.link(staged.name, output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("summary", type=Path, metavar="SUMMARY_CSV")
    parser.add_argument("output", type=Path, metavar="NEW_PDF")
    args = parser.parse_args()

    try:
        if os.path.lexists(args.output):
            raise ValueError(f"output already exists: {args.output}")
        cells, rates = read_summary(args.summary)
        if os.environ.get("MPLCONFIGDIR"):
            write_pdf(cells, rates, args.output)
        else:
            with tempfile.TemporaryDirectory(prefix="physical-grid-mpl-") as config:
                os.environ["MPLCONFIGDIR"] = config
                write_pdf(cells, rates, args.output)
    except (OSError, ValueError, csv.Error, ImportError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()
