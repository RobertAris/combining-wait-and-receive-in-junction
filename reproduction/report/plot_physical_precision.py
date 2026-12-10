"""Plot the matched-block differences from the physical precision study."""

import argparse
import csv
import math
import os
from pathlib import Path
from statistics import median
from tempfile import NamedTemporaryFile


STUDY = {
    "purpose": "performance",
    "analysis_scope": "performance",
    "backend": "dpdk",
    "seed": "1112026",
    "registered": "64",
    "active": "8",
    "generator": "c-poll-v1",
    "pacing": "spin",
    "instrumentation": "release_ns",
    "library_sha256": "9a8e609313ecf2ec04c1f6d8e844c23ecf8231f8ba82384699c44dbd4bc05ac3",
}
CONDITIONS = {
    "64": ("64 B", {"rate": "1750", "warmup": "8750", "count": "301000"}),
    "4096": ("4 KiB", {"rate": "6000", "warmup": "30000", "count": "1032000"}),
}
BLOCKS = ("1", "2", "3", "4", "5")
CONTRASTS = {
    "wrapper": ("Wrapper", -0.15, "o", "#a34b16"),
    "native": ("Native", 0.15, "^", "#17618b"),
}
METRICS = (
    ("guest_cpu_us_per_request_delta_vs_direct", "Guest CPU", "µs/echo"),
    ("runtime_cpu_us_per_request_delta_vs_direct", "Whole-runtime CPU", "µs/echo"),
    ("p99_us_delta_vs_direct", "Intended-arrival p99", "µs"),
)
MEDIAN_POSITION = 6.6


