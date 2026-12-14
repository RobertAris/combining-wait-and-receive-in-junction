# Fused ready-queue runtime

The candidate combines completion of the previous registration and selection of the next ready registration under one queue lock. TCP receive and data copying run outside the lock. Compare the [deadline-corrected patch manifest](../../../patches/junction/wait-recv-v1.2.json) with the [fused manifest](../../../patches/junction/wait-recv-v1.2-fused.json). The [physical build record](../../echo-bursts/release/build.json) identifies the tested inputs.
