#!/usr/bin/env python3
"""Build the five-slide Junction talk with Python 3 and Matplotlib.

Run `python3 presentation/build.py [output.pdf]`. The default PDF is written
beside this script. All artwork is drawn in the PDF as text and vector paths.
"""

import argparse
from pathlib import Path

from matplotlib import rc_context
from matplotlib.backends.backend_pdf import PdfPages
from matplotlib.figure import Figure
from matplotlib.patches import Circle, FancyArrowPatch, FancyBboxPatch, Rectangle


WIDTH, HEIGHT = 16, 9
LEFT, RIGHT = 0.85, 15.15
PAPER = "#F7F7F2"
WHITE = "#FFFFFF"
INK = "#132630"
MUTED = "#45606A"
RULE = "#CDD9D7"
EMPTY = "#DEE7E5"
TEAL = "#08746A"
TEAL_WASH = "#DEF2EB"
MINT = "#8FE0C8"
NAVY = "#11272F"
PANEL = "#1A3540"
LIGHT_RULE = "#42616B"
PALE = "#B8CED2"
AMBER = "#9C460D"
SAND = "#F9E6D3"


def slide(background=PAPER):
    figure = Figure(figsize=(WIDTH, HEIGHT), facecolor=background)
    ax = figure.add_axes((0, 0, 1, 1))
    ax.set(xlim=(0, WIDTH), ylim=(0, HEIGHT))
    ax.set_axis_off()
    return figure, ax


def label(ax, x, y, value, size, *, color=INK, bold=False, align="left",
          valign="top", mono=False):
    ax.text(
        x, y, value, fontsize=size, color=color, ha=align, va=valign,
        weight="bold" if bold else "normal", linespacing=1.17,
        family="DejaVu Sans Mono" if mono else "DejaVu Sans", zorder=5,
    )


def box(ax, x, y, width, height, fill, *, edge="none", radius=0.0):
    if radius:
        patch = FancyBboxPatch(
            (x, y), width, height, boxstyle=f"round,pad=0,rounding_size={radius}",
            facecolor=fill, edgecolor=edge, linewidth=1,
        )
    else:
        patch = Rectangle(
            (x, y), width, height, facecolor=fill, edgecolor=edge, linewidth=1,
        )
    ax.add_patch(patch)


def line(ax, x0, y0, x1, y1, color=RULE, width=1.0):
    ax.plot((x0, x1), (y0, y1), color=color, linewidth=width,
            solid_capstyle="round", zorder=2)


def centered_box(ax, x, y, width, height, value, fill, color, size, *, mono=False):
    box(ax, x, y, width, height, fill, radius=0.08)
    label(ax, x + width / 2, y + height / 2, value, size, color=color,
          bold=True, align="center", valign="center", mono=mono)


def heading(ax, section, title, subtitle=None, *, dark=False):
    label(ax, LEFT, 8.42, section, 17, color=MINT if dark else TEAL, bold=True)
    label(ax, LEFT, 7.84, title, 48, color=WHITE if dark else INK, bold=True)
    if subtitle:
        label(ax, LEFT, 6.83, subtitle, 21, color=PALE if dark else MUTED)


