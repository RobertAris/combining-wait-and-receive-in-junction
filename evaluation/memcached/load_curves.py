"""Summarize and plot load curves from normalized Memcached trial rows."""

import argparse
import csv
import math
from collections import defaultdict
from pathlib import Path
from statistics import median


LATENCY_METRICS = ("p50_us", "p99_us")
METRICS = ("goodput_ops_s", "worker_pct", "poller_pct", *LATENCY_METRICS)
FIELDS = ("block", "arm", "offered_ops_s", *METRICS, "censored")
OUTPUT_FORMATS = {".svg", ".pdf", ".png"}


def _number(row, field, where, *, blank_ok=False, positive=False):
    raw = row[field].strip()
    if blank_ok and not raw:
        return None
    requirement = "positive" if positive else "nonnegative"
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{where}: {field} must be finite and {requirement}") from None
    if not math.isfinite(value) or value < 0 or (positive and value == 0):
        raise ValueError(f"{where}: {field} must be finite and {requirement}")
    return value


def _read_cells(path):
    cells = defaultdict(dict)
    with open(path, encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        try:
            header = reader.fieldnames or []
            missing = set(FIELDS).difference(header)
            if missing:
                raise ValueError(f"{path}: missing columns: {', '.join(sorted(missing))}")
            if len(header) != len(set(header)):
                raise ValueError(f"{path}: duplicate column names")
            for row in reader:
                where = f"{path}:{reader.line_num}"
                if None in row or any(value is None for value in row.values()):
                    raise ValueError(f"{where}: row does not match the CSV header")
                block, arm = row["block"].strip(), row["arm"].strip()
                if not block or not arm:
                    raise ValueError(f"{where}: block and arm must be nonempty")
                offer = _number(row, "offered_ops_s", where, positive=True)
                trials = cells[arm, offer]
                if block in trials:
                    raise ValueError(f"{where}: duplicate block {block!r} for {arm!r} at {offer:g} ops/s")
                censor = row["censored"].strip()
                if censor not in {"0", "1"}:
                    raise ValueError(f"{where}: censored must be 0 or 1")
                censored = censor == "1"
                metrics = {
                    field: _number(row, field, where, blank_ok=True,
                                   positive=field in LATENCY_METRICS)
                    for field in METRICS
                }
                if censored and all(metrics[field] is not None for field in LATENCY_METRICS):
                    raise ValueError(f"{where}: identify a censored rank with a blank latency")
                trials[block] = censored, metrics
        except csv.Error as exc:
            raise ValueError(f"{path}:{reader.line_num}: invalid CSV: {exc}") from exc
    return cells


def _stats(values):
    ordered = sorted(value for value in values if value is not None)
    count = len(ordered)
    if not count:
        return {"n": 0, "min": None, "median": None, "max": None}
    middle = count // 2
    median = ordered[middle]
    if count % 2 == 0:
        lower = ordered[middle - 1]
        total = lower + median
        # Keep the average finite even when the two finite values sum to infinity.
        median = total / 2 if math.isfinite(total) else lower / 2 + median / 2
    return {"n": count, "min": ordered[0], "median": median, "max": ordered[-1]}


def _summarize_cells(cells):
    summaries = []
    for (arm, offer), trials in sorted(cells.items()):
        row = {"arm": arm, "offered_ops_s": offer}
        for field in METRICS:
            values = [metrics[field] for _, metrics in trials.values()]
            row[field] = _stats(values)
            if field in LATENCY_METRICS:
                row[field]["median"] = _cohort_median(values)
        summaries.append(row)
    return summaries


def summarize(path):
    """Return per-arm, per-offer statistics across unique trial blocks."""
    return _summarize_cells(_read_cells(path))


def _plot_series(axis, offers, by_offer, field, marker, color, linestyle, markersize):
    observed = {offer: row[field] for offer, row in by_offer.items() if row[field]["n"]}
    if not observed:
        return
    # Draw the measured endpoints directly, including on the log scale.
    whisker_x, whisker_y = [], []
    for offer, point in observed.items():
        whisker_x.extend((offer, offer, math.nan))
        whisker_y.extend((point["min"], point["max"], math.nan))
    axis.plot(whisker_x, whisker_y, color=color, linewidth=1, marker="_",
              markersize=5, markeredgewidth=1)
    # Missing observations break the line at their offered loads.
    medians = [observed[offer]["median"] if offer in observed else math.nan for offer in offers]
    axis.plot(offers, medians, color=color, linestyle=linestyle, linewidth=1.4,
              marker=marker, markerfacecolor="none", markersize=markersize)


def _cohort_median(values):
    # A rank beyond the observed replies is unbounded under the cohort policy.
    result = median(math.inf if v is None else v for v in values)
    return result if math.isfinite(result) else None


def _coverage(cells, summaries):
    total = sum(len(trials) for trials in cells.values())
    censored = sum(censor for trials in cells.values() for censor, _ in trials.values())
    p50 = sum(row["p50_us"]["n"] for row in summaries)
    p99 = sum(row["p99_us"]["n"] for row in summaries)
    return (
        "Markers show the across-block median. Whiskers span finite blocks. Crosses mark an unresolved median.\n"
        f"Finite ranks across {total} trials: {p50} p50, {p99} p99. "
        f"{censored} trials have an unresolved latency rank."
    )


def render(path, out):
    """Render the four-panel figure to an SVG, PDF, or PNG file."""
    out = Path(out)
    if out.suffix.lower() not in OUTPUT_FORMATS:
        raise ValueError("output must have an .svg, .pdf, or .png extension")
    cells = _read_cells(path)
    summaries = _summarize_cells(cells)

    from matplotlib import colormaps, rc_context
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.lines import Line2D
    from matplotlib.ticker import MaxNLocator, StrMethodFormatter

    series = defaultdict(dict)
    for summary in summaries:
        arm, offer = summary["arm"], summary["offered_ops_s"]
        series[arm][offer] = summary
    offers = sorted({summary["offered_ops_s"] for summary in summaries})

    figure = Figure(figsize=(10, 7), layout="constrained")
    FigureCanvasAgg(figure)
    (goodput, worker), (poller, latency) = figure.subplots(2, 2, sharex=True)
    latency.set_yscale("log")
    panels = (
        (goodput, "In-window goodput", "Goodput (ops/s)", ("goodput_ops_s",)),
        (worker, "Memcached foreground CPU occupancy", "Occupancy (% of one core)", ("worker_pct",)),
        (poller, "Dedicated poller occupancy", "Occupancy (% of one core)", ("poller_pct",)),
        (latency, "Intended-arrival latency", "Latency (µs, log scale)", LATENCY_METRICS),
    )
    for axis, title, label, fields in panels:
        axis.set_title(title, loc="left", fontweight="semibold")
        axis.set_ylabel(label)
        axis.set_axisbelow(True)
        axis.grid(axis="y", color="0.9", linewidth=0.7)
        if not any(row[field]["n"] for row in summaries for field in fields):
            axis.text(0.5, 0.5, "No observations", transform=axis.transAxes,
                      ha="center", va="center", color="0.4")
    for axis in (poller, latency):
        axis.set_xlabel("Offered load (ops/s)")
    poller.xaxis.set_major_locator(MaxNLocator(nbins=5))
    poller.xaxis.set_major_formatter(StrMethodFormatter("{x:,.6g}"))
    goodput.yaxis.set_major_formatter(StrMethodFormatter("{x:,.6g}"))

    for cpu_axis in (worker, poller):
        cpu_axis.set_ylim(0, 106)
        cpu_axis.axhline(100, color="0.5", linestyle=":", linewidth=0.7)

    if offers:
        guide = dict(color="0.45", linestyle=":", linewidth=1, label="Goodput = offered load")
        if len(offers) == 1:
            goodput.axline((offers[0], offers[0]), slope=1, **guide)
        else:
            ends = (offers[0], offers[-1])
            goodput.plot(ends, ends, **guide)
        goodput.legend(loc="best", frameon=False, fontsize=9)

    quantiles = (("p50_us", "p50", "o"), ("p99_us", "p99", "^"))
    markers = {field: marker for field, _, marker in quantiles}
    arm_styles = (("-", 6), ("--", 4.5), ("-.", 7.5), (":", 3.5))
    colors = colormaps["tab10"].colors
    arm_handles = []
    arm_colors = {"ordinary":"#315574", "native":"#bf522e", "epoll":"#508265", "stock":"#72669b"}
    labels = {"ordinary":"Ordinary libevent", "native":"Native wait + receive", "epoll":"Staged epoll", "stock":"Stock runtime"}
    ordered = [name for name in arm_colors if name in series] + sorted(set(series).difference(arm_colors))
    for index, arm in enumerate(ordered):
        by_offer = series[arm]
        color = arm_colors.get(arm, colors[index % len(colors)])
        linestyle, markersize = arm_styles[index % len(arm_styles)]
        arm_handles.append(Line2D([], [], color=color, linewidth=2, linestyle=linestyle, label=labels.get(arm, arm)))
        for axis, _, _, fields in panels:
            for field in fields:
                _plot_series(axis, offers, by_offer, field, markers.get(field, "o"),
                             color, linestyle, markersize)

        unresolved = [rate for rate, entry in by_offer.items() if entry["p99_us"]["median"] is None]
        if unresolved:
            latency.scatter(unresolved, [0.99 - 0.035 * index] * len(unresolved),
                            transform=latency.get_xaxis_transform(), marker="x", s=23, color=color,
                            clip_on=False)

    if arm_handles:
        figure.legend(handles=arm_handles, loc="outside upper center",
                      ncols=min(len(arm_handles), 4), frameon=False)
    latency.legend(handles=[Line2D([], [], color="0.25", marker=marker,
                                   linestyle="none", markerfacecolor="none", label=label)
                            for _, label, marker in quantiles],
                   loc="best", frameon=False, fontsize=9)

    figure.supxlabel(_coverage(cells, summaries), fontsize=9, color="0.3")
    fmt = out.suffix[1:].lower()
    metadata = {"pdf": {"CreationDate": None, "ModDate": None}, "svg": {"Date": None}}.get(fmt, {})
    with rc_context({"svg.hashsalt": "junction-memcached-loads", "pdf.fonttype": 42}):
        figure.savefig(out, format=fmt, dpi=180, metadata=metadata)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", metavar="INPUT.csv", type=Path)
    parser.add_argument("output", metavar="OUTPUT.{svg,pdf,png}", type=Path)
    args = parser.parse_args()
    try:
        render(args.input, args.output)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
