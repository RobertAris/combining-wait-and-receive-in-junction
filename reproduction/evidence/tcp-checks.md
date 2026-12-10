# Physical TCP correctness results

These are excerpts from the physical guest and peer logs. Each file digest identifies the complete log in the original raw-data release. The borrowed receive runs cover the failed reset fixture and its corrected repeat.

## borrow-1796254794747736000

default-peer.log · SHA-256 `f5a7d441be233473f7eeac0795054a8afc18cc08c1327b86f2faf7bf3f646a46`

```text
FAIL peer reset while held: expected marker b'K', got b''
```

default.log · SHA-256 `622bea3fff90c252cb9b0f51758ccd5c8de18c9a9f39e2e6cf07872434940299`

```text
FAIL reset_while_borrowed: data socket reset poll flags 0x10 omit POLLERR
```

Queue counters from `hardware.json` (`578068c373ca827b2f5baeca2bbf7e6e10b25cefa56b8076a344c26c51d48583`).

```json
{"rxregular": 32, "tx__return": 26}
```

## borrow-1796254853388447000

default-peer.log · SHA-256 `afde62197a5b9b85914ae3420dc407e0a6fbdd136551e90b1a9f0a064c91df64`

```text
{"status": "PASS", "role": "peer"}
```

default.log · SHA-256 `1f5d2d23f96aac5d2fda117002f8d699241d4ba94816c2ad94d30538d2e34ca3`

```text
{"status":"PASS","cases":["partials_hold_busy_release","stale_timeout_data_fin","close_while_borrowed","reset_while_borrowed"]}
```

stackswitch-peer.log · SHA-256 `afde62197a5b9b85914ae3420dc407e0a6fbdd136551e90b1a9f0a064c91df64`

```text
{"status": "PASS", "role": "peer"}
```

stackswitch.log · SHA-256 `9635658ec160432e87bd71ec8b7d265abdcfa9ed1d21ff7756604421c1d1cdbd`

```text
{"status":"PASS","cases":["partials_hold_busy_release","stale_timeout_data_fin","close_while_borrowed","reset_while_borrowed"]}
```

Queue counters from `hardware.json` (`91dab780d409e4aef9f70ed82b697daedc6d1f59b72503e0f5a01d303bbc9440`).

```json
{"rxregular": 67, "tx__return": 55}
```

## copied-1796253229351724000

default.log · SHA-256 `929a453ff90b5564f1ca3d54d150059272392cc63df64f1e73f73f3ad49daa88`

```text
[  SKIPPED ] WaitRecvTest.ResetReturnsOneShotConnectionErrorWhenSupported (0 ms)
[  PASSED  ] 13 tests.
[  SKIPPED ] 1 test, listed below:
[  SKIPPED ] WaitRecvTest.ResetReturnsOneShotConnectionErrorWhenSupported
```

stackswitch.log · SHA-256 `7c61d597bd0e9faec7472daf2052089628ee862fd1a6aa20eaff8fc196111006`

```text
[  SKIPPED ] WaitRecvTest.ResetReturnsOneShotConnectionErrorWhenSupported (0 ms)
[  PASSED  ] 13 tests.
[  SKIPPED ] 1 test, listed below:
[  SKIPPED ] WaitRecvTest.ResetReturnsOneShotConnectionErrorWhenSupported
```

## copied-reset-1796253365960273000

Queue counters from `hardware.json` (`0cdd4d1cd934307b2d3e685c5145b55aafe69df67a04ca203a5825d072742114`).

```json
{"rxregular": 12, "tx__return": 8}
```

