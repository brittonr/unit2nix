# unit2nix

Per-crate Nix builds from Cargo's unit graph.

On a 457-crate workspace:

| What changed | unit2nix rebuilds | Crane rebuilds |
|---|---|---|
| Edit a local crate | 31 | 457 |
| Bump `serde` | 133 | 457 |
| Bump `tokio` | 70 | 457 |
| Bump a leaf dep | 41 | 457 |

## How it works

```
cargo build --unit-graph ─┐
cargo metadata ───────────┼─→ unit2nix ─→ build-plan.json
Cargo.lock checksums ─────┤
nix-prefetch-git ─────────┘   (git deps only)
```

The Nix side reads the JSON and calls `buildRustCrate` for each crate.

## Quick start

```bash
nix flake init -t github:brittonr/unit2nix
nix run github:brittonr/unit2nix
nix build
```

Regenerate the plan when `Cargo.toml` or `Cargo.lock` changes. Nix checks the
lockfile hash and, for newly generated plans, the hashes of the workspace-local
manifests recorded by Cargo. Older plans only check the lockfile.

## Flake integration

### Manual mode (checked-in JSON, no IFD)

```nix
{
  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
    unit2nix.url = "github:brittonr/unit2nix";
  };

  outputs = { nixpkgs, unit2nix, ... }:
    let
      pkgs = nixpkgs.legacyPackages.x86_64-linux;
      ws = unit2nix.lib.x86_64-linux.buildFromUnitGraph {
        inherit pkgs;
        src = ./.;
        resolvedJson = ./build-plan.json;
      };
    in {
      packages.x86_64-linux.default = ws.workspaceMembers."my-crate".build;
    };
}
```

### Auto mode (IFD, nothing checked in)

```nix
ws = unit2nix.lib.x86_64-linux.buildFromUnitGraphAuto {
  inherit pkgs;
  src = ./.;
};
```

