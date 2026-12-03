# Start here

**Final Junction results, 2026-12-02.** [Proposal coverage and physical results](tasks/2026-12-02-original-final.md), [six-page paper](../output/pdf/wait-recv-final.pdf), [17-slide presentation](../output/pdf/wait-recv-presentation-final.pdf), [complete portable release](../artifacts/release-junction-final-2026-12-02/README.md).

**2026-12-02 evening.** [Original-project supplemental evidence](../artifacts/extension-2026-12-02/README.md), [borrowed-span result R026](results.md).

**Final physical session, 2026-12-02.** All 36 later precision trials validated. The 4-KiB runtime CPU saving recurred, while intended-arrival p99 changed from lower in five of five original blocks to lower in three of six later blocks. Both nodes’ results have been verified off-node. [Temporal comparison](results.md#r025---same-host-temporal-repeat-of-the-precision-comparison-2026-12-02), [current state](state.md), [paper and slides](../report/README.md), and [portable archives](../artifacts/release-2026-12-02/README.md).

**2026-12-02, 13:24 New York.** The complete 540-trial physical grid validated 40,275,000 measured requests. Native reduced median guest CPU in all 36 settings against both direct epoll and the wrapper. Five settings combined lower median whole-runtime CPU and equal/lower p99 against each comparator. All five blocks are saved off-node. [Full sweep and independent evidence](results.md#r021---five-block-physical-sweep-across-36-workloads-2026-12-02), [current node activity](state.md) and [allocation evidence](../artifacts/cloudlab-2026-12-01/pair-329924/extension-20261202/).

The [mechanism results](results.md#r020---calls-returned-batch-sizes-and-original-runtime-profiles-2026-12-02) and 30-case [precision result](results.md#r019---longer-paired-cpu-measurements-at-eight-active-sockets-2026-12-02) were independently verified on 2026-12-02. Read [the current state](state.md) for the latest verified result, final host disposition and saved data. Read [the proposal brief](../docs/project-brief.md) for the research question and required comparison.

| Topic | Records |
|---|---|
| Primary physical evidence | [Two-node session](../artifacts/cloudlab-2026-12-01/pair-329924/), [results and uncertainties](results.md) |
| Project decisions | [Design and evaluation decisions](decisions.md), [open questions](open-questions.md), [known pitfalls](gotchas.md) |
| Implementation | [Pinned source and dependencies](../junction.lock.json), [native contract](../docs/wait-recv-v1.md), [complete patch](../patches/junction/wait-recv-v1.patch) |
| Reproduction | [Build](../docs/build.md), [new-node procedure](../docs/two-node-run.md), [archive parts](../artifacts/release-2026-12-02/), [figure regeneration](../report/README.md) |
| Reporting | [Instructor update](../updates/index.html), [proposal and course document provenance](provenance.md), [experiment plan](../docs/experiment-plan.md) |
| Project operations | [Procedures](procedures.md), [AI Lab configuration](../.ai-lab/project.json), [repository instructions](../AGENTS.md), [onboarding](../ONBOARD.md) |
| Session history | [2026-12-01 morning](tasks/2026-12-01-morning.md), [evening](tasks/2026-12-01-evening.md), [prior index](INDEX-through-2026-12-02-0138.md), [prior state](state-through-2026-12-02-0138.md) |
