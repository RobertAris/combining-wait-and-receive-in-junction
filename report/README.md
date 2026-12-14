# Combining wait and receive in Junction

[Read the final report (PDF)](wait-recv.pdf)

The [study notes](study-notes.md) link the main results to individual trials. The [telemetry supplement](telemetry-capacity/README.md) includes one flame graph for each receiver.

## Rebuild the PDF

From the repository root, run this command with Make and pdfLaTeX installed.

```sh
make -C report wait-recv
```

The build uses the four figures already included here and in the experiment directories. To regenerate them from the measurements, follow the [raw replay guide](raw-replay/README.md).
