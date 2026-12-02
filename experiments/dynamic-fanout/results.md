# Four-way fan-out, Nix 2.36.0

The frozen repository source was `/nix/store/cyr3rqnf1x4xs6lybp599c87mi3hvi5w-source`, based on `b02fdbcf9a2de55c4799523830d0364edd8006ba` with the fan-out expressions applied. The four Cargo plans had 15, 34, 59, and 168 package records respectively. Runs used a local x86_64 Linux builder on an AMD Ryzen 9 9950X3D, with eight jobs and two cores per job. The seed store was populated with immutable sources, vendor inputs, and toolchains, not plans, producers, fixture crate outputs, or final aggregates; no network substitution was enabled for the private cold timed runs.

All four emitted dynamic derivation files were byte-identical to their IFD counterparts. All four binaries were byte-identical and ran successfully (`sample-bin` output and `--version` for ripgrep 15.1.0, fd 10.4.0, and bat 0.26.1).

| Four-way test (seconds) | IFD | Dynamic |
|---|---|---|
| Warm no-op, three samples | 5.394, 4.316, 5.120 | 1.683, 2.563, 3.325 |
| Evaluate with no plans cached, two samples | 22.188, 74.203 | 7.516, 4.996 |
| Cold end to end, one completed pair | 135.694 | 211.669 |
| Cold time to first crate build | 9.976 | 59.286 |

The preflight built dynamic first and IFD second in the same store; those build times are not comparable and are not included.

The trace shows actual overlap: the four dynamic planners started between
10.14 and 10.63 s, and the four nested producers overlapped from 13.04
to 58.52 s. The first crate started at 59.29 s, before the last producer
finished at 63.19 s. IFD realized the four plans serially, finishing the
last at 8.32 s. Parallel graph production therefore worked, but on this
host it did not offset the cost of the nested evaluators. The two cold
evaluation samples are noisy; the one full cold pair is not a distribution.

**Cache-only tests:** Both final paths were present in a local binary cache along with their runtime closures and the four plan outputs. Fresh seeded stores with builders disabled did not realize either installable: the IFD control requested uncached crate outputs, while dynamic tried to realize a producer. This does not establish a relative cache advantage. A second export using installables (instead of known output paths) failed while adding a generated `.drv` whose referenced `.drv` was not valid in the destination cache.
