"""Plot fresh direct endpoints and independent Linux references from finalized rows."""
import argparse
import csv
import json
import math
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D

DATA = Path(__file__).resolve().parents[1]
COLORS = {"direct": "#1b5989", "linux": "#b44d27"}
MARKERS = {"direct": "o", "linux": "^"}
ADMITTED = ("sustained", "adverse", "intermediate")
SIXTEEN_RATES = {
    "direct": (1200000, 1280000, 1504000, 1600000),
    "linux": (1500000, 1600000, 1880000, 2000000),
}
SCORE_FIELDS = ("rate_lo", "rate_hi", "achieved_per_s", "intended_p99_us")
LEDGER_HEADER = ("case", "bytes", "mode", "offered_per_s", "credit", "verdict",
                 *SCORE_FIELDS)


def read_sixteen_ledger(ledger):
    assignments = {
        f"sat2-last16-{mode}-s64-r{rate}-b{block}": (mode, str(rate))
        for mode, rates in SIXTEEN_RATES.items()
        for rate in rates
        for block in range(1, 4)
    }
    rows = {}
    with ledger.open(newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        header = reader.fieldnames or []
        if len(set(header)) != len(header) or not set(LEDGER_HEADER).issubset(header):
            raise ValueError("unexpected sixteen-credit ledger header")
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f"malformed sixteen-credit row at line {reader.line_num}")
            case = row["case"]
            if case not in assignments:
                raise ValueError(f"unexpected sixteen-credit case {case!r}")
            if case in rows:
                raise ValueError(f"duplicate sixteen-credit case {case!r}")
            if ((row["mode"], row["offered_per_s"]) != assignments[case]
                    or row["bytes"] != "64" or row["credit"] != "16"):
                raise ValueError(f"unexpected sixteen-credit assignment for {case}")
            if row["verdict"] not in ADMITTED:
                raise ValueError(f"unexpected sixteen-credit verdict for {case}")
            treatment = dict(linux_reference="stock" if row["mode"] == "linux" else "",
                             kind="sixteen-credit-confirmation", queue_policy="napi",
                             queue_mib="16", max_rows="6000000", rx_depth="1024",
                             max_khz="3000000")
            if any(field in row and row[field] != value for field, value in treatment.items()):
                raise ValueError(f"sixteen-credit treatment differs for {case!r}")
            try:
                lower, upper, achieved, p99 = (float(row[key]) for key in SCORE_FIELDS)
            except ValueError as error:
                raise ValueError(f"invalid sixteen-credit scores for {case}") from error
            if (not all(map(math.isfinite, (lower, upper, achieved, p99)))
                    or not 0 <= lower <= upper or achieved < 0 or p99 / 1000 <= 0):
                raise ValueError(f"invalid sixteen-credit scores for {case}")
            rows[case] = row
    missing = assignments.keys() - rows.keys()
    if missing:
        raise ValueError("missing sixteen-credit cases: " + ", ".join(sorted(missing)))
    return [rows[case] for case in assignments]