def introduction():
    """0:00–0:55. Introduce a receive-path change and a placement change."""
    figure, ax = slide(NAVY)
    label(ax, LEFT, 8.42, "JUNCTION", 18, color=MINT, bold=True)
    label(ax, LEFT, 7.83, "Where can Junction save CPU\nand protect tail latency?",
          58, color=WHITE, bold=True)

    card_y, card_width, card_height = 1.20, 6.90, 3.92
    receive_x, placement_x = LEFT, RIGHT - card_width
    for x in (receive_x, placement_x):
        box(ax, x, card_y, card_width, card_height, PANEL, radius=0.14)

    label(ax, receive_x + 0.37, 4.75, "Receive path", 17, color=MINT, bold=True)
    label(ax, receive_x + 0.37, 4.21, "Combine wait and receive", 27,
          color=WHITE, bold=True)
    label(ax, receive_x + 0.37, 3.62, "TCP echo and high-rate Memcached", 19,
          color=PALE)

    # Three ready socket branches lead to one call that returns copied data.
    socket_x, merge_x, diagram_y = receive_x + 0.74, receive_x + 1.43, 2.00
    for y in (diagram_y - 0.33, diagram_y, diagram_y + 0.33):
        line(ax, socket_x, y, merge_x, y, MINT, 1.6)
        ax.add_patch(Circle((socket_x, y), 0.064, facecolor=MINT,
                            edgecolor="none", zorder=3))
    line(ax, merge_x, diagram_y - 0.33, merge_x, diagram_y + 0.33, MINT, 1.6)
    line(ax, merge_x, diagram_y, receive_x + 1.83, diagram_y, MINT, 1.6)
    centered_box(ax, receive_x + 1.83, diagram_y - 0.33, 2.24, 0.66,
                 "wait_recv", MINT, NAVY, 19, mono=True)
    ax.add_patch(FancyArrowPatch(
        (receive_x + 4.14, diagram_y), (receive_x + 4.76, diagram_y),
        arrowstyle="-|>", mutation_scale=14, color=MINT, linewidth=1.6,
    ))
    label(ax, receive_x + 4.91, diagram_y, "Copied data", 17,
          color=WHITE, valign="center")

    label(ax, placement_x + 0.37, 4.75, "CPU placement", 17, color=MINT, bold=True)
    label(ax, placement_x + 0.37, 4.21, "Move control onto the poller", 27,
          color=WHITE, bold=True)
    label(ax, placement_x + 0.37, 3.62, "Memcached and a guest compressor", 19,
          color=PALE)
    for x, value, fill in (
        (placement_x + 0.37, "Poller + control", MINT),
        (placement_x + 2.49, "Memcached", TEAL_WASH),
        (placement_x + 4.61, "Compressor", SAND),
    ):
        centered_box(ax, x, diagram_y - 0.33, 1.94, 0.66, value, fill, NAVY, 15)

    label(ax, LEFT, 0.72, "Robert Jahnke  ·  CIS 7000", 17, color=PALE)
    return figure


def echo():
    """0:55–2:20. Compare the local CPU win with the joint runtime outcome."""
    # README.md and handoff/results.md, R021, give the 540-trial paired sweep.
    figure, ax = slide()
    heading(ax, "RECEIVE PATH  /  TCP ECHO", "Native receive cut event-loop CPU",
            "Native wait_recv vs direct epoll  ·  540 runs across 36 workloads")

    summaries = (
        (5.78, 36, "Lower median event-loop CPU"),
        (3.26, 5, "Lower median whole-runtime CPU\nand equal or lower intended-arrival p99"),
    )
    cell_step = (RIGHT - LEFT) / 36
    for y, count, metric in summaries:
        label(ax, LEFT, y, f"{count}/36", 53, color=TEAL, bold=True)
        label(ax, LEFT + 3.13, y - 0.10, metric, 23, bold=True)
        for i in range(36):
            box(ax, LEFT + i * cell_step, y - 1.42, 0.313, 0.36,
                TEAL if i < count else EMPTY, radius=0.035)

    line(ax, LEFT, 3.91, RIGHT, 3.91)
    box(ax, LEFT, 0.78, 0.20, 0.20, TEAL, radius=0.025)
    label(ax, LEFT + 0.34, 0.88, "One filled square per workload meeting the row’s criterion",
          16, color=MUTED, valign="center")
    label(ax, RIGHT, 0.88, "I/O kernel CPU counted separately", 16,
          color=MUTED, align="right", valign="center")
    return figure


