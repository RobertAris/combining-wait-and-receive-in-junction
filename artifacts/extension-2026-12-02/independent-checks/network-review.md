# Independent real-network acceptance

The managed cloud job for the borrowed guest and peer produced working code. Its reviewer required a real TCP check. The managed runner denies binding an IPv4 loopback socket, so the managed job preserved its blocked status. The lead restored mandatory IPv4 in the default fixture and retained socketpairs as an explicit diagnostic. The tests record Darwin's refusal behavior on a held established outbound port.

The independent native reviewer replayed the default borrowed peer fixture with diagnostics disabled. It passed two cases on real TCP in 5.09 s. The reviewer checked the source and output hashes, ECONNREFUSED on the held port, socket configuration and FIN and reset coverage. The borrowed guest source was accepted for a physical build and test. The timestamped IPv4 JSON and log record the fixture output.

The managed implementation executor was GPT-6.2 Sol. The native reviewer verified the code and evidence separately. The managed runner issued no automated accepted receipt.

## Physical completion

The final independent reviewer verified both raw guest and peer logs in correctness/borrow-1796254853388447000, four successful contract cases each in default and stack-switch modes, exact -ECONNRESET after release and retained bytes before release, and raw counter totals of 67 regular RX and 55 successful TX events. The first physical attempt in correctness/borrow-1796254794747736000 failed an over-specific POLLERR-only fixture assertion. The final fixture allows the POLLHUP emitted by this Caladan TCP failure path while still requiring exactly one ECONNRESET. The reviewed guest build is operations/test-build-20261202T234050340907Z.json, ELF SHA-256 607dd481d966988a8e49ff30a06df9c0f5c7c0cd99fd29424be199ff36d69af9. The production runtime is identical across both attempts.
