# Memcached studies

[The core placement paper](../papers/core-placement.pdf) tests unmodified Memcached and verified background compression. Start with the [deployment decision](../report/dec03/operator-decision.md), [preregistered comparison](junction/protocol.md), [Caladan patch](junction/control-share.patch) and [held data](../evidence/README.md).

The [high-rate Memcached adapter](waitrecv-service/) is an extension to the original wait-and-receive project. It changes the receive path and is evaluated in the [wait-receive paper](../papers/wait-recv.pdf).

The `burst/` and `ias/` directories contain the service workload and runtime harnesses. The `junction/` directory contains the placement comparison and its checks. The other experiment directories preserve the earlier workload, scheduler and Linux controls. The [initial research proposal](memcached-core-sharing.tex) records the question before the direct Junction comparison.