def cache_batching():
    """2:20–3:45. Show observed batching, then discuss the held comparisons."""
    # report/dec03/cache-result-slides.tex, distinct capture and held-run frames.
    figure, ax = slide()
    heading(ax, "RECEIVE PATH  /  HIGH-RATE MEMCACHED",
            "Memcached batched across sockets",
            "1,200 persistent TCP connections  ·  Poisson arrivals  ·  99.8% GETs")

    label(ax, LEFT, 5.87, "Retained positive waits spanning multiple sockets",
          20, bold=True)
    rates = ("70.7k", "77.1k", "100k", "200k")
    shares = (22.2, 23.2, 27.8, 38.8)
    base, scale = 1.65, 0.078
    for tick in (20, 40):
        y = base + tick * scale
        line(ax, LEFT, y, 9.52, y)
    line(ax, LEFT, base, 9.52, base, MUTED)
    for i, (rate, share) in enumerate(zip(rates, shares)):
        x = 1.96 + 2.12 * i
        height = share * scale
        box(ax, x - 0.62, base, 1.24, height, TEAL if i == 3 else "#62B3A4")
        label(ax, x, base + height + 0.15, f"{share:.1f}%", 23,
              color=TEAL, bold=True, align="center", valign="bottom")
        label(ax, x, 1.42, rate, 19, bold=True, align="center")
    label(ax, 5.19, 0.78, "Offered operations/s", 17, color=MUTED, align="center")

    panel_x = 10.04
    box(ax, panel_x, 0.80, RIGHT - panel_x, 5.09, TEAL_WASH, radius=0.14)
    label(ax, panel_x + 0.35, 5.52, "Separate held runs", 18, color=TEAL, bold=True)
    label(ax, panel_x + 0.35, 4.99, "70.7–77.1k ops/s", 30, bold=True)
    label(ax, panel_x + 0.35, 4.27,
          "Native and Libevent had\nsimilar foreground CPU\nand p99.", 22)
    line(ax, panel_x + 0.35, 2.91, RIGHT - 0.35, 2.91, "#9FC8BC")
    label(ax, panel_x + 0.35, 2.61,
          "Client pacing prevented\na maximum-rate\ncomparison.", 22, color=TEAL, bold=True)
    return figure


def cpu_row(ax, y, assignments):
    """Draw three threads, each with one or two occupants."""
    for i, roles in enumerate(assignments):
        x = LEFT + i * 2.76
        box(ax, x, y, 2.58, 1.21, WHITE, edge=RULE, radius=0.10)
        for j, (name, fill, color) in enumerate(roles):
            bottom = y + (0.39 if len(roles) == 1 else 0.65 - 0.50 * j)
            centered_box(ax, x + 0.13, bottom, 2.32, 0.42, name, fill, color, 16)


def placement():
    """3:45–5:30. Explain the mechanism and the quiet, fixed-budget result."""
    # report/dec03/placement-result-slides.tex and operator-decision.md.
    figure, ax = slide()
    heading(ax, "CPU PLACEMENT  /  TWO JUNCTION GUESTS",
            "Shared control boosted compression",
            "3 physical cores  ·  exactly 3 hardware threads  ·  unmodified Memcached at 4,000 GET/s")

    control = ("Control helpers", EMPTY, INK)
    poller = ("Poller", NAVY, WHITE)
    memcached = ("Memcached", TEAL_WASH, TEAL)
    compressor = ("Compressor", SAND, AMBER)
    label(ax, LEFT, 5.85, "Stock IAS", 23, bold=True)
    label(ax, LEFT + 8.10, 5.78, "One thread per box", 16,
          color=MUTED, align="right")
    cpu_row(ax, 4.16, ((control,), (poller,), (memcached, compressor)))
    label(ax, LEFT, 3.60, "Shared control", 23, color=TEAL, bold=True)
    cpu_row(ax, 1.92, ((compressor,), (poller, control), (memcached,)))

    result_x = 9.47
    box(ax, result_x, 1.92, RIGHT - result_x, 4.00, NAVY, radius=0.14)
    label(ax, result_x + 0.36, 5.61, "+15.6 pp", 51, color=MINT, bold=True)
    label(ax, result_x + 0.36, 4.62, "of stock dedicated compressor throughput",
          16, color=WHITE)
    label(ax, result_x + 0.36, 4.18, "Paired 95% CI  +14.9 to +16.7 pp",
          17, color=PALE)
    line(ax, result_x + 0.36, 3.60, RIGHT - 0.36, 3.60, LIGHT_RULE)
    label(ax, result_x + 0.36, 3.35, "166.3 → 196.9 MiB/s", 26,
          color=WHITE, bold=True)
    label(ax, result_x + 0.36, 2.71, "Mean verified compression throughput",
          16, color=PALE)

    line(ax, LEFT, 1.50, RIGHT, 1.50)
    label(ax, LEFT, 1.16, "10/10 fresh quiet pairs", 23, color=TEAL, bold=True)
    label(ax, 5.28, 1.13, "met the 200 µs whole-burst GET p99 limit  ·  zero errors or timeouts",
          20, color=INK)
    return figure


