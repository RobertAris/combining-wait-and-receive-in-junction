"""Plot the two locked held ECHO event-loop CPU contrasts."""

import argparse
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path

import matplotlib
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.lines import Line2D

from paired_effects import BLOCKS, _reject_constant, _unique_object, evaluate, freeze_echo


PAYLOADS = ((64, "64 B"), (4096, "4 KiB"))
BASENAME = "primary-loop-savings"
INK = "#20262d"
PAIR = {"color": INK, "marker": "o", "markersize": 4.5, "linestyle": "none"}
MEDIAN = {"color": INK, "linestyle": "--", "linewidth": 1.1}
UNAVAILABLE = {"color": "#51575e", "marker": "x", "markersize": 5, "linestyle": "none"}


def read_object(path):
    if not path.is_file():
        raise ValueError(f"expected a JSON file at {path}")
    data = path.read_bytes()
    value = json.loads(data, object_pairs_hook=_unique_object,
                       parse_constant=_reject_constant)
    if not isinstance(value, dict):
        raise ValueError(f"expected a JSON object in {path}")
    return value, sha256(data).hexdigest()


def load_analysis(release_path, analysis):
    for directory in (analysis, analysis / "lock", analysis / "results"):
        if not directory.is_dir():
            raise ValueError(f"expected an analysis directory at {directory}")

    release, release_sha = read_object(release_path)
    scores, scores_sha = read_object(analysis / "lock/primary-scores.json")
    lock, lock_sha = read_object(analysis / "lock/scores-lock.json")
    primary, _ = read_object(analysis / "results/primary.json")
    if lock.get("release_sha256") != release_sha:
        raise ValueError("scores-lock.json does not bind the supplied release bytes")
    if lock.get("scores_sha256") != scores_sha:
        raise ValueError("scores-lock.json does not bind the primary-scores.json bytes")
    if (primary.get("release_sha256") != release_sha
            or primary.get("scores_lock_sha256") != lock_sha):
        raise ValueError("primary.json does not bind the supplied release and score lock")

    assignments = release.get("assignments")
    if not isinstance(assignments, dict) or "held" not in assignments:
        raise ValueError("release must contain assignments.held")
    held = assignments["held"]
    calculated = evaluate(held, scores)
    published = primary.get("by_payload")
    # Compare all fields, keeping JSON booleans distinct from numeric values.
    if freeze_echo.encoding(published) != freeze_echo.encoding(calculated):
        raise ValueError("primary.json by_payload differs from the locked evaluation")

    offers = {row["size"]: row["rate"] for row in held if row["load"] == "near"}
    return published, offers


def draw_panel(ax, title, offer, result):
    offered = f"{offer:,} echoes/s offered" if offer is not None else "Near offer unavailable"
    status = f'{result["complete_blocks"]}/{len(BLOCKS)} complete'
    test = f'Two-sided Holm p = {result["holm_p"]}' if result["tested"] else "Test unavailable"
    ax.set_title(f"{title}  ·  {offered}", loc="left", pad=24, fontweight="bold")
    ax.text(0, 1.06, status, transform=ax.transAxes, fontsize=8)
    ax.text(1, 1.06, test, transform=ax.transAxes, fontsize=8, ha="right")

    pairs = list(zip(result["block_numbers"], result["differences_ns"]))
    available = [(block, difference) for block, difference in pairs if difference is not None]
    unavailable = [block for block, difference in pairs if difference is None]
    if available:
        blocks, differences = zip(*available)
        ax.axhline(0, color="#81878d", linewidth=0.9, zorder=1.8)
        ax.axhline(result["median_ns"], **MEDIAN)
        ax.plot(blocks, differences, **PAIR)
        # Vertical labels fit within each block's column at print size.
        for block, difference in available:
            ax.annotate(f"{difference:.6g}", (block, difference), xytext=(7, 0),
                        textcoords="offset points", rotation=90, ha="center", va="center",
                        fontsize=8, color=INK,
                        bbox={"facecolor": "white", "edgecolor": "none", "pad": 0.2})
    if unavailable:
        # Use an axis-relative gutter so these marks have no value on the CPU scale.
        ax.plot(unavailable, [-0.085] * len(unavailable), transform=ax.get_xaxis_transform(),
                clip_on=False, **UNAVAILABLE)

    ax.set_xlim(0.5, len(BLOCKS) + 0.5)
    ax.margins(y=0.5)
    ax.set_xticks(BLOCKS)
    ax.tick_params(axis="x", length=0, pad=15)
    ax.tick_params(axis="y", length=3)
    ax.set_axisbelow(True)
    ax.grid(axis="y", color="#e0e2e4", linewidth=0.55)


