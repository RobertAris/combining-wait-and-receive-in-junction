"""Plot the five-block, single-node TAP development pilot from paired.csv."""

import argparse
import csv
import math
import os
from pathlib import Path
from statistics import median
from tempfile import NamedTemporaryFile


STUDY = {
    "purpose": "development",
    "analysis_scope": "development",
    "backend": "tap",
    "seed": "1112026",
    "registered": "64",
    "active": "8",
    "rate": "1000",
    "warmup": "5000",
    "count": "30000",
    "generator": "python",
    "pacing": "spin",
    "instrumentation": "release_ns",
    "library_sha256": "",
}
GROUPS = (
    ("64", "wrapper", "64 B wrapper"),
    ("64", "native", "64 B native"),
    ("4096", "wrapper", "4 KiB wrapper"),
    ("4096", "native", "4 KiB native"),
)
BLOCKS = ("1", "2", "3", "4", "5")
# Leave room at the row center for the median, which equals one of the points.
BLOCK_OFFSETS = (-0.37, -0.26, -0.15, 0.15, 0.26)
METRICS = (
    (
        "guest_cpu_us_per_request_delta_vs_direct",
        "Guest event-loop CPU",
        "µs/validated request",
    ),
    ("p99_us_delta_vs_direct", "Intended-arrival p99 latency", "µs"),
)


def read_pairs(source):
    """Validate the analyzer table and index the numeric differences by contrast."""
    key_fields = ("size", "variant", "block")
    required_fields = STUDY.keys() | set(key_fields) | {"direct_id", "variant_id"}
    required_fields.update(metric for metric, _, _ in METRICS)
    expected = {(size, variant, block) for size, variant, _ in GROUPS for block in BLOCKS}
    pairs = {}

    with source.open(encoding="utf-8", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        fields = next(reader, [])
        if (
            not fields
            or any(not field.strip() for field in fields)
            or len(set(fields)) != len(fields)
        ):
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
            for field, value in STUDY.items():
                if row[field] != value:
                    raise ValueError(f"line {line}: {field} must be {value!r}, got {row[field]!r}")

            key = tuple(row[field] for field in key_fields)
            if key not in expected:
                raise ValueError(f"line {line}: unexpected (size, variant, block) {key}")
            if key in pairs:
                raise ValueError(f"line {line}: duplicate (size, variant, block) {key}")

            size, variant, block = key
            prefix = (
                f"b{block}-r{STUDY['registered']}-a{STUDY['active']}-s{size}"
                f"-q{STUDY['rate']}"
            )
            for field, suffix in (("direct_id", "direct"), ("variant_id", variant)):
                run_id = f"{prefix}-{suffix}"
                if row[field] != run_id:
                    raise ValueError(
                        f"line {line}: {field} must be {run_id!r}, got {row[field]!r}"
                    )

            metrics = {}
            for field in metric_fields:
                try:
                    value = float(row[field])
                except ValueError:
                    raise ValueError(
                        f"line {line}: {field} must be numeric, got {row[field]!r}"
                    ) from None
                if not math.isfinite(value):
                    raise ValueError(f"line {line}: {field} must be finite, got {row[field]!r}")
                metrics[field] = value
            pairs[key] = metrics

    missing = expected.difference(pairs)
    if missing:
        raise ValueError(f"missing (size, variant, block) rows: {sorted(missing)}")
    return pairs


def make_figure(pairs):
    from matplotlib.figure import Figure
    from matplotlib.lines import Line2D
    from matplotlib.ticker import MaxNLocator

    block_mark = {
        "marker": "o",
        "markersize": 3.6,
        "markerfacecolor": "white",
        "markeredgecolor": "#29617e",
        "markeredgewidth": 0.8,
        "linestyle": "none",
    }
    median_mark = {
        "marker": "D",
        "markersize": 5.4,
        "color": "#192a36",
        "linestyle": "none",
    }

    figure = Figure(figsize=(7, 3.4), facecolor="white")
    axes = figure.subplots(1, 2, sharey=True)
    figure.subplots_adjust(left=0.175, right=0.98, bottom=0.16, top=0.78, wspace=0.14)
    figure.text(0.028, 0.94, "Single-node TAP development pilot", weight="semibold", va="center")
    figure.legend(
        handles=[Line2D([], [], **block_mark), Line2D([], [], **median_mark)],
        labels=["Block difference", "Group median"],
        loc="center right",
        bbox_to_anchor=(0.98, 0.94),
        ncol=2,
        fontsize=9,
        frameon=False,
        borderaxespad=0,
    )

    for axis, (metric, title, unit) in zip(axes, METRICS):
        axis.set_title(title, fontsize=10, weight="semibold", pad=9)
        axis.set_xlabel(f"Difference vs direct ({unit})")
        axis.xaxis.set_major_locator(MaxNLocator(nbins=6))
        axis.ticklabel_format(axis="x", style="plain", useOffset=False)
        axis.set_axisbelow(True)
        axis.grid(axis="x", color="#e5e9ed", linewidth=0.6)
        axis.axhline(1.5, color="#d1d7dd", linewidth=0.7)
        axis.axvline(0, color="#64707a", linewidth=0.9, linestyle="--")
        axis.margins(x=0.09)
        for spine in ("top", "left", "right"):
            axis.spines[spine].set_visible(False)
        axis.spines["bottom"].set_color("#9ea9b3")
        axis.tick_params(axis="x", length=3, color="#9ea9b3")
        axis.tick_params(axis="y", length=0, pad=7)

        for position, (size, variant, _) in enumerate(GROUPS):
            values = [pairs[size, variant, block][metric] for block in BLOCKS]
            axis.plot(values, [position + offset for offset in BLOCK_OFFSETS], **block_mark)
            axis.plot(median(values), position, **median_mark)

    axes[0].set_yticks(range(len(GROUPS)), [label for _, _, label in GROUPS])
    axes[0].set_ylim(len(GROUPS) - 0.5, -0.5)
    return figure


def write_pdf(pairs, destination):
    from matplotlib import rc_context

    with rc_context({"font.family": "DejaVu Sans", "font.size": 10, "pdf.fonttype": 42}):
        figure = make_figure(pairs)
        # Publish the finished PDF atomically and refuse to replace any existing path.
        with NamedTemporaryFile(dir=destination.parent, suffix=".pdf") as temporary:
            figure.savefig(temporary, format="pdf")
            temporary.flush()
            os.link(temporary.name, destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paired_csv", type=Path, help="integrated analyzer paired.csv")
    parser.add_argument("output_pdf", type=Path, help="path for a new figure PDF")
    args = parser.parse_args()

    try:
        pairs = read_pairs(args.paired_csv)
        write_pdf(pairs, args.output_pdf)
    except FileExistsError:
        parser.error(f"output path already exists: {args.output_pdf}")
    except (OSError, ValueError, csv.Error) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