def operator_choices():
    """5:30–7:00. Close with the deployment choices and the scope of the data."""
    # report/dec03/operator-decision.md, matched comparison rows.
    figure, ax = slide(NAVY)
    heading(ax, "DEPLOYMENT DECISION", "Keep stock when the budget allows it",
            "All comparisons used the same three physical cores", dark=True)

    options = (
        (
            "Host compression allowed", "",
            "Keep stock IAS. Run compression\nat Linux idle priority on the control CPU.",
            "+17.8 MiB/s", "vs patched guest · 5 pairs",
        ),
        (
            "Fourth thread allowed", "Compressor stays in Junction",
            "Keep stock IAS and add the\ncontrol core’s SMT sibling.",
            "101.2%", "of patched throughput · 5 pairs",
        ),
        (
            "Exactly three threads", "Both jobs in Junction · quiet control",
            "Opt in to shared control.",
            "+15.6 pp", "of dedicated throughput · 10 pairs",
        ),
    )
    for i, (condition, qualifier, action, value, comparison) in enumerate(options):
        y = 5.97 - 1.72 * i
        line(ax, LEFT, y, RIGHT, y, LIGHT_RULE)
        label(ax, LEFT, y - 0.33, condition, 22, color=WHITE, bold=True)
        if qualifier:
            label(ax, LEFT, y - 0.90, qualifier, 17, color=PALE)
        label(ax, 5.80, y - 0.36, action, 19, color=WHITE)
        label(ax, 11.60, y - 0.22, value, 31, color=MINT, bold=True)
        label(ax, 11.60, y - 0.93, comparison, 15, color=PALE)

    label(ax, LEFT, 0.52, "Measured on a single host pair", 16, color=PALE)
    return figure


def main():
    parser = argparse.ArgumentParser(description="Build the five-slide Junction talk.")
    parser.add_argument("output", nargs="?", type=Path,
                        default=Path(__file__).with_name("junction.pdf"),
                        help="output PDF path (default: junction.pdf beside this script)")
    args = parser.parse_args()
    metadata = {
        "Title": "Where can Junction save CPU and protect tail latency?",
        "Author": "Robert Jahnke",
        "Subject": "Junction receive-path and CPU-placement studies",
        "Creator": "presentation/build.py",
        "Producer": "Matplotlib PDF backend",
        "CreationDate": None,
        "ModDate": None,
    }
    settings = {
        "pdf.fonttype": 42,
        "pdf.use14corefonts": False,
        "savefig.bbox": None,
        "text.usetex": False,
    }
    with rc_context(settings), PdfPages(args.output, metadata=metadata) as pdf:
        for make_slide in (introduction, echo, cache_batching, placement, operator_choices):
            pdf.savefig(make_slide(), bbox_inches=None)


if __name__ == "__main__":
    main()
