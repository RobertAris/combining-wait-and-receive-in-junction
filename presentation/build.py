#!/usr/bin/env python3
"""Build the five-slide PDF with python3 presentation/build.py [output.pdf]."""

import argparse
from pathlib import Path

from matplotlib import rc_context
from matplotlib.backends.backend_pdf import PdfPages
from matplotlib.figure import Figure


INK = "#191919"
SECONDARY = "#474747"
BLUE = "#244d71"
GRAY = "#b0b6bc"
LEFT = 0.065


def text(fig, x, y, words, size=26, *, color=INK, family="DejaVu Sans",
         weight="normal", style="normal"):
    fig.text(x, y, words, ha="left", va="top", fontsize=size, color=color,
             fontfamily=family, fontweight=weight, fontstyle=style, linespacing=1.30)


def page(title):
    fig = Figure(figsize=(16, 9), facecolor="white")
    text(fig, LEFT, 0.91, title, 41, family="DejaVu Serif")
    return fig


def introduction():
    fig = page("Junction and Caladan")
    text(fig, LEFT, 0.76, "Robert Jahnke  ·  CIS 7000", 18, color=SECONDARY)
    text(fig, LEFT, 0.61, "Junction", 27, weight="bold")
    text(fig, LEFT, 0.53, "A library operating system that runs Linux programs such as Memcached.\n"
         "It handles system calls in the application’s own address space.")
    text(fig, LEFT, 0.34, "Caladan", 27, weight="bold")
    text(fig, LEFT, 0.26, "The runtime underneath Junction. It assigns CPU cores to applications\n"
         "and polls the network for incoming packets.")
    return fig


def wait_receive():
    fig = page("How does wait_recv work?")
    text(fig, LEFT, 0.77, "Suppose two clients, A and B, have sent data to a server.")
    text(fig, LEFT, 0.60, "Today’s event loop", 25, weight="bold")
    text(fig, LEFT, 0.50, "epoll_wait()   →   A, B\nrecv(A)\nrecv(B)",
         23, family="DejaVu Sans Mono")
    text(fig, 0.52, 0.60, "With wait_recv", 25, weight="bold")
    text(fig, 0.52, 0.50, "wait_recv()", 23, family="DejaVu Sans Mono", color=BLUE)
    text(fig, 0.52, 0.42, "One call waits for data and copies\n"
         "A’s and B’s bytes into their buffers.", 23)
    text(fig, LEFT, 0.20, "A busy server can read from up to eight ready connections per call,\n"
         "saving a separate receive call for each one.", 25)
    return fig


def receive_results():
    fig = page("What did wait_recv save?")
    text(fig, LEFT, 0.74, "TCP echo", 26, weight="bold")
    text(fig, LEFT, 0.66, "Event-loop CPU per request fell 1.5–5.7% across 36 workloads.\n"
         "Only five also used less runtime CPU with equal or lower p99 latency.", 25)
    text(fig, LEFT, 0.46, "Memcached", 26, weight="bold")
    text(fig, LEFT, 0.38, "At 200,000 offered operations/s, 39% of sampled waits read from\n"
         "multiple connections. In separate runs, CPU use and p99 barely changed.", 25)
    text(fig, LEFT, 0.16, "Batching worked. A gain in peak server throughput is still unproven.",
         25, color=BLUE)
    return fig


def placement():
    fig = page("Can we put an idle core to work?")
    text(fig, LEFT, 0.76, "We ran unmodified Memcached and a compressor on three server cores.\n"
         "The core reserved for control was over 99.9% idle during quiet periods.", 25)
    cols = (LEFT, 0.25, 0.60)
    for x, words in zip(cols, ("Core", "Stock Junction", "Our change")):
        text(fig, x, 0.55, words, 24, weight="bold")
    for y, cells in zip((0.46, 0.37, 0.28), (
        ("2", "Control helpers", "Available to either job"),
        ("3", "Network poller", "Poller + control helpers"),
        ("4", "Cache and compressor", "Available to either job"),
    )):
        for x, words in zip(cols, cells):
            text(fig, x, y, words, 24)
    text(fig, LEFT, 0.13, "Moving the helpers lets the cache and compressor run on separate cores.", 24)
    return fig


def placement_results():
    fig = page("The compressor finished 18% more work")
    text(fig, LEFT, 0.77, "Same three cores, one hardware thread per core, ten paired runs.", 25)
    # Mean verified throughput in MiB/s, rounded from the ten held pairs.
    ax = fig.add_axes([0.35, 0.44, 0.56, 0.24])
    ax.set(xlim=(0, 235), ylim=(-0.55, 1.55))
    ax.set_axis_off()
    for y, label, rate, color in ((1, "Stock Junction", 166.3, GRAY),
                                  (0, "Shared control", 196.9, BLUE)):
        ax.barh(y, rate, height=0.37, color=color)
        ax.annotate(label, (0, y), xytext=(-14, 0), textcoords="offset points",
                    ha="right", va="center", fontsize=23, color=INK)
        ax.annotate(f"{rate:.1f} MiB/s", (rate, y), xytext=(8, 0),
                    textcoords="offset points", ha="left", va="center", fontsize=22, color=INK)
    text(fig, LEFT, 0.37, "Memcached served 4,000 GETs/s and met its 200 µs p99 target\n"
         "in every pair, including while the compressor was running.", 25)
    text(fig, LEFT, 0.17, "Use shared control when both jobs must run inside Junction. If the worker\n"
         "can run on Linux or use a sibling hardware thread, stock did as well or better.", 23)
    return fig


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, nargs="?",
                        default=Path(__file__).with_name("junction.pdf"))
    output = parser.parse_args().output
    metadata = {"Title": "Two experiments in Junction", "Author": "Robert Jahnke",
                "CreationDate": None, "ModDate": None}
    with rc_context({"pdf.fonttype": 42, "savefig.bbox": None}), PdfPages(output, metadata=metadata) as pdf:
        for make_slide in (introduction, wait_receive, receive_results, placement, placement_results):
            pdf.savefig(make_slide())


if __name__ == "__main__":
    main()
