# Rust CI lifecycle benchmark

Use Nix 2.36.0 on x86_64 Linux, with `nix-command`, `flakes`,
`ca-derivations`, `dynamic-derivations`, and `recursive-nix`. Python 3.9+,
Git, tar, network access during preparation, and space for private Nix stores
are required. Run from the repository root. Keep evidence outside the checkout.
All builders are local; the runner inherits your CPU affinity.

## Cold builds

```sh
work=$(mktemp -d)
python3 -B experiments/lifecycle/run.py prepare "$work/batch-2" --workload batch-2
python3 -B experiments/lifecycle/run.py cold "$work/batch-2" --blocks 5
```

For the fan-out matrix, repeat `prepare` and `cold` with `batch-1`, `batch-2`,
and `batch-4` in distinct evidence directories. Run timing blocks serially
on an otherwise idle host. Cold timers start with prepared inputs: they
exclude source fetching, bootstrapping tools, and reference builds.
`buildRustPackage` is a coarse Nix build; its first-crate timestamp is not
visible in Nix build-start events.

Workloads: `sample`, `ripgrep`, `ripgrep-pcre2`, `fd`, `bat`, `nushell`,
`batch-1`, `batch-2`, and `batch-4`. Batches add ripgrep, then fd and bat, to
the sample. Use the same flags and CPU placement when comparing runs.
`--routes static ifd dynamic shared brp crate cargo` selects the checked-in
plan, unit2nix IFD, separate producers, shared producer, `buildRustPackage`,
crate2nix, and cargo2nix, respectively. The runner checks behavior and records
unsupported or failed routes in `config.json`; it does not time failures as
successful builds. In particular, old checked-in plans are not a static
baseline for workloads where they lack the selected binary features.

`ripgrep-pcre2` is a reproducibility check as well as a workload: in the
initial smoke run, both `brp` and `shared` built successfully but failed the
reference identity gate. Do not include those timings as passing samples.

Preparation realizes sources and runs untimed reference builds. It records
comparator generator times separately, checks that generation did not change
`Cargo.lock`, and creates one seed with toolchains and inputs but no measured
outputs. `cold` clones the seed per trial, disables substitution, rotates
run order, checks output paths, binary and NAR hashes, and crate derivation
bytes against the reference, and writes raw Nix events and block deltas.
First-crate time is a Nix build-start timestamp. `maxRssKiB` is the Linux
`wait4` process resource-usage value, not summed RSS across concurrent builds.
Use `--blocks 1` for a smoke run; `--keep-stores` retains each trial's store.

## Developer rebuilds

```sh
python3 -B experiments/lifecycle/edits.py "$work/edits" --blocks 5
python3 -B experiments/rebuild-comparison/run.py "$work/tool-rebuilds"
```

The local fixture isolates no-op, binary-only, shared-library, and
feature-selection invalidation with explicit expected rebuild sets. The
existing two-app rebuild runner compares no-op and source-only edits across
unit2nix, crate2nix and cargo2nix, with unchanged ripgrep as a control.

## Signed delivery and worker reuse

Use a prepared batch with `ifd` and `shared` coverage. Signature enforcement
and no builders apply to cache consumers; preparation uses a disposable signing
key and private stores. Keep cache publication, graph preparation, worker
seed cloning, and job realization as separate costs. Treat loopback HTTP as
a local request-count and transfer control, not as a remote-network result.

```sh
python3 -B experiments/lifecycle/cache.py "$work/cache" \
  --prepared "$work/batch-2" --count 2 --layout equal --blocks 5
```

`--layout equal` compares matching wrappers and runtime closures; `native`
retains the distinct normal layouts. The static worker baseline fetches a
known artifact path. Runtime-only by-installable attempts for both routes
are diagnostic and failed in the smoke: the runtime closure alone did not
provide the planner inputs needed to resolve the installable. The shared
dynamic by-installable arm uses the full signed graph cache.
The cache measures worker-job prefixes of 1, 2, 4, and 8, and charges the
one-time signed fetch, seed archive packing, transfer, and installation to
that arm. Use `--blocks 1 --worker-jobs 1` for a smoke test. Requests,
published and transferred bytes, and outcomes are in `result.json` and
per-trial evidence.

To pair graph-prefetched compilation with shared graph regeneration:

```sh
python3 -B experiments/lifecycle/run.py cold "$work/batch-2" \
  --routes shared --graph-seed "$work/cache/graph-seed" \
  --results "$work/prefetched" --blocks 5
```

The seed has no compiled crate or app outputs. The cold timer excludes
prefetch; account for that cost from the cache evidence separately.

### Refresh an existing worker after a source edit

Create a unified patch against the checkout, for example a one-line edit
under `sample_workspace/` that preserves expected CLI behavior. This
does not edit the checkout. Use the same workload as the previous run:

```sh
python3 -B experiments/lifecycle/run.py prepare "$work/revision" \
  --workload batch-2 --routes ifd shared --source-patch /absolute/path/edit.patch
python3 -B experiments/lifecycle/cache.py "$work/refresh" \
  --prepared "$work/revision" --count 2 --layout equal \
  --refresh-from "$work/cache" --worker-jobs 1
```

The refresh imports new prepared inputs at the seed assembler (a separately
logged local copy), fetches the new signed graph, and distributes only store
objects absent from the old worker plus the updated store database. It checks
same-path derivation bytes and realizes the revised installable on the refreshed
worker without local builds. Old graph objects remain registered; this does
not measure garbage collection or WAN transfer.