def make_figure(ledger, sixteen_ledger=None):
    rows = {}
    duplicates = set()
    with ledger.open(newline="") as stream:
        for row in csv.DictReader(stream):
            case = row["case"]
            if sixteen_ledger is not None and case in rows:
                duplicates.add(case)
            rows[case] = row
    by_size = {64: [], 4096: []}
    for name in ("h4q256", "h64wide", "h64fine"):
        plan = json.loads((DATA / "confirmations" / (name + ".json")).read_bytes())
        for mode, cases in plan["assignments"].items():
            for case in cases:
                if sixteen_ledger is not None:
                    if case in duplicates:
                        raise ValueError(f"duplicate eight-credit case {case!r}")
                    if case not in rows:
                        raise ValueError(f"missing eight-credit case {case!r}")
                r = rows[case]
                if sixteen_ledger is not None and r.get("credit") != "8":
                    raise ValueError(f"expected eight credits for original case {case!r}")
                if sixteen_ledger is not None:
                    assigned = json.loads((DATA / "assignments" / (case + ".json")).read_bytes())
                    if "linux_reference" in r and r["linux_reference"] != ("stock" if mode == "linux" else ""):
                        raise ValueError(f"eight-credit responder differs for {case!r}")
                    if (assigned["case"], assigned["mode"], assigned["size"], assigned["flight_window"],
                            str(assigned["rate"])) != (case, mode, plan["size"], 8, r["offered_per_s"]):
                        raise ValueError(f"eight-credit assignment differs for {case!r}")
                if r["mode"] != mode or int(r["bytes"]) != plan["size"]:
                    raise ValueError("unexpected endpoint membership " + case)
                if r["verdict"] == "unstarted":
                    continue
                by_size[plan["size"]].append(r)
    credit_label = " · 8 credits" if sixteen_ledger is not None else ""
    treatments = [
        ("64 B" + credit_label, by_size[64], (1.22, 2.06)),
        ("4 KiB" + credit_label, by_size[4096], (.365, .545)),
    ]
    height = 4.35
    if sixteen_ledger is not None:
        treatments.append(("64 B · 16 credits", read_sixteen_ledger(sixteen_ledger),
                           (1.16, 2.06)))
        height = 6.25
    figure, axes = plt.subplots(len(treatments), 2, figsize=(7.05, height),
                                layout="constrained")
    for (label, observations, (lo, hi)), ax in zip(treatments, axes):
        for row in observations:
            if not row["achieved_per_s"]:
                continue
            mode = row["mode"]
            rate = float(row["offered_per_s"]) / 1e6
            eligible = row["verdict"] in ADMITTED
            style = dict(marker=MARKERS[mode], ms=5.8, linestyle="none", alpha=.82,
                         markeredgewidth=.9, markeredgecolor=COLORS[mode],
                         markerfacecolor=COLORS[mode] if eligible else "none")
            lower, upper = [float(row[key]) / 1e6 for key in ("rate_lo", "rate_hi")]
            ax[0].vlines(rate, lower, upper, color=COLORS[mode], linewidth=.9)
            ax[0].plot(rate, (lower + upper) / 2, **style)
            ax[1].plot(rate, float(row["intended_p99_us"]) / 1000, **style)
        ax[0].plot([lo, hi], [lo, hi], color=".55", lw=.8, linestyle="--", zorder=0)
        for panel in ax:
            panel.set_xlim(lo, hi)
            panel.grid(axis="y", lw=.4, color=".86")
            panel.spines[["top", "right"]].set_visible(False)
            panel.tick_params(labelsize=8)
        ax[0].set_ylabel(label + "\nThroughput (M/s)", fontsize=8.5)
        ax[1].set_ylabel("Intended p99 (ms)", fontsize=8.5)
        ax[1].set_yscale("log")
    if sixteen_ledger is not None:
        for panel in axes[-1]:
            panel.set_xticks([1.2, 1.4, 1.6, 1.8, 2.0])
    for a in axes[-1]:
        a.set_xlabel("Offered echoes (millions/s)", fontsize=9)
    axes[0, 0].legend(handles=[
        Line2D([], [], marker=MARKERS[k], ls="none", color=COLORS[k], label=l, ms=5)
        for k, l in (("direct", "Junction epoll"), ("linux", "Linux reserve"))
    ] + [Line2D([], [], marker="o", ls="none", mfc="white", mec=".4", ms=5,
                label="Admission failed")], fontsize=8 if sixteen_ledger is not None else 7,
        frameon=False, loc="upper left")
    return figure


def render(ledger, destination, sixteen_ledger=None):
    figure = make_figure(ledger, sixteen_ledger)
    try:
        figure.savefig(destination, metadata={"CreationDate": None, "ModDate": None})
    finally:
        plt.close(figure)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--sixteen-ledger", type=Path,
                        help="separate ledger of the 64 B, sixteen-credit confirmation")
    args = parser.parse_args()
    render(args.ledger, args.output, args.sixteen_ledger)
