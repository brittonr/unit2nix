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

## Optimization experiments

Compare the shared producer with its minimal-shell variant. Both use
the same recursive Nix replay and native derivation writer. The outer
producer and installable store paths differ; the emitted `.drv` bytes,
app/crate paths, final wrapper NAR, runtime closure and executables must match.

```sh
cp -R sample_workspace "$work/sample-base"
cp -R "$work/sample-base" "$work/sample-edit"
printf '\n// Source edit control.\n' >> "$work/sample-edit/sample-lib/src/lib.rs"
python3 -B experiments/lifecycle/run.py prepare "$work/producer" \
  --workload batch-2 --routes shared shared-lean --sample-source "$work/sample-base"
python3 -B experiments/lifecycle/run.py prepare "$work/producer-edit" \
  --workload batch-2 --routes shared shared-lean --sample-source "$work/sample-edit" \
  --edit-from "$work/producer"
python3 -B experiments/lifecycle/run.py cold "$work/producer" --blocks 5
python3 -B experiments/lifecycle/run.py cold "$work/producer-edit" --blocks 5
```

The edit arm primes both unedited routes in the same private seed, outside
the timer. Only sample crates may rebuild. For untimed diagnostics, add
`--arg profileProducer true -L` when building `sharedProducer` directly.

```sh
python3 -B experiments/lifecycle/cache.py "$work/provisioning" \
  --prepared "$work/batch-2" --count 2 --blocks 5 --compare-provisioning \
  --reuse-publication "$work/cache"
```

This compares archive provisioning, direct signed Nix import, and on-demand
realization from the same prepared base. Setup and delivery costs are charged
to the 1/2/4/8-job prefixes; store staging and trial reset are not. The two
prefetch arms must produce the same graph inventory and verify the producer
offline. The import arm does not transfer a database snapshot.

`python3 -B experiments/plan-input-reuse/probe.py` checks plan reuse in a
three-crate fixture. It verifies invalidation and replay parity, not speed.
The projection deliberately accepts only the fixture's workspace grammar;
unrecognized inputs fall back to full-source planning.

### Results and decisions

The lean producer passed five cold and five warm source-edit pairs with exact
payloads. It did not clear the runnable-time gate: median paired savings
(control minus lean) were **−17.40 s** cold (mean −15.99 s, SE 12.93 s) and
**1.89 s** after a source edit (mean 4.27 s, SE 3.23 s). Keep it opt-in. The
instrumented producer spent 3.78–4.65 s in the recursive command, which
includes evaluation and store registration; the plan guards took under 10 ms.
A separate warm-host probe measured median startup at 38 ms, a lazy import
forcing selected package roots at 1.00 s, and full replay at 1.77 s. These
diagnostic probes do not partition replay or establish additive costs. The
lean variant retains the nixpkgs evaluator; it does not test a pre-resolved
package context.

The projection probe passed all six edit cases and rejected five unsupported
input shapes. The body edit reused the planner and changed only `app-a`;
ordinary and projected replay emitted identical crate derivations. A separate
ten-pair, plan-only probe including source staging saved a median **0.11 s**
per edit (range −0.82 to +0.56 s). This is an invalidation proof for the fixture,
not a demonstrated general-purpose speedup.

Direct signed import passed all five blocks at each of the one- and
two-workspace sizes. At eight jobs its median totals were 17.12 s and
14.35 s, versus 20.88 s and 14.59 s for archive provisioning and 32.47 s
and 29.95 s on demand. Relative to archive provisioning it cut bytes by
51% and 12%. It beat on-demand delivery in every block at four jobs, but
did not consistently improve the archive's two-job break-even. Prefer
direct import for this CI experiment to avoid distributing the worker
database, not because of a large independent latency win over the archive.
These data are loopback results, with shared-host contention and no new
four-workspace coverage.

### Refresh without a database archive

Use the old cache with its retained `graph-seed`, the changed prepared
revision, and that revision's signed publication:

```sh
python3 -B experiments/lifecycle/refresh.py "$work/refresh-paired" \
  --previous "$work/cache" --prepared "$work/revision" \
  --publication "$work/refresh" --blocks 5
```

Both arms start from the same old worker inventory. The archive arm stages
changed inputs in the assembler and distributes the resulting delta and
database. The signed-import arm fetches the changed inputs and graph from
signed caches and registers them through Nix on the worker. Publisher work,
base clones, and verification are outside the refresh timer.

Five paired two-workspace refreshes passed inventory equality, offline
producer resolution, and exact cache-only delivery. Both retained 48
unchanged derivations. Direct import cut the median refresh payload from
1,712,229 to 302,984 bytes (82% fewer) while increasing HTTP requests from
12 to 20. The median paired saving was 0.23 s (mean 0.25 s, SE 0.33 s).
This establishes a byte reduction, not a reliable latency win on loopback
or a WAN result.

### Bundle signed cache objects into one transfer

Add `--bundle --delay-ms 0 --delay-ms 25 --delay-ms 100` to the
refresh command to compare archive, direct import, first-use bundle and
reused bundle within each block. Bundle assembly walks the published narinfo
reference closure and includes the signed producer trace. It does not need
a discovery refresh. The bundle is keyed to the old inventory and both
producer identities; a worker rechecks the key and archive digest before
locally importing the original signed objects. No store database or
compiled outputs are bundled. If the bundle cannot be used, the worker
checks the old producer, discards any partial trial registrations by cloning
the preserved seed, and retries through direct signed import.

First use charges manifest assembly and packing. Both bundle arms charge
admission, download, unpack and import. `runnableSeconds` adds cache-only
runtime realization; publication, seed clone and identity verification are
outside the timer.

Each delay profile injects a fixed pause before each origin HTTP response;
requests can overlap. It is not an RTT or bandwidth model. The archive arm
also uses the delay for the assembler's graph requests. Runtime delivery is
verified separately without injected delay.

In the earlier discovery-based Lattice run `0` (`unit2nix-refresh-bundle`), all 27 arms passed exact
inventory and runtime checks (three blocks at each delay). The bundle used
one origin request and 305,798 bytes versus 20 requests and 302,984 bytes
for direct import. Its median paired saving over direct import was 0.00 s,
0.46 s, and 1.44 s at the 0, 25, and 100 ms response delays, respectively.
The bundle is an opt-in experiment for a known seed inventory, not a general
replacement for direct substitution.

### Metadata bundle on two hosts

The metadata walk selected the same 15 cache objects as the discovery-based
bundle for the two-workspace fixture. Lattice workflow
`unit2nix-metadata-two-host`, run `1`, used an SSH-forwarded HTTP origin on
aspen1 and a worker on britton-desktop. All 20 trials passed without fallback.
Median time to runnable output was 4.59 s for direct import, 4.86 s for
first use, and 4.25 s for reuse. First use includes fresh assembly, packing,
and staging the bundle at the origin. It saved a median 0.40 s within pairs,
but lost two of five pairs; reuse also lost two. Keep bundling opt-in: the
one-request refresh is reproducible, but this link did not establish a
stable latency win.

Lattice `unit2nix-metadata-fault-retry`, run `0` in a separate database,
verified stale seed, truncated archive, and omitted signed producer trace.
In each case the old producer resolved offline and direct signed fallback
delivered the exact new runtime. The missing trace left partial registrations;
restoring the original seed before retry also restored exact inventory parity.
The attempted ChaosControl VM extension stopped at a boot watchdog before
workload assertions. The recovery results here are host evidence, not VM
or replay evidence.
