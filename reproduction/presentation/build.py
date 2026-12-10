#!/usr/bin/env python3
"""Build the wait-and-receive presentation from the verified calibration data."""

import argparse
import hashlib
import json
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
    text(fig, LEFT, 0.78, "Native used less event-loop CPU than direct epoll and the wrapper in all 36 settings.\n"
         "Five settings also used less runtime CPU with equal or lower p99 than direct epoll.", 23)
    text(fig, LEFT, 0.60, "CPU saved per echo at 4 KiB and 6,000 requests/s", 25, weight="bold")
    for x, heading in ((LEFT, "Server"), (0.29, "Event loop"), (0.53, "Whole runtime"), (0.76, "Runtime + poller")):
        text(fig, x, 0.48, heading, 20, weight="bold")
    for y, cells in ((0.39, ("First", "3.78%", "0.50%", "0.043%")),
                     (0.30, ("Second", "3.28%", "0.67%", "0.059%"))):
        for x, value in zip((LEFT, 0.29, 0.53, 0.76), cells):
            text(fig, x, y, value, 26, color=BLUE)
    text(fig, LEFT, 0.16, "At 416,000 four-KiB echoes/s, native saved loop CPU in all five blocks.\n"
         "Throughput changed by −5,533 to +7,160 echoes/s across those blocks.", 23)
    return fig


def cache_results():
    fig = page("Where did Memcached cross 200 µs?")
    text(fig, LEFT, 0.79, "One worker, two sender machines, 1,200 persistent connections", 25)
    data=Path(__file__).resolve().parents[1]/"artifacts/cloudlab-2026-12-06/ending-330544"
    plan=data/"bracket-held.json"
    if hashlib.sha256(plan.read_bytes()).hexdigest() != plan.with_suffix(".sha256").read_text().split()[0]:
        raise ValueError("changed service-boundary assignment")
    rows=[]
    for case, evidence in json.loads(plan.read_bytes())["calibrations"].items():
        source=data/"receipts"/(case+"-replay.json")
        if hashlib.sha256(source.read_bytes()).hexdigest()!=evidence["replay_sha256"]:
            raise ValueError("different calibration receipt "+case)
        run=json.loads(source.read_bytes())
        if run["case"]!=case or run["seed"]!=110691 or not run["physically_timing_qualified"]:
            raise ValueError("different calibration observation "+case)
        rows.append((run["rate"],run["arm"],run["score"]["combined"]["latency_us"]["0.99"]))
    ax=fig.add_axes([0.10,0.27,0.42,0.39])
    ax.axhline(200, color=SECONDARY, lw=1.2, ls="--")
    for arm, label, color, marker in (("libevent","Libevent","#965015","s"),("native","Native",BLUE,"o")):
        points=sorted((r/1000,v) for r,a,v in rows if a==arm)
        if [r for r,_ in points]!=[400,500,525,550,575,600,640]:
            raise ValueError("incomplete calibration series")
        ax.plot(*zip(*points), label=label, color=color, marker=marker, lw=2, ms=5)
    ax.spines[["right","top"]].set_visible(False)
    ax.tick_params(labelsize=16)
    ax.set(xlim=(385,655),ylim=(130,262),xticks=(400,450,500,550,600,650),yticks=(150,175,200,225,250))
    ax.set_xlabel("Calibration load (thousand ops/s)",fontsize=17)
    ax.set_ylabel("p99 latency (µs)",fontsize=17)
    ax.legend(loc="upper left",fontsize=16,frameon=False)
    held=json.loads((data/"analysis/service-bracket.json").read_bytes())
    if (held["stage"]!="complete" or not held["outcome"]["confirmed_common_bracket"] or
            not held["outcome"]["excludes_10pct_native_gain"] or len(held["held"])!=20):
        raise ValueError("missing five-block service-boundary result")
    text(fig, 0.58, 0.66, "Both passed at 525,000 ops/s\nand crossed at 575,000/s in\nall five fresh blocks.", 24, weight="bold")
    text(fig, 0.58, 0.43, "With one sender at 378,300/s,\nreadiness fell from 265 to 74\nsampled cycles per reply.\nBoth modes used about 2.33 µs\nof foreground CPU per reply.", 22)
    text(fig, LEFT, 0.10, "At one million offered ops/s, 1.38–1.57 million measured requests timed out per run.", 23, color=BLUE)
    return fig


def main():
    wait_recv_slides = (wait_receive, receive_results, cache_results)
    studies = {
        "wait-recv": ("wait-recv-slides.pdf", "What does combining wait and receive save in Junction?",
                     wait_recv_slides),
    }
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--study", choices=studies, default="wait-recv")
    parser.add_argument("output", type=Path, nargs="?", metavar="output.pdf")
    args = parser.parse_args()
    filename, title, slides = studies[args.study]
    output = args.output if args.output is not None else Path(__file__).resolve().parents[2] / filename
    metadata = {"Title": title, "Author": "Robert Jahnke",
                "CreationDate": None, "ModDate": None}
    with rc_context({"pdf.fonttype": 42, "savefig.bbox": None}), PdfPages(output, metadata=metadata) as pdf:
        for make_slide in (introduction, *slides):
            pdf.savefig(make_slide())


if __name__ == "__main__":
    main()
