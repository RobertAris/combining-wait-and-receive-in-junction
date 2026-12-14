# Build and check the copied receive interface

The [current dispatcher](../src/junction/net/wait_recv.cc) is version 1.2. The [complete patch](../patches/junction/wait-recv-v1.2.patch) includes the syscall entry, tests, deadline correction and common Caladan FIN fix. The [source lock](../junction.lock.json) identifies the upstream Junction commit and its dependencies.

## Portable checks

From the repository root, run the following commands with Git, Python 3 and Clang (including clang++). The checkout step fetches the pinned upstream source. The first check reconstructs the selected source files in a temporary directory and runs the portable core tests with sanitizers.

```sh
bash scripts/checkout-junction.sh
python3 -B scripts/check-wait-recv-patch.py vendor/junction --deadline-corrected --core
python3 -B experiments/deadline/check_dispatch_deadline.py --project-root . --source-root src
python3 -B experiments/deadline/check_dispatch_deadline.py --project-root . --source-root . --expect measured
python3 -B scripts/check-tcp-fin-read.py
```

The v1.2 dispatcher must pass all eight timeout cases. Five of those cases deliberately fail on the earlier measured dispatcher. The FIN check covers a short final read when payload and FIN arrive together.

## Native Linux build

Choose a fresh absolute path without spaces for the Linux build. The pinned upstream scripts expand some paths without quoting them. Apply v1.2 before installing its dependencies. The upstream installer then picks up the common FIN patch. The native build and guest tests use x86-64 Linux.

```sh
bash scripts/apply-wait-recv.sh --deadline-corrected "$HOME/junction-v12"
```

The physical reference build used Ubuntu 24.04, GCC 13, Rust 1.99.1 and Release mode. Run Junction's own install and build scripts inside the patched checkout. The baseline build script checks that the top-level sources still match upstream. A comparison against a stock epoll build must give the stock build the same Caladan FIN fix and guest libraries.

The complete manifests for the [original](../patches/junction/wait-recv-v1.json), [FIN-corrected](../patches/junction/wait-recv-v1.1.json), [current](../patches/junction/wait-recv-v1.2.json), [fused](../patches/junction/wait-recv-v1.2-fused.json) and [single-queue](../patches/junction/wait-recv-v1.2-mixed.json) editions identify the distinct builds used in the paper.

## Workload sources

The [echo server](../benchmark/echo_server.c) contains the direct, wrapper and native loops. For Memcached, start from the [pinned 1.6.24 tarball and checksum](../artifacts/memcached-source/source.json). The [adapter](../applications/memcached/memcached-waitrecv.patch), [send correction](../applications/memcached/stream-vector-progress.patch) and [staged epoll control](../applications/memcached/staged-epoll-control.patch) are included. Apply the receive adapter first, the staged epoll control second and the common stream-vector patch last, using `patch --fuzz=0 --batch -p1`. From the patched source directory run `CC=gcc-13 ./configure` and `make -j2 memcached`. Telemetry has its own [receiver](../artifacts/telemetry/src/telemetry_guest.c), [senders and trial counts](../report/telemetry-capacity/README.md).
