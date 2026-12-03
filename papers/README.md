# Papers

- [What does combining wait and receive save in Junction?](wait-recv.pdf) covers echo, borrowed buffers and the high-operation-rate Memcached extension. [Editable manuscript](../report/dec03/initial-project-updated-paper.tex)
- [Junction core placement](core-placement.pdf) measures useful compressor work while unmodified Memcached meets its burst-latency target. [Editable manuscript](../follow-up/report/junction-paper.tex)

From the repository root, run `make -C papers` with GNU or BSD make and pdfLaTeX. Each paper builds twice using the checked-in figures and tables. Install the standard TeX Live packages for Latin Modern, microtype, geometry, booktabs, tabularx, xurl and hyperref. Exact PDF bytes depend on the TeX distribution. This edition used TeX Live 2025. [Evidence and figure inputs](../evidence/README.md)