def read_pairs(path):
    """Validate the frozen treatment and return differences by size, variant and block."""
    key_fields = ("size", "variant", "block")
    required_fields = STUDY.keys() | set(key_fields) | {
        "rate", "warmup", "count", "direct_id", "variant_id",
    }
    required_fields.update(field for field, _, _ in METRICS)
    expected = {
        (size, variant, block)
        for size in CONDITIONS
        for variant in CONTRASTS
        for block in BLOCKS
    }
    pairs = {}

    with Path(path).open(encoding="utf-8", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        fields = next(reader, [])
        if not fields or any(not field.strip() for field in fields) or len(set(fields)) != len(fields):
            raise ValueError("CSV must have a header with unique, nonempty column names")
        missing_fields = required_fields.difference(fields)
        if missing_fields:
            raise ValueError(f"missing CSV columns: {', '.join(sorted(missing_fields))}")
        metric_fields = [field for field in fields if field.endswith("_delta_vs_direct")]

        for values in reader:
            line = reader.line_num
            if len(values) != len(fields):
                raise ValueError(f"line {line}: expected {len(fields)} columns, got {len(values)}")
            row = dict(zip(fields, values))
            key = tuple(row[field] for field in key_fields)
            if key not in expected:
                raise ValueError(f"line {line}: unexpected (size, variant, block) {key}")
            if key in pairs:
                raise ValueError(f"line {line}: duplicate (size, variant, block) {key}")

            size, variant, block = key
            _, workload = CONDITIONS[size]
            prefix = (
                f"b{block}-r{STUDY['registered']}-a{STUDY['active']}"
                f"-s{size}-q{workload['rate']}"
            )
            treatment = {
                **STUDY,
                **workload,
                "direct_id": f"{prefix}-direct",
                "variant_id": f"{prefix}-{variant}",
            }
            for field, value in treatment.items():
                if row[field] != value:
                    raise ValueError(f"line {line}: {field} must be {value!r}, got {row[field]!r}")

            differences = {}
            for field in metric_fields:
                try:
                    value = float(row[field])
                except ValueError:
                    raise ValueError(
                        f"line {line}: {field} must be numeric, got {row[field]!r}"
                    ) from None
                if not math.isfinite(value):
                    raise ValueError(f"line {line}: {field} must be finite, got {row[field]!r}")
                differences[field] = value
            pairs[key] = differences

    missing = expected.difference(pairs)
    if missing:
        raise ValueError(f"missing (size, variant, block) rows: {sorted(missing)}")
    return pairs


def make_figure(data):
    """Draw separate linear panels for each workload and measured metric."""
    from matplotlib.figure import Figure
    from matplotlib.lines import Line2D
    from matplotlib.ticker import MaxNLocator

    figure = Figure(figsize=(7.3, 4.1), facecolor="white")
    axes = figure.subplots(2, 3)
    figure.subplots_adjust(left=0.132, right=0.983, bottom=0.145, top=0.815,
                           wspace=0.33, hspace=0.48)

    marks = {
        variant: dict(marker=marker, color=color, markerfacecolor="white",
                      markeredgewidth=1, markersize=4.6, linestyle="none")
        for variant, (_, _, marker, color) in CONTRASTS.items()
    }
    figure.legend(
        handles=[
            Line2D([], [], label=f"{label} − direct", **marks[variant])
            for variant, (label, _, _, _) in CONTRASTS.items()
        ],
        loc="center", bbox_to_anchor=(0.5575, 0.95), ncol=2,
        frameon=False, fontsize=10, handletextpad=0.45, columnspacing=1.5,
    )
    figure.supxlabel("Matched block", x=0.5575, y=0.045, fontsize=10)
    figure.text(0.983, 0.045, "Y scales vary by panel", ha="right", fontsize=8.5)

    block_positions = [int(block) for block in BLOCKS]
    ticks = [*block_positions, MEDIAN_POSITION]
    tick_labels = [*BLOCKS, "Median"]
    for row, (size, (payload, workload)) in enumerate(CONDITIONS.items()):
        bounds = axes[row, 0].get_position()
        rate = int(workload["rate"])
        figure.text(0.024, (bounds.y0 + bounds.y1) / 2, f"{payload} · {rate:,}/s",
                    rotation=90, ha="center", va="center", fontsize=10, weight="semibold")

        for col, (field, title, unit) in enumerate(METRICS):
            axis = axes[row, col]
            if row == 0:
                axis.set_title(f"{title}\n({unit})", fontsize=10, pad=7)
            axis.set_xticks(ticks, tick_labels)
            axis.set_xlim(0.5, 7.35)
            axis.yaxis.set_major_locator(MaxNLocator(nbins=4))
            axis.ticklabel_format(axis="y", style="plain", useOffset=False)
            axis.tick_params(axis="both", labelsize=9, length=2.5, width=0.6,
                             color="#889099", pad=3)
            axis.set_axisbelow(True)
            axis.grid(axis="y", color="#e2e5e8", linewidth=0.6)
            axis.axhline(0, color="#626b74", linewidth=0.85)
            axis.axvline(5.8, color="#ccd1d6", linewidth=0.7)
            axis.margins(y=0.12)
            for spine in ("top", "right"):
                axis.spines[spine].set_visible(False)
            for spine in ("left", "bottom"):
                axis.spines[spine].set_color("#a8afb6")
                axis.spines[spine].set_linewidth(0.65)

            for variant, (label, offset, _, color) in CONTRASTS.items():
                values = [data[size, variant, block][field] for block in BLOCKS]
                positions = [block + offset for block in block_positions]
                axis.plot(positions, values, label=label, zorder=3, **marks[variant])
                median_mark = {**marks[variant], "markerfacecolor": color, "markersize": 5.1}
                axis.plot(MEDIAN_POSITION + offset, median(values), zorder=3, **median_mark)

    return figure


def write_pdf(data, destination):
    from matplotlib import rc_context

    with rc_context({"font.family": "DejaVu Sans", "pdf.fonttype": 42}):
        figure = make_figure(data)
        # Publish a complete PDF and fail atomically if the destination exists.
        with NamedTemporaryFile(dir=destination.parent, suffix=".pdf") as temporary:
            figure.savefig(temporary, format="pdf")
            temporary.flush()
            os.link(temporary.name, destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paired_csv", type=Path, metavar="PAIRED_CSV")
    parser.add_argument("output_pdf", type=Path, metavar="NEW_PDF")
    args = parser.parse_args()
    try:
        write_pdf(read_pairs(args.paired_csv), args.output_pdf)
    except FileExistsError:
        parser.error(f"output path already exists: {args.output_pdf}")
    except (OSError, ValueError, csv.Error) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