Plan is generated at eval time via [import-from-derivation](https://nix.dev/manual/nix/latest/language/import-from-derivation). Works everywhere except Hydra.

For native `x86_64-linux` builds only, set `dynamic = true` to generate and
replay the plan during realization. This experimental mode exposes only
`ws.allWorkspaceMembers`; use the default IFD route for individual member,
test, or Clippy outputs. It re-imports stock nixpkgs from `pkgs.path`, so use
unmodified nixpkgs build packages rather than custom crate builders or overlays.
The workspace source and lockfile must be available at evaluation time.

The flag requires Nix 2.36.0 with `dynamic-derivations`, `ca-derivations`, and
`recursive-nix` enabled, plus Nix 2.34.6 in the pinned package set for recursive
evaluation. Dynamic outputs may not substitute from a binary cache. This is
opt-in; the ordinary auto builder still uses IFD.

### Native plugin (trusted projects only)

The optional native plugin runs Cargo during evaluation with the evaluator's privileges, outside the Nix build sandbox. Do not enable it when evaluating untrusted flakes. Prefer checked-in plans, or sandboxed IFD where permitted. See [the native plugin trust model](docs/plugin-trust.md).

### flake-parts

```nix
{
  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
    flake-parts.url = "github:hercules-ci/flake-parts";
    unit2nix.url = "github:brittonr/unit2nix";
  };

  outputs = inputs@{ flake-parts, ... }:
    flake-parts.lib.mkFlake { inherit inputs; } {
      imports = [ inputs.unit2nix.flakeModules.default ];
      systems = [ "x86_64-linux" "aarch64-linux" ];

      unit2nix = {
        enable = true;
        src = ./.;
        resolvedJson = ./build-plan.json;  # null for auto mode
        defaultPackage = "my-bin";
      };
    };
}
```

In checked-in-plan mode, run `nix run .#update-plan` from the consumer flake
root. It forces regeneration at the checkout-relative `unit2nix.resolvedJson`
path. Pass options after `--`; use `--manifest-path` for a nested workspace.

### Overlay

```nix
pkgs = import nixpkgs {
  system = "x86_64-linux";
  overlays = [ unit2nix.overlays.default ];
};
ws = pkgs.unit2nix.buildFromUnitGraph {
  src = ./.;
  resolvedJson = ./build-plan.json;
};
```

## Return value

Both `buildFromUnitGraph` and `buildFromUnitGraphAuto` return:

| Attribute | Description |
|---|---|
| `workspaceMembers.<name>.build` | Built workspace member |
| `rootCrate.build` | Root package (single-package projects) |
| `allWorkspaceMembers` | `symlinkJoin` of all members |
| `test.workspaceMembers.<name>.build` | Workspace member built from an isolated per-member test graph |
| `test.allWorkspaceMembers` | `symlinkJoin` of per-member test builds |
| `test.check.<name>` | `#[test]` runner built from the same per-member test graph (requires `--include-dev` or `--workspace`) |
| `clippy.allWorkspaceMembers` | Clippy all members |
| `builtCrates.crates.<pkgId>` | Every crate derivation by package ID |

## `-sys` crate overrides

`ring`, `openssl-sys`, `libgit2-sys`, `tikv-jemalloc-sys`, and other common `-sys` crates are handled by built-in overrides plus nixpkgs' `defaultCrateOverrides`. Run `unit2nix --check-overrides` to see what's covered.

For project-specific crates:

```nix
buildFromUnitGraph {
  inherit pkgs src;
  resolvedJson = ./build-plan.json;
  extraCrateOverrides = {
    my-custom-sys = attrs: {
      nativeBuildInputs = [ pkgs.pkg-config ];
      buildInputs = [ pkgs.some-library ];
    };
  };
}
```

## Cross-compilation

Cargo resolves different dep trees per target, so each target gets its own plan:

```bash
unit2nix --target aarch64-unknown-linux-gnu -o build-plan-aarch64.json
```

```nix
buildFromUnitGraph {
  pkgs = pkgs.pkgsCross.aarch64-multiplatform;
  src = ./.;
  resolvedJson = ./build-plan-aarch64.json;
}
```

## Testing

For workspaces, use `--workspace` to capture dev-dependencies for **all** members:

```bash
cargo unit2nix --workspace
nix build .#test.check.my-crate
```

Test outputs use per-member test graphs, keeping dev-dependency cycles local
to the selected member. New plans also keep Cargo's normal build features
and edges separate from test configuration. Regenerate older plans to get
that isolation. `test.check` fails if it finds no test binary and runs each
binary from its crate directory.

For single-crate projects, `--include-dev` is sufficient:

```bash
cargo unit2nix --include-dev
nix build .#test.check.my-crate
```

Fast Rust-side CLI integration coverage lives in `tests/cli.rs`. It exercises
real `unit2nix` and `cargo-unit2nix` binaries against `sample_workspace`,
covering build-plan generation, `--stdout`, `--workspace`, `--members`,
`--check-overrides --json`, fingerprint skips, fast flag validation, and the
user-visible `--build-std` path on a minimal `#![no_std]` fixture.

## Git dependencies

Git dependencies need two independent fixed-output hashes. `crate-hashes.json`
contains the source-tree hash consumed by the build plan (`nix-prefetch-git
--url <url> --rev <full-commit> --fetch-submodules | jq -r .sha256`); do **not**
pass `--leave-dotGit`. Auto mode additionally needs `git-object-hashes.json`
in the workspace root for Cargo's exact-revision Git cache:

```json
{
  "https://github.com/user/repo.git?rev=<full-commit>#crate-name@1.0.0": "sha256-..."
}
```

Use a key from `crate-hashes.json` for each Git repository in the object map,
matching the **effective Cargo.lock URL** and revision. Multiple crates from
one repository share one object hash; conflicting entries are rejected.
To determine the Git-object hash, put
`sha256-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=` in
`git-object-hashes.json` and build the auto-mode derivation. Nix reports the
actual hash in its fixed-output mismatch; replace the placeholder and rebuild.
This fetch stores only the commit and its tree as canonical loose Git objects
with a shallow boundary. A raw `nix-prefetch-git --leave-dotGit` hash is not
interchangeable: Git refs, hooks and pack files change across fetches.

For source-tree hashes in `crate-hashes.json`, prefer full commit IDs. A commit
prefix of at least seven hexadecimal digits is accepted only when it identifies
one revision for that URL. A legacy key without a revision applies only when
the plan uses that URL at exactly one revision.

An out-of-workspace Git path dependency can use its `origin` when the crate's
subtree is clean and a locally cached `origin` tracking branch contains `HEAD`.
This is an offline check; refresh tracking refs if needed. For a dirty or
unpublished dependency, use `externalSources` to supply the intended source.

## CLI

```
unit2nix [OPTIONS]

  --manifest-path <PATH>    Path to Cargo.toml [default: ./Cargo.toml]
  --features <FEATURES>     Comma-separated features to enable
  --all-features            Enable all features
  --no-default-features     Disable default features
  --bin <NAME>              Build a specific binary target
  -p, --package <NAME>      Build a specific package
  --members <NAMES>         Workspace members to include (comma-separated)
  --target <TRIPLE>         Cross-compilation target
  --include-dev             Include dev-dependencies (for nix test support)
  --workspace               Resolve all workspace members + dev-deps (implies --include-dev)
  -o, --output <FILE>       Output file [default: build-plan.json]
  --stdout                  Write to stdout
  --force                   Regenerate even if inputs haven't changed
  --check-overrides         Report -sys crate override coverage
  --json                    Machine-readable output (with --check-overrides)
  --no-check                Skip override check after generation
```

Also available as `cargo unit2nix`.

## vs crate2nix

| | unit2nix | crate2nix |
|---|---|---|
| Resolver | Cargo itself (unit graph) | Reimplemented in Rust |
| Platform filtering | Cargo does it | `cfg()` evaluator in Nix |
| Cross-compilation | One JSON per target | One JSON, filtered at eval |
| Stability | Nightly (needs `--unit-graph`) | Stable Rust |

unit2nix requires nightly Cargo for `--unit-graph`. The Nix-packaged CLI,
plugin, and auto planner default to a pinned nightly. This does not switch
ordinary crate builds from the nixpkgs compiler. For an explicit CLI override,
point both `CARGO` and `RUSTC` at executables from the same nightly toolchain.

The CLI reuses a plan only if its fingerprint still matches. The fingerprint
covers the Cargo and compiler identities, lockfile, manifests, `crate-hashes.json`,
and planning options (including `--no-locked`). It also covers toolchain selection
files and Cargo configuration discovered from the **invocation directory**, its
ancestors, and `CARGO_HOME`. When a relevant input cannot be tracked, such as
an arbitrary compiler wrapper or a local registry, the CLI regenerates instead
of reporting the old plan as current. Use `--force` to regenerate explicitly.

## Tested on

| Project | Crates | Notes |
|---|---|---|
| [ripgrep](https://github.com/BurntSushi/ripgrep) | 34 | Pure Rust, zero overrides |
| [fd](https://github.com/sharkdp/fd) | 59 | jemalloc covered by built-ins |
| [bat](https://github.com/sharkdp/bat) | 168 | libgit2, libz, onig auto-covered |
| [nushell](https://github.com/nushell/nushell) | 519 | sqlite, ring auto-covered |
| Private workspace | 457 | Production build |

## Development

```bash
cargo test           # unit tests
nix flake check      # sample builds, clippy, overlay/module smoke tests,
                     # override coverage, fd/bat/ripgrep/nushell validation,
                     # cross-compilation, NixOS VM integration tests
```

## Requirements

- Nightly Rust (`--unit-graph` is unstable)
- Nix with flakes

## License

MIT
