# Dynamic unit2nix planning experiment

This experiment admits only `sample_workspace` on x86_64 Linux. It does not
change either checked-in plans or the standard IFD builder. Both routes use
the same vendored Cargo planning derivation and the same per-crate replay
expression. The dynamic producer instantiates that expression during
realization and emits a text-addressed `.drv`; the dynamic result realizes its
`out` using `builtins.outputOf`. The IFD route reads the plan during evaluation.

Run from the repository root with Nix client and local daemon 2.36.0.
The repository lock pins nixpkgs (including Nix 2.34.6 in the producer) and
the CLI's Cargo toolchain. The daemon needs `recursive-nix`,
`dynamic-derivations`, and `ca-derivations` enabled. Do not enable these globally
just to use unit2nix.

```bash
expr=experiments/dynamic-plan/default.nix
common=(--impure --option builders '')
no_ifd=(--option allow-import-from-derivation false)
time nix eval "${common[@]}" "${no_ifd[@]}" --raw -f "$expr" dynamic.drvPath
plan=$(nix build "${common[@]}" "${no_ifd[@]}" --no-link --print-out-paths -f "$expr" plan)
producer=$(nix build "${common[@]}" "${no_ifd[@]}" --no-link --print-out-paths -f "$expr" producer)
nix derivation show --recursive "$producer" > /tmp/unit2nix-dynamic-graph.json
printf 'plan=%s\nproducer=%s\n' "$plan" "$producer"
dynamic=$(nix build "${common[@]}" "${no_ifd[@]}" --no-link --print-out-paths -f "$expr" dynamic)
ifd=$(nix build "${common[@]}" --no-link --print-out-paths -f "$expr" ifd)
diff -u <("$dynamic/bin/sample-bin") <("$ifd/bin/sample-bin")
```

Missing feature support or failed realization is a failed run, not a fallback.
The producer limits its input size and crate count and bounds its evaluator.
Use `--timeout` and `--max-jobs` to bound the outer build as well. Both routes
intentionally share store entries; measure cold runs in separate clean stores
and label warm runs instead of interpreting them as cold comparisons.

**Decision: keep this opt-in.** Equal output for this fixture is not a
performance result or proof of configured-unit equivalence. Nix 2.36 reports
that querying missing paths for dynamic outputs is not implemented; don't
assume the same substitution or scheduling behavior as ordinary derivations.
The Cargo configured-context replay in `tests/configured-context` is a separate
oracle, not a result inferred from the two Nix routes sharing a planner.

See [the experiment results](results.md) for raw timings, failure controls,
and the conditions for reconsidering adoption.
