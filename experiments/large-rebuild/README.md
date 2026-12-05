# Bat lifecycle: unit2nix, Crane, crate2nix, cargo2nix

Run `python3 -B experiments/large-rebuild/benchmark.py /path/to/new-evidence-dir --blocks 3` from a unit2nix checkout on x86_64 Linux with Nix 2.36.0, Python 3.11+, and Cargo. Use a directory outside the checkout on a filesystem with space for private Nix stores. To run through Lattice, use this command in a typed shell node with the checkout as `cwd`, a two-hour timeout, and a separate Lattice `data_dir`; retain the workflow, run receipt and evidence directory. An existing fan-out `sources.json` can be passed with `--prepared-sources` when its pinned bat source is present in the host store.

The workload is bat 0.26.1 (`908b1f22d1a45f93ac5400b3017df11e459d3013`, 247 lock entries). All routes compile the release `bat` binary with default features, the snapshot's Rust/Cargo 1.94.0, and no tests. The routes use eight parallel build slots by default (Nix derivations or Crane's Cargo jobs), with Nix `--cores 2`. Crane uses its usual dependency check and build, but disables upstream fat LTO to match unit2nix. cargo2nix uses its generated release profile, including upstream LTO/strip; profiles are not identical across routes. The generator and toolchain pins are recorded in the preparation evidence.

Cold timing starts with importing the pinned local checkout into a private Nix store and ends when Nix returns the output path. `cold` charges external plan generation for crate2nix/cargo2nix, IFD for unit2nix, and vendoring for Crane. `cold-existing-plan` uses an existing generated plan or unit2nix plan JSON; Crane has no separate plan to replay, so its cold recipe is unchanged. Neither mode seeds compiled artifacts. Network acquisition, shared bootstrap, seed cloning, edit preparation and verification are untimed. The first-crate markers are Nix `actBuild` for the three per-crate routes and Cargo's first `Compiling` line for Crane, not rustc invocation timestamps.

Warm trials clone each route's own successful cold baseline independently. A source-only help edit reuses the crate2nix/cargo2nix plans and Crane dependency layer, while unit2nix's source-keyed IFD plan is rebuilt. A locked `semver` update from 1.0.25 to 1.0.26 regenerates the affected plans and invalidates Crane's dependency layer. Output paths, executable SHA-256 and runtime closure NAR hashes must match preflight within each route and revision; across routes, version, help and plain stdin behavior must agree. `results.json` records paired timings, while logs retain per-trial activity, graph, seed and lock-diff evidence.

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
