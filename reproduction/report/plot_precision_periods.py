#!/usr/bin/env python3
"""Plot native-minus-direct differences for the original and D36 precision studies."""

import argparse
import csv
from io import BytesIO
from pathlib import Path
from statistics import median

from compare_wrapper import write_output
from plot_physical_precision import BLOCKS, CONDITIONS, METRICS, read_pairs
from precision_replication import summarize


def draw_period(axis, center, label, expected, marker, face, blocks, metric):
    if blocks is None:
        return f"{label}\nPayload omitted"
    if blocks:
        ordered = sorted(blocks)
        # Keep the same slot for a block even when other triplets fail.
        positions = [center + 0.09 * (block - (expected + 1) / 2) for block in ordered]
        values = [blocks[block][metric] for block in ordered]
        axis.hlines(median(values), center - 0.32, center + 0.32,
                    color="0.15", linewidth=2, zorder=2)
        axis.plot(positions, values, linestyle="none", marker=marker, markersize=5.5,
                  markerfacecolor=face, markeredgecolor="0.15", zorder=3, label=label)
    return f"{label}\n{len(blocks)}/{expected} blocks"


def make_figure(original, repeat):
    """Render the two periods on shared axes within each payload and metric."""
    from matplotlib.figure import Figure
    from matplotlib.ticker import MaxNLocator

    later = {
        str(setting["size"]): {
            entry["block"]: entry["deltas"]
            for entry in setting["contrasts"]["native-minus-direct"]["block_deltas"]
        }
        for setting in repeat["settings"]
    }

    figure = Figure(figsize=(11, 8.5), facecolor="white")
    axes = figure.subplots(2, 3)
    figure.subplots_adjust(left=0.13, right=0.97, bottom=0.16, top=0.78,
                           wspace=0.32, hspace=0.45)
    figure.suptitle("Native minus direct epoll", y=0.947, fontsize=19, weight="semibold")
    figure.text(0.5, 0.894, "Original precision study and D36 repeat on the same two hosts",
                ha="center", fontsize=11)
    figure.text(0.13, 0.071,
                "Points show completed matched triplets. Bars show within-period medians.",
                fontsize=10)
    figure.text(0.13, 0.046,
                "Positive values indicate higher native CPU cost or latency. Y scales vary by panel.",
                fontsize=10)

    for row, (size, (payload, workload)) in enumerate(CONDITIONS.items()):
        bounds = axes[row, 0].get_position()
        rate = int(workload["rate"])
        figure.text(0.037, (bounds.y0 + bounds.y1) / 2,
                    f"{payload}\n{rate:,} requests/s", rotation=90, ha="center", va="center",
                    fontsize=11, weight="semibold")
        earlier = {int(block): original[size, "native", block] for block in BLOCKS}
        for col, (field, title, unit) in enumerate(METRICS):
            axis = axes[row, col]
            if row == 0:
                axis.set_title(f"{title}\n({unit})", fontsize=11, pad=8)
            axis.yaxis.set_major_locator(MaxNLocator(nbins=5))
            axis.ticklabel_format(axis="y", style="plain", useOffset=False)
            axis.tick_params(axis="both", labelsize=10, length=3, color="0.55")
            axis.tick_params(axis="x", length=0, pad=6)
            axis.set_axisbelow(True)
            axis.grid(axis="y", color="0.9", linewidth=0.6)
            axis.axhline(0, color="0.45", linewidth=0.9)
            axis.margins(y=0.14)
            for spine in ("top", "right"):
                axis.spines[spine].set_visible(False)
            for spine in ("bottom", "left"):
                axis.spines[spine].set_color("0.65")

            labels = [
                draw_period(axis, 0, "Original", len(BLOCKS), "o", "white", earlier, field),
                draw_period(axis, 1, "Later", repeat["study"]["reps"], "^", "0.15",
                            later.get(size), field.removesuffix("_delta_vs_direct")),
            ]
            axis.set_xticks([0, 1], labels)
            axis.set_xlim(-0.46, 1.46)
    return figure


def write_pdf(original, repeat, destination):
    from matplotlib import rc_context

    with rc_context({"font.family": "DejaVu Sans", "pdf.fonttype": 42}):
        figure = make_figure(original, repeat)
        with BytesIO() as pdf:
            figure.savefig(pdf, format="pdf", metadata={"CreationDate": None})
            write_output(destination, pdf.getvalue())


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("original", type=Path, metavar="ORIGINAL_PAIRED_CSV")
    parser.add_argument("repeat", type=Path, metavar="REPEAT_STUDY")
    parser.add_argument("output", type=Path, metavar="NEW_PDF")
    args = parser.parse_args()
    try:
        write_pdf(read_pairs(args.original), summarize(args.repeat), args.output)
    except FileExistsError:
        parser.error(f"output path already exists: {args.output}")
    except (OSError, ValueError, csv.Error, RecursionError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
