# Fan-out: independent dynamic Cargo graphs

This opt-in x86_64 Linux experiment compares a **single aggregate build** of 1, 2, or 4 independently planned applications. The fixed order is sample workspace, ripgrep, fd, bat. Both routes use the same `auto.nix` planning derivations and replay expressions. IFD imports the plans during evaluation; the dynamic route exposes one `outputOf` edge per workspace. This measures fan-out, not one large graph or a chain of generated dependencies.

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
nix build "${args[@]}" --no-link --print-out-paths ifd dynamic > "$work/reference"
nix derivation show --recursive "${args[@]}" ifd > "$work/ifd.graph"
nix derivation show --recursive "${args[@]}" producers.sample producers.ripgrep producers.fd producers.bat > "$work/producers.graph"
nix flake archive --json "path:$snapshot" > "$work/inputs.json"
mapfile -t pins < <(jq -r '.. | objects | .path // empty' "$work/inputs.json" "$work/sources.json"; jq -r '.[]' "$work/sources.json")
seed=()
for pin in "${pins[@]}"; do seed+=(--source "$pin"); done
python3 "$bench/seed.py" "$work/base" "$work/seed.paths" --graph "$work/ifd.graph" --graph "$work/producers.graph" "${seed[@]}"
```

Use a different private store cloned from `base` for **each** timed run. The seed includes source archives, vendor inputs, and toolchain closures but not plans, producers, fixture Rust outputs, or aggregates. For a cold pair:

```bash
for route in ifd dynamic; do
  cp -a --reflink=auto "$work/base" "$work/$route-store"
  python3 "$bench/measure.py" "$snapshot" "$work/sources.json" "$work/$route-cold" \
    --store "local?root=$work/$route-store" --route "$route" --count 4
done
```

Alternate order across repeats. Use `--mode eval` on a separate seed copy to measure time to an aggregate `drvPath`; IFD can realize plans in this step. `firstCrateSeconds` is the first Nix build-start event for a Rust crate, not the first rustc invocation. A null value means no such event was observed. Warm repetitions can use the completed trial store. For cache-only probes, export the running closure to a local `file://` cache and use `--mode cache-only --cache PATH` with a fresh seed copy. Seed plans for the IFD route, or include them in the cache deliberately and label that condition. The probe disables builds and does not change Nix's global trust settings.

Check correctness separately: compare each producer's emitted `.drv` to `ifdGraphs.<app>.drvPath`, and compare bytes and smoke-test the binaries in both aggregate outputs. The outer aggregate names differ intentionally. Keep raw `command.json`, `events.jsonl`, `result.json`, source identities, and route output paths with each sample.
