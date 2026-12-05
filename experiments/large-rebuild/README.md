# Bat lifecycle: unit2nix versus Crane

Run `python3 -B experiments/large-rebuild/benchmark.py /path/to/new-evidence-dir --blocks 3` from a unit2nix checkout on x86_64 Linux with Nix 2.36.0, Python 3.11+, and Cargo. Use a directory outside the checkout on a filesystem with space for private Nix stores. For a Lattice run, use this command in a typed shell node with the checkout as `cwd`, a one-hour timeout, and a separate Lattice `data_dir`; retain the workflow, run receipt and evidence directory. An existing fan-out `sources.json` can be passed with `--prepared-sources` if its pinned bat source is present in the host store.

The workload is bat 0.26.1 (`908b1f22d1a45f93ac5400b3017df11e459d3013`, 247 lock entries). Both routes compile the release `bat` binary with default features, Rust/Cargo 1.94.0, and no tests. Crane is pinned to `8525580bc0316c39dbfa18bd09a1331e98c9e463`. It uses its normal dependency-only check and build, but disables upstream fat LTO to match unit2nix. Unit graph discovery uses the pinned nightly Cargo. With the default settings, both use eight parallel build slots (Nix derivations for unit2nix, Cargo jobs for Crane), with Nix `--cores 2`.

Cold timing starts with importing the pinned local checkout into a private Nix store and ends when Nix returns the output path. It includes evaluation, unit2nix's IFD plan and Crane's vendor assembly. It excludes network acquisition, shared bootstrap, seed cloning/import, edit preparation and artifact verification. Builds use local builders, sandboxing and no substitution. The first-crate observations are distinct: Nix `actBuild` for a unit2nix crate derivation versus Cargo's first `Compiling` line for Crane. Neither is a timestamp for a `rustc` invocation.

Warm trials clone each route's successful baseline independently. The source edit changes the help text and must retain Crane's dependency layer. The dependency edit changes only the locked `semver` package from 1.0.25 to 1.0.26 and must invalidate that layer. Within each route and revision, output paths, executable SHA-256 and runtime closure NAR hashes must match preflight; across routes, version, help and plain stdin behavior must agree. `results.json` records paired timings and verification. Per-trial logs retain timestamped events and build scope; preparation retains graph, seed and lock-diff evidence.

## Lattice run 2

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
