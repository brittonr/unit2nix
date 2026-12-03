# Fan-out: independent dynamic Cargo graphs

This opt-in x86_64 Linux experiment compares a **single aggregate build** of 1, 2, or 4 independently planned applications. The fixed order is sample workspace, ripgrep, fd, bat. All routes use the same `auto.nix` planners and per-app replay. `ifd` imports the plans during outer evaluation; `dynamic` runs one recursive evaluator per workspace; `shared` waits for all plans, uses one recursive evaluator with one nixpkgs import, and exposes the resulting aggregate through `outputOf` and a final symlink derivation.

Use Nix 2.36.0 with `dynamic-derivations`, `ca-derivations`, and `recursive-nix`. Pin an immutable repository snapshot and realize the fixed upstream sources **before** setting the timer. Otherwise fetching `Cargo.lock` itself can introduce IFD. From the repository root, using Bash:

```bash
snapshot=$(nix store add --mode nar --name source .) # run on a clean checkout
work=$(mktemp -d)
bench=experiments/dynamic-fanout
expr="$snapshot/$bench/default.nix"
for app in ripgrep fd bat; do
  nix build --impure --no-link --print-out-paths -f "$expr" "sources.$app" > "$work/$app.src"
done
jq -n --arg rg "$(cat "$work/ripgrep.src")" --arg fd "$(cat "$work/fd.src")" --arg bat "$(cat "$work/bat.src")" \
  '{ripgrep:$rg,fd:$fd,bat:$bat}' > "$work/sources.json"
args=(--impure -f "$expr" --argstr sourceManifest "$work/sources.json")
nix build "${args[@]}" --no-link --print-out-paths ifd dynamic shared > "$work/reference"
nix derivation show --recursive "${args[@]}" ifd > "$work/ifd.graph"
nix derivation show --recursive "${args[@]}" producers.sample producers.ripgrep producers.fd producers.bat sharedProducer > "$work/producers.graph"
nix flake archive --json "path:$snapshot" > "$work/inputs.json"
mapfile -t pins < <(jq -r '.. | objects | .path // empty' "$work/inputs.json" "$work/sources.json"; jq -r '.[]' "$work/sources.json")
seed=()
for pin in "${pins[@]}"; do seed+=(--source "$pin"); done
python3 "$bench/seed.py" "$work/base" "$work/seed.paths" --graph "$work/ifd.graph" --graph "$work/producers.graph" "${seed[@]}"
nix path-info --store "local?root=$work/base" --all | LC_ALL=C sort > "$work/base.valid-paths"
```

Use a different private store cloned from `base` for **each** timed run. The seed includes source archives, vendor inputs, and toolchain closures but not plans, producers, fixture Rust outputs, or aggregates. For one matched set:

```bash
for route in ifd dynamic shared; do
  cp -a --reflink=auto "$work/base" "$work/$route-store"
  python3 "$bench/measure.py" "$snapshot" "$work/sources.json" "$work/$route-cold" \
    --store "local?root=$work/$route-store" --seed-paths "$work/base.valid-paths" --route "$route" --count 4
done
```

Alternate order across repeats. Use `--mode eval` on a separate seed copy to measure time to an aggregate `drvPath`; IFD can realize plans in this step. `firstCrateSeconds` is the first Nix build-start event for a Rust crate, not the first rustc invocation. A null value means no such event was observed. Warm repetitions can use the completed trial store. For cache-only probes, export the running closure to a local `file://` cache and use `--mode cache-only --cache PATH` with a fresh seed copy. Seed plans for the IFD route, or include them in the cache deliberately and label that condition. The probe disables builds and does not change Nix's global trust settings.

Check correctness separately: compare each separate producer's emitted `.drv` and the matching reference of the shared producer's emitted aggregate (`nix-store -q --references`) to `ifdGraphs.<app>.drvPath`. Compare bytes and smoke-test all four binaries in all three outputs. Keep raw `command.json`, `events.jsonl`, `result.json`, source identities, and route output paths with each sample.

Run `bash experiments/dynamic-fanout/cache-control.sh` for a conventional input-addressed positive control. It tests known-path transfer and installable substitution in separate fresh stores with no builders, using only a local file cache.

## Repeatable rebuild comparison

From the repository root, run the two-workspace no-op and one-line edit
benchmark against unit2nix (static and shared dynamic), crate2nix, and
cargo2nix:

```bash
work=$(mktemp -d)
python3 experiments/rebuild-comparison/run.py "$work/results"
```

Requires x86_64 Linux, Nix 2.36.0 with `nix-command`, `flakes`,
`ca-derivations`, `dynamic-derivations`, and `recursive-nix`, Python 3.9+,
Git, tar, network access for setup, and space for independent Nix stores.
Use a new evidence directory outside the checkout. The runner freezes
the current Git commit, obtains ripgrep and the pinned generators, checks
the lockfiles, and warms each route in its own store. Setup is not timed.
Timed trials disable substitution, remote builders, and IFD. CPU affinity
is inherited from the caller; use `taskset` if CPU placement matters.

Defaults are three no-op and two edited runs per route, eight jobs and
two cores per job. Use `--noop-runs 1 --edit-runs 1` for a smoke run.
The runner retains setup logs, path manifests, original and edited
output identities, and per-trial raw Nix events. It rejects builds in
no-op trials and any ripgrep rebuild or binary change in edited trials.
Reports are written to `measure-*/summary.txt` and `measure-*/results.json`
under the evidence directory. To rerun the timed trials without repeating
setup, run `python3 experiments/rebuild-comparison/measure.py "$work/results"`
with the same job and core settings. This creates a new evidence subdirectory
and leaves the original warm stores unchanged.
See [results.md](results.md) for the original comparison.
