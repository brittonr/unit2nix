# Bat lifecycle: unit2nix, Crane, crate2nix, cargo2nix

Run `python3 -B experiments/large-rebuild/benchmark.py /path/to/new-evidence-dir --blocks 3` from a unit2nix checkout on x86_64 Linux with Nix 2.36.0, Python 3.11+, and Cargo. Use a directory outside the checkout on a filesystem with space for private Nix stores. To run through Lattice, use this command in a typed shell node with the checkout as `cwd`, a two-hour timeout, and a separate Lattice `data_dir`; retain the workflow, run receipt and evidence directory. An existing fan-out `sources.json` can be passed with `--prepared-sources` when its pinned bat source is present in the host store.

The workload is bat 0.26.1 (`908b1f22d1a45f93ac5400b3017df11e459d3013`, 247 lock entries). All routes compile the release `bat` binary with default features, the snapshot's Rust/Cargo 1.94.0, and no tests. The routes use eight parallel build slots by default (Nix derivations or Crane's Cargo jobs), with Nix `--cores 2`. Crane uses its usual dependency check and build, but disables upstream fat LTO to match unit2nix. cargo2nix uses its generated release profile, including upstream LTO/strip; profiles are not identical across routes. The generator and toolchain pins are recorded in the preparation evidence.

Cold timing starts with importing the pinned local checkout into a private Nix store and ends when Nix returns the output path. `cold` charges external plan generation for crate2nix/cargo2nix, IFD for unit2nix, and vendoring for Crane. `cold-existing-plan` uses an existing generated plan or unit2nix plan JSON; Crane has no separate plan to replay, so its cold recipe is unchanged. Neither mode seeds compiled artifacts. Network acquisition, shared bootstrap, seed cloning, edit preparation and verification are untimed. The first-crate markers are Nix `actBuild` for the three per-crate routes and Cargo's first `Compiling` line for Crane, not rustc invocation timestamps.

Warm trials clone each route's own successful cold baseline independently. A source-only help edit reuses the crate2nix/cargo2nix plans and Crane dependency layer, while unit2nix's source-keyed IFD plan is rebuilt. A locked `semver` update from 1.0.25 to 1.0.26 regenerates the affected plans and invalidates Crane's dependency layer. Output paths, executable SHA-256 and runtime closure NAR hashes must match preflight within each route and revision; across routes, version, help and plain stdin behavior must agree. `results.json` records paired timings, while logs retain per-trial activity, graph, seed and lock-diff evidence.

## Compile job limit: 8 versus 16

Run `python3 -B experiments/large-rebuild/compile_budget.py /path/to/shard-matrix /path/to/new-evidence-dir --blocks 4` in a Lattice shell node. Both arms use the shard matrix's frozen per-crate IFD route and seed boundary, the same 16-CPU affinity mask (one hardware thread per physical core on the measured host), and `--cores 2`; only `--max-jobs` changes. The host is shared, not reserved.

Lattice `bat-compile-budget` run 0 passed all eight trials. Plans, output identities, and build scopes matched the prior reference. Medians across four alternating pairs:

| Measure | 8 jobs | 16 jobs | Median paired saving at 16 |
|---|---:|---:|---:|
| Cold to first crate build | 24.18 s | 25.90 s | −1.73 s |
| First crate build to runnable | 163.67 s | 106.23 s | 57.44 s |
| Cold to runnable | 199.35 s | 130.86 s | 68.49 s |

Sixteen jobs finished first in three of four pairs, with savings ranging from −85.11 s to +129.79 s. One-minute host load at block start ranged from 32.55 to 90.37. This is a candidate setting for a reserved-host retest, not a product improvement or a fair competitor ranking. Both tools' concurrency should be tuned under the same CPU budget before a head-to-head comparison.

The preceding shard traces put the same 20-crate chain on the longest observed-duration dependency path in all nine cold trials: `proc-macro2`/`syn` through ICU and URL, then `git2` and `bat`. Summed Nix build spans on this chain were 83.5–173.3 s, including builder overhead and contention. Faster completion requires shortening or overlapping work on that chain, not just advancing the first crate.

Evidence: `/var/tmp/unit2nix-lattice-compile.nv0pJP/` (`workflow.ncl`, `receipt.json`, and `matrix/results.json`).

## Vendor sharding: cold and warm

Run `python3 -B experiments/large-rebuild/cold_vendor.py /path/to/new-evidence-dir --prepared-sources /path/to/sources.json --blocks 3` in a Lattice shell node. The third arm distributes the same checksum-pinned archives across 16 buckets keyed by package name, not version or lockfile order. Warm edits clone their own route's successful cold store separately.

Lattice `bat-vendor-shards` run 1 passed all 27 trials: byte-identical plans, identical crate derivations and runnable artifacts across arms within each revision, and exact observed build scope. Medians across three rotated blocks:

| Measure | Per crate | Single batch | 16 shards |
|---|---:|---:|---:|
| Cold first crate | 13.23 s | 7.78 s | 6.55 s |
| Cold runnable | 121.03 s | 122.20 s | 139.93 s |
| Warm source edit | 23.79 s | 26.06 s | 27.54 s |
| Warm locked dependency update | 36.01 s | 34.96 s | 29.36 s |
| Archives extracted on locked update | 1 | 246 | 9 |

Sharding cut cold pre-planner build starts from 248 to 18 and reached the first crate sooner in all three matched blocks (median saving 6.68 s). Cold completion was 18.90 s slower in the median matched block, so the startup gain is not an end-to-end win. On the lock update, sharding saved 6.10 s vs. per-crate vendoring in the median pair and reused 15 of 16 shards. The source edit did not re-extract any archives in any arm; all rebuilt only bat, plus replanning. Keep production unchanged; the next target is the compile critical path after the planner, under reduced host contention.

Evidence: `/var/tmp/unit2nix-lattice-shards.njJWAm/` (`workflow.ncl`, `receipt.json`, `matrix/results.json`, and raw per-trial logs).

## Earlier cold vendor A/B


The earlier two-arm experiment batched the same checksum-pinned archives into one derivation, reducing derivation fan-out rather than crate contents.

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