def render(results, offers):
    with matplotlib.rc_context():
        matplotlib.rcdefaults()
        matplotlib.rcParams.update({
            "font.family": "DejaVu Sans",
            "font.size": 9,
            "axes.titlesize": 10,
            "axes.spines.top": False,
            "axes.spines.right": False,
            "pdf.fonttype": 42,
            "svg.fonttype": "none",
            "svg.hashsalt": BASENAME,
        })
        fig = Figure(figsize=(6.7, 3.1))
        FigureCanvasAgg(fig)
        axes = fig.subplots(ncols=2, sharey=True)
        fig.subplots_adjust(left=0.135, right=0.98, wspace=0.16, top=0.71, bottom=0.27)
        fig.text(0.135, 0.94, "Near load · Arrivals across 32 sockets",
                 fontsize=11, fontweight="bold")
        fig.text(0.98, 0.94, "Positive values favor native", ha="right")
        fig.supylabel("Direct − native event-loop CPU\n(ns per verified echo)", x=0.025, fontsize=10)
        fig.supxlabel("Paired block", x=0.558, y=0.11, fontsize=10)

        for ax, (size, title) in zip(axes, PAYLOADS):
            draw_panel(ax, title, offers.get(size), results[str(size)])

        counts = [result["complete_blocks"] for result in results.values()]
        handles = []
        if any(counts):
            handles.extend([Line2D([], [], label="Paired difference", **PAIR),
                            Line2D([], [], label="Median of available pairs", **MEDIAN)])
        else:
            axes[0].set_yticks([])
        if min(counts) < len(BLOCKS):
            handles.append(Line2D([], [], label="Unavailable pair", **UNAVAILABLE))
        fig.legend(handles=handles, loc="lower center", bbox_to_anchor=(0.558, 0.005),
                   ncols=len(handles), frameon=False)

        plots = {}
        for extension, dates in (("pdf", {"CreationDate": None, "ModDate": None}),
                                 ("svg", {"Date": None})):
            stream = BytesIO()
            fig.savefig(stream, format=extension, metadata={"Title": "Primary loop savings", **dates})
            plots[f"{BASENAME}.{extension}"] = stream.getvalue()
        return plots


def write_plots(output, release_path, analysis, plots):
    destination = output.resolve()
    release_dirs = (release_path.parent.resolve(), release_path.resolve().parent)
    if destination in release_dirs:
        raise ValueError("choose an output directory distinct from the directory holding the release")
    protected = ((analysis / "lock").resolve(), (analysis / "results").resolve())
    if destination == analysis.resolve() or any(destination.is_relative_to(p) for p in protected):
        raise ValueError("choose an output directory distinct from the analysis root and outside lock and results")
    if output.is_symlink() or (output.exists() and not output.is_dir()):
        raise ValueError(f"expected an ordinary output directory at {output}")

    pending = {}
    for name, data in plots.items():
        path = destination / name
        if path.is_symlink():
            raise ValueError(f"output path is a symlink: {path}")
        if path.exists():
            if not path.is_file() or path.read_bytes() != data:
                raise ValueError(f"refusing to replace existing plot at {path}")
        else:
            pending[path] = data

    destination.mkdir(parents=True, exist_ok=True)
    for path, data in pending.items():
        stream = path.open("xb")
        try:
            with stream:
                stream.write(data)
        except (OSError, KeyboardInterrupt):
            path.unlink()
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release", type=Path, metavar="RELEASE.json")
    parser.add_argument("analysis", type=Path, metavar="ANALYSIS_DIR")
    parser.add_argument("output", type=Path, metavar="OUTPUT_DIR")
    args = parser.parse_args()
    try:
        results, offers = load_analysis(args.release, args.analysis)
        write_plots(args.output, args.release, args.analysis, render(results, offers))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
