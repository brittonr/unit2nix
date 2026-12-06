# Bat lifecycle: unit2nix, Crane, crate2nix, cargo2nix

Run `python3 -B experiments/large-rebuild/benchmark.py /path/to/new-evidence-dir --blocks 3` from a unit2nix checkout on x86_64 Linux with Nix 2.36.0, Python 3.11+, and Cargo. Use a directory outside the checkout on a filesystem with space for private Nix stores. To run through Lattice, use this command in a typed shell node with the checkout as `cwd`, a two-hour timeout, and a separate Lattice `data_dir`; retain the workflow, run receipt and evidence directory. An existing fan-out `sources.json` can be passed with `--prepared-sources` when its pinned bat source is present in the host store.

The workload is bat 0.26.1 (`908b1f22d1a45f93ac5400b3017df11e459d3013`, 247 lock entries). All routes compile the release `bat` binary with default features, the snapshot's Rust/Cargo 1.94.0, and no tests. The routes use eight parallel build slots by default (Nix derivations or Crane's Cargo jobs), with Nix `--cores 2`. Crane uses its usual dependency check and build, but disables upstream fat LTO to match unit2nix. cargo2nix uses its generated release profile, including upstream LTO/strip; profiles are not identical across routes. The generator and toolchain pins are recorded in the preparation evidence.

Cold timing starts with importing the pinned local checkout into a private Nix store and ends when Nix returns the output path. `cold` charges external plan generation for crate2nix/cargo2nix, IFD for unit2nix, and vendoring for Crane. `cold-existing-plan` uses an existing generated plan or unit2nix plan JSON; Crane has no separate plan to replay, so its cold recipe is unchanged. Neither mode seeds compiled artifacts. Network acquisition, shared bootstrap, seed cloning, edit preparation and verification are untimed. The first-crate markers are Nix `actBuild` for the three per-crate routes and Cargo's first `Compiling` line for Crane, not rustc invocation timestamps.

Warm trials clone each route's own successful cold baseline independently. A source-only help edit reuses the crate2nix/cargo2nix plans and Crane dependency layer, while unit2nix's source-keyed IFD plan is rebuilt. A locked `semver` update from 1.0.25 to 1.0.26 regenerates the affected plans and invalidates Crane's dependency layer. Output paths, executable SHA-256 and runtime closure NAR hashes must match preflight within each route and revision; across routes, version, help and plain stdin behavior must agree. `results.json` records paired timings, while logs retain per-trial activity, graph, seed and lock-diff evidence.

## Cold vendor A/B

Run `python3 -B experiments/large-rebuild/cold_vendor.py /path/to/new-evidence-dir --prepared-sources /path/to/sources.json --blocks 5` inside a Lattice shell node. The candidate patch only changes the frozen experiment snapshot: a single vendor derivation extracts the same checksum-pinned archives instead of scheduling one unpack derivation per crate. It reduces derivation fan-out, not the amount of crate contents made available to Cargo.

Lattice `bat-cold-vendor-ab` run 0 passed all ten private-store trials with byte-identical plans, the same crate derivations, runnable output path, executable SHA-256, runtime closure NARs, and Bat behavior. Five-pair results:

| Measure | Control median | Batched median | Median paired saving |
|---|---:|---:|---:|
| Build starts before planner | 248 | 2 | 246 |
| Elapsed to planner start | 21.02 s | 7.28 s | 7.57 s |
| Elapsed to first crate build | 22.80 s | 8.89 s | 7.57 s |
| Elapsed to runnable Bat | 129.25 s | 135.07 s | 6.85 s |

The candidate reached the first crate sooner in all five pairs, but finished sooner in just three; end-to-end paired savings ranged from −23.98 s to +86.80 s. This is evidence for lower startup latency, not for an end-to-end lead on a shared host or against a competitor. Evidence: `/var/tmp/unit2nix-lattice-vendor.Qd8bP4/` (`workflow.ncl`, `receipt.json`, and `matrix/results.json`).

## Four-way Lattice run 0

All 48 trials passed across three rotated blocks on a shared host. Route medians (seconds):

| Measure | unit2nix | Crane | crate2nix | cargo2nix |
|---|---:|---:|---:|---:|
| Cold, generation charged | 122.18 | 110.25 | 114.86 | 148.26 |
| Cold, first crate marker | 12.91 | 14.45 | 3.85 | 5.77 |
| Cold, existing plan | 88.56 | 88.22 | 98.62 | 138.63 |
| Cold, existing plan, first crate marker | 2.00 | 11.60 | 2.35 | 3.18 |
| Warm source edit | 20.07 | 19.61 | 22.06 | 59.76 |
| Warm locked dependency update | 21.47 | 74.58 | 22.10 | 55.43 |

With generation charged, Crane beat unit2nix by 9.32 s in the median pair;
unit2nix beat crate2nix by 13.12 s despite crate2nix's lower route median.
With existing plans the median paired differences against Crane and crate2nix
were under 0.33 s. Crane had no distinct replay configuration, so its two
cold cohorts also show the scale of host variability; do not attribute the
entire fresh-versus-replay difference to generation.

All four routes rebuilt only bat for the source edit. For the locked update,
all three per-crate routes rebuilt only semver and bat. unit2nix and crate2nix
were within 0.08 s in the median pair; unit2nix saved 53.11 s versus Crane,
which rebuilt its dependency layer and logged 168 distinct crate/version
pairs. cargo2nix's release profile differs, so its timings are not a controlled
estimate of build-system overhead.

Evidence: `/var/tmp/unit2nix-lattice-four.wKVFv5/` (`workflow.ncl`,
`receipt.json`, `matrix/results.json`, and raw per-trial logs).

## Earlier two-route Lattice run 2

All 18 trials passed. Seconds are medians of three observations per route;
the last column takes the median of within-block differences instead.

| Measure | unit2nix | Crane | Paired saving for unit2nix |
|---|---:|---:|---:|
| Cold checkout to runnable | 168.48 | 123.05 | 7.90 |
| Cold first crate marker | 12.38 | 16.87 | 5.46 |
| Warm source edit | 30.82 | 28.00 | 1.04 |
| Warm locked dependency update | 30.84 | 100.28 | 69.44 |

Cold and source-edit timings were mixed: unit2nix won two pairs in each, but
Crane had the lower route medians. Cold paired differences ranged from a
45.43 s unit2nix loss to a 9.08 s win on the shared host. Both routes rebuilt
only bat after the source edit. After the dependency update, unit2nix planned
again and built only semver and bat; Crane rebuilt its dependency layer and
final package, with 168 distinct crate/version pairs in Cargo's `Compiling`
logs. The dependency comparison does not measure updates to central dependencies
that invalidate many of unit2nix's crate derivations.

Run evidence: `/var/tmp/unit2nix-lattice-large.cOmlPO/` (`workflow.ncl`,
`receipt.json`, `matrix/results.json`, and raw per-trial logs).
