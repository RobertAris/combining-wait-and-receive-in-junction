# Original Junction project release

The 2026-12-02 release contains the completed copied and borrowed wait-and-receive
implementations, the final publication and original experiment evidence. Start
with the [six-page paper](../../output/pdf/wait-recv-final.pdf), the
[17-slide presentation](../../output/pdf/wait-recv-presentation-final.pdf), and
[proposal coverage](../../handoff/tasks/2026-12-02-original-final.md).

## Download and restore

The [GitHub release](https://github.com/RobertAris/combining-wait-and-receive-in-junction/releases/tag/junction-original-2026-12-02)
provides six evidence parts. The Git tag holds the source, documentation and PDFs.
The table counts restored evidence paths, including role copies. Use a filesystem
that supports hard links and allow about 55 GB for the download, temporary joined
archive and restored data. The command requires Python 3.11 or later and `zstd`.

| Evidence archive | Parts | Download bytes | Restored file paths |
|---|---:|---:|---:|
| One-node development evidence and runtime kits | 1 | 1,115,967,503 | 12,737 |
| Physical runs, role copies and independent audits | 4 | 6,777,139,902 | 52,050 |
| Borrowed receive and sharded-generator supplement | 1 | 1,814,584,525 | 4,556 |

```sh
repository=RobertAris/combining-wait-and-receive-in-junction
release=junction-original-2026-12-02
git clone --depth 1 --branch "$release" "https://github.com/$repository.git" junction-original
gh release download "$release" --repo "$repository" \
  --pattern 'junction-*.tar.zst.part-*' --dir junction-release-assets
cd junction-original
python3 artifacts/release-junction-final-2026-12-02/restore.py \
  --assets ../junction-release-assets
```

You can also download each numbered part in a browser. Use the Git checkout's
[SHA256SUMS](SHA256SUMS) to verify the parts with `shasum -a 256 -c` from the
asset directory. The restoration program verifies every part's SHA-256 and byte
size, joins parts in the [release index](release-index.json) order, verifies the
joined archive, and checks every restored file against its member manifest. The
original relative paths keep the paper's evidence links resolvable from
`output/pdf/` when opened locally. Keep the evidence files read-only during
analysis because identical role copies can share a filesystem inode.

## Reproduce the final results

From the restored checkout, run these commands with Python, NumPy, Matplotlib,
`latexmk`, and a TeX distribution with Beamer. The recorded replay used Python
3.13.7, NumPy 2.3.5, Matplotlib 3.10.7, and TeX Live 2025.

```sh
out=$(mktemp -d)
python3 report/final/reproduce.py "$out/publication"
python3 extensions/sharded/verify_all.py \
  artifacts/extension-2026-12-02/sharded "$out/sharded.json"
cmp "$out/sharded.json" artifacts/extension-2026-12-02/sharded/verified-trials.json
```

The publication replay checks the canonical tables against saved CSVs and
rebuilds the figures, numerical TeX fragments, paper and slides. The sharded
verifier checks the original 52 attempts and their role archives. The
[frozen replay receipt](frozen-replay-receipt.json) records both PDF hashes,
page-by-page raster comparisons, and the matching sharded replay digest. The
[earlier report guide](../../report/README.md) gives commands for the copied-path
physical sweep, fixed-period profiles, and independent replays. The replay and
integrity checks work offline.

## Reconstruct the implementation

The [source lock](../../junction.lock.json) pins upstream Junction and its
dependencies. Apply the [copied patch](../../patches/junction/wait-recv-v1.patch)
using the [build guide](../../docs/build.md). The
[admission increment](../cloudlab-2026-12-01/morning/admission-increment.patch)
records the later copied-path iteration. The
[borrowed implementation](../../extensions/borrowed/evaluation.md) includes its
patch, exact 11 original input files, and the before/after digests. Its
reconstruction command verifies and rewrites the overlay manifest and patch in
place, so run it in a disposable checkout when comparing against the saved files.

```sh
python3 extensions/borrowed/reconstruct.py extensions/borrowed/baseline-source
```

## Archive provenance

The public evidence is derived from the four [verified original archives](original-archives.json).
Raw measurements, failed attempts, matching role copies, runtime kits, and
scientific replay inputs are preserved. Equal-byte members in each archive use
hard links to reduce download and disk use. The [publication change record](public-changes.json)
identifies the omitted Linux build caches, the incomplete pre-measurement build
transfer, the repacked November readiness archive, and scope edits to mixed
files. Upstream source pins, cache digests, retained Linux build receipts and
the exact borrowed-overlay inputs remain available.
