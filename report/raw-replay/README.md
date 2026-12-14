# Rebuild the paper and its four figures

The runner rebuilds Figure 2 (echo event-loop CPU), Figure 3 (Memcached load curves), and Figure 4 (Memcached transmit stacks) from eight published raw archives. They provide 32 echo captures, all 90 held Memcached trials, and six 850,000 operations/s profiles. The archives total 11,612,605,425 bytes and contain 910 original files. Two additional schedule files come with the checkout. [Raw data download](https://github.com/RobertAris/combining-wait-and-receive-in-junction/releases/tag/course-paper-raw-2026-12-14) · [Archive sizes and SHA-256 digests](assets.json) · [Individual input digests](inputs.tsv)

Figure 1 comes from the summary table of the original 540 echo trials. The paper embeds page 3, which shows 4 KiB payloads with 64 registered sockets. The full 540-trial replay uses separate raw data. [Committed summary](../../artifacts/echo-grid/summary.csv) · [Original evidence release](https://github.com/RobertAris/combining-wait-and-receive-in-junction/releases/tag/junction-original-2026-12-02)

## Download and run

Start in the supplied project checkout. If using the source ZIP, first run `git init && git add .` inside the extracted directory. This gives the replay a source snapshot and requires no Git identity or commit. Download the eight archives below, or use a directory that already contains them.

```sh
mkdir -p ../junction-paper-data
base=https://github.com/RobertAris/combining-wait-and-receive-in-junction/releases/download/course-paper-raw-2026-12-14
for asset in $(python3 -c 'import json; print(*[r["asset"] for r in json.load(open("report/raw-replay/assets.json"))["assets"]])'); do
    curl --fail --location --retry 3 --continue-at - --output "../junction-paper-data/$asset" "$base/$asset" || exit 1
done
python3 -B report/raw-replay/rebuild.py --revision "$(git write-tree)" ../junction-paper-data ../junction-paper-result
```

Allow roughly 35 GB of free disk for the download, temporary checkout, restored original archives and working data. The verified rendering environment uses Python 3.13.7, NumPy 2.3.5, Matplotlib 3.10.7 with FreeType 2.6.1, Zstandard 1.5.7, a C++17 compiler, bsdtar, Perl, an ELF-capable `nm`, Make and TeX Live 2025 with pdfLaTeX. The analysis ran on Apple silicon with LLVM 21.0.0. The output directory must be new. The command exports the staged files into a temporary checkout and records their Git tree in `replay.json`. Omitting `--revision` selects the current commit.

The output contains Figures 2–4 as PDF and SVG, `qs-grid-grid.pdf` for Figure 1, the six-page paper, an echo trial receipt and the checksum report `replay.json`. The runner verifies both Memcached trial tables, all seven figure files, and the typeset paper against the files in the selected source snapshot. The paper also reports the eight-socket echo comparison and the higher-rate telemetry trials. The two telemetry flame graphs have a separate [replay](../telemetry-capacity/README.md).

## What the replay checks

| Paper figure | Measurement used to reconstruct it | Expected PDF SHA-256 |
|---|---|---|
| 1 · Original echo grid | Committed summary of 36 workloads with five matched blocks per arm. The checksum covers the entire regenerated four-page PDF. | `c8cd81dd998e8e8fe2486e2579dee5afe847371a805060c18944c1a7abadeb81` |
| 2 · Echo event-loop CPU | Eight paired direct/native blocks for each of two payload sizes. Sealed client/server archives and their launch records supply completed echoes and loop CPU. | `4afba04ba85a3174b06f4c3f0db2d08db5474393ad04a664a0efe24da340bc75` |
| 3 · Memcached load curves | Five blocks at each of seven offers, including the staged and stock controls where scheduled. Each matched block shares a sender plan. | `c41592d87a83fa651115ef32bdf39216d3b66f00af90315acaac0c89dc395195` |
| 4 · Memcached transmit | Three foreground profiling epochs for each arm at 850,000/s, with raw samples, saved stack decodes, clocks, replies and four matching ELF files. | `da351b83b90d809f181dd0053c5a83a9bc8fe708de63ffc4d4d016a6f84da488` |

Figure 2 checks the frozen assignment before re-scoring all 32 trials that contribute to the figure. The scorer also reads the 300 other published score rows to validate the complete table. Figure 3 counts valid replies within the wall window. Its latency measure ranks intended arrivals through the two-second drain and preserves unresolved percentiles. Figure 4 verifies the original Linux perf stack decode against raw sample identities and addresses, executable mappings and ELF build identities. It uses the DWARF unwind retained on the physical host.
