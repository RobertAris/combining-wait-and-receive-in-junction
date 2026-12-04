#!/usr/bin/env python3
"""Build the five-slide PDF with python3 presentation/build.py [output.pdf]."""

import argparse
from pathlib import Path

from matplotlib import rc_context
from matplotlib.backends.backend_pdf import PdfPages
from matplotlib.figure import Figure
from matplotlib.patches import Rectangle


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
    fig.text(0.935, 0.885, "Robert Jahnke  ·  CIS 7000", ha="right", va="top",
             fontsize=17, color=SECONDARY)
    text(fig, LEFT, 0.79, "How an incoming TCP request reaches the same Memcached binary", 25)

    ax = fig.add_axes([0, 0, 1, 1])
    ax.set(xlim=(0, 1), ylim=(0, 1))
    ax.set_axis_off()
    columns = (
        (0.27, "Standard Linux", "Linux kernel", "TCP stack and socket interface", "#f1f1f1"),
        (0.73, "Junction on Linux", "Junction library OS", "Socket calls and TCP in user space", "#ebf2f7"),
    )
    for x, heading, layer, detail, fill in columns:
        ax.text(x, 0.68, heading, ha="center", va="center", fontsize=25,
                fontweight="bold", color=INK)
        ax.text(x, 0.57, "Memcached", ha="center", va="center", fontsize=24, color=INK)
        ax.add_patch(Rectangle((x - 0.2, 0.325), 0.4, 0.13, facecolor=fill, edgecolor="none"))
        ax.text(x, 0.415, layer, ha="center", va="center", fontsize=23,
                fontweight="bold", color=INK)
        ax.text(x, 0.358, detail, ha="center", va="center", fontsize=18, color=SECONDARY)
        ax.text(x, 0.21, "Network card", ha="center", va="center", fontsize=22, color=INK)
        for start, end in ((0.245, 0.32), (0.459, 0.535)):
            ax.annotate("", xy=(x, end), xytext=(x, start),
                        arrowprops={"arrowstyle": "-|>", "color": SECONDARY,
                                    "lw": 1.5, "mutation_scale": 15})

    text(fig, LEFT, 0.12, "Caladan is the runtime beneath Junction. It polls the network and assigns CPU cores.", 23)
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
    text(fig, LEFT, 0.77, "TCP echo", 26, weight="bold")
    text(fig, LEFT, 0.69, "Native used less event-loop CPU than epoll and the wrapper in all 36 settings.\n"
         "Five also used less runtime CPU with equal or lower p99 than direct epoll.", 23)
    text(fig, LEFT, 0.54, "At 6,000 four-KiB echoes/s, the saving was 3.78% of loop CPU,\n"
         "0.50% of runtime CPU and 0.043% including the network poller.", 23, color=BLUE)
    text(fig, LEFT, 0.36, "Memcached", 26, weight="bold")
    text(fig, LEFT, 0.28, "Nine offered loads spanned 10,000–200,000 ops/s. At the top rate both\n"
         "modes completed about 200,000 ops/s, but the client missed its send schedule.", 23)
    text(fig, LEFT, 0.12, "Connections batched. Peak server capacity remains open.", 24, color=BLUE)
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
