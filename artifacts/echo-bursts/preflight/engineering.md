# Echo workload and build

The physical comparison used the same guest socket layout and send path for all four receive modes. The [frozen build record](../release/build.json) identifies the runtime and sender inputs by checksum, and the [trial plan](../release/physical-plan.json) assigns the socket mappings and treatment order. The [study protocol](../frozen-protocol.txt) defines the burst patterns.
