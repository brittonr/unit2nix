# Dynamic planner decision

**Do not promote to a supported route.** Keep the experiment opt-in; leave the checked-in-plan and IFD routes unchanged. The sample shows that evaluation can finish without realizing the plan and that the result is correct for that fixture. It does not establish a production performance or compatibility guarantee.

## Pin and method

- Repository `d23412f1f357d73fd1918fddb6547c69edabaf5d`, archived to `/nix/store/d9gawyj4wwgkkgr802swksh5s17gcnm9-source`. Its `flake.lock` pins nixpkgs, rust-overlay, and the nightly 2026-04-18 planner toolchain. Nix client/store 2.36.0; nested evaluator 2.34.6.
- AMD Ryzen 9 9950X3D, x86_64 Linux. Local builders only, up to four jobs and four cores per job. `measure.sh` runs both routes against a Git-revision store snapshot and saves command output and raw wall-clock times. The warm runs use the existing daemon store after both routes have been realized. `eval` is time to `drvPath`; `total` includes a fresh evaluation and realization. These are commands on an impure experiment entrypoint, not timings of a downstream flake evaluation cache.
- Cold trials use copies of a private seed store with toolchain and fixed source inputs present but plan, producer, and crate outputs absent. Plan-warm trials start from a seeded plan and producer, with crate outputs absent. Seeding is outside the timer; there is no remote fetch timing in these trials. Initial seed attempts missing development or compiler outputs were excluded, not treated as cold runs.

## Measurements (seconds)

| Store state | Stage | IFD raw | Dynamic raw |
|---|---|---|---|
| Warm | Evaluate to `drvPath` | 1.674, 1.304, 1.194, 2.076, 1.298 | 1.089, 0.988, 1.043, 1.038, 1.027 |
| Warm | End to end | 1.413, 1.279, 1.230, 1.907, 1.558 | 1.014, 1.087, 1.202, 1.017, 1.033 |
| Cold | End to end | 24.482 | 34.342 |
| Plan-warm | End to end | 22.113 | 28.371 |

Cold and plan-warm rows are small samples, not latency distributions. Both
matched pairs favored IFD end to end despite the warm no-op advantage for
dynamic. A second dynamic cold sample took 36.472 s.

In a separate private store, the shared plan (including local vendoring link construction) took 2.426 s. The dynamic producer alone, with the plan already present, took 11.394 s. Do not subtract independent wall-clock samples to infer compiler time.

## Equivalence and controls

- Adding an unrelated checkout file changed the planner derivation, but replay against the modified snapshot preserved every crate derivation. Editing only `sample-lib/src/lib.rs` changed exactly the `sample-lib` and `sample-bin` crate derivations. These are derivation identity checks, not counted builds.
- Lowering the producer crate limit from 64 to 4 rejected the 15-crate plan before emitting a derivation.
- Dynamic realization succeeded with IFD disabled. The IFD and dynamic binaries emitted the same three lines as the previously executed pinned Cargo sample. The text-addressed producer output and the ordinary IFD `.drv` were byte-for-byte identical (SHA-256 `da29eea7cc0ffe7d7375d0f53af80d97ff060b97957ef8e113be06805c52deb7`). Replaying from the stored snapshot and plan with `HOME=/nonexistent` and no `CARGO_HOME` produced the same ordinary derivation path. Plan SHA-256: `57abcb4704f7580ec96032feb4c3ba0ae72e04e1be047822a7b8461bf136352d`.
- Disabling `dynamic-derivations` stopped evaluation. A stale lock hash stopped replay. Removing `sample-bin`'s `sample_lib` edge made the Rust build fail with unresolved import; successful instantiation alone would not have proven equivalence. Planner identity and planning-option changes each changed the plan `.drv` path.
- An unsigned local binary cache contained both final outputs. With local and remote builds disabled, the dynamic route could not obtain its producer `.drv` from the cache, despite an already-realized IFD sample and a cached dynamic result. This was a command-level substitution failure, not just the query-missing warning.
- The prior Cargo differential tests in `tests/configured-context` are a separate oracle for host/runtime/test separation. This pilot did not run that fixture through the dynamic producer.

Reconsider promotion when a real consumer needs automatic planning without IFD, or when a larger, fixed workspace shows a meaningful realization-time benefit and a separately seeded cache can substitute the intended outputs. Retest on a compatible Nix cohort before making a support commitment.
