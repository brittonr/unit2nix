# Overriding -sys crates

Most common -sys crates work out of the box. unit2nix ships built-in overrides for popular crates like `ring`, `tikv-jemalloc-sys`, and `onig_sys`, and inherits nixpkgs' overrides for `openssl-sys`, `libgit2-sys`, `libz-sys`, and [~60 others](https://github.com/NixOS/nixpkgs/blob/master/pkgs/build-support/rust/default-crate-overrides.nix).

## Quick check

Before building, check if your project needs any overrides:

```bash
unit2nix --check-overrides -o build-plan.json
```

Example output:
```
Found 5 crate(s) with native link requirements:

  ✓ libgit2-sys                     links=git2                  (covered — needs pkg-config + libgit2)
  ✓ libz-sys                        links=z                     (covered — needs pkg-config + zlib)
  ✓ onig_sys                        links=onig                  (covered — needs pkg-config + oniguruma)
  ✓ prettyplease                    links=prettyplease02        (no override needed — Rust-internal)
  ✓ rayon-core                      links=rayon-core            (no override needed — Rust-internal)

Summary: 3 covered, 2 no-override-needed, 0 may need attention
```

The CLI uses an embedded registry, so its report is advisory: it does not inspect your nixpkgs revision or `extraCrateOverrides`. The unit2nix built-in names and Rust-internal exceptions are shared with the Nix builder through [`lib/crate-overrides.json`](../lib/crate-overrides.json). When adding a built-in to [`lib/crate-overrides.nix`](../lib/crate-overrides.nix), add a matching note in the JSON registry; Nix checks that the names match.

## Override hierarchy

unit2nix merges overrides in three layers:

| Layer | Source | What it covers |
|-------|--------|---------------|
| 1 | `pkgs.defaultCrateOverrides` | ~60 crates from nixpkgs (openssl-sys, libgit2-sys, etc.) |
| 2 | unit2nix built-ins | ring, tikv-jemalloc-sys, onig_sys, zstd-sys, etc. |
| 3 | `extraCrateOverrides` | Your project-specific overrides |

Later layers override earlier ones. You only need to write overrides for crates not covered by layers 1 and 2.

## Adding project-specific overrides

Use `extraCrateOverrides` for crates specific to your project:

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
};
```

The three fields you'll use most:

| Field | Purpose | Example |
|-------|---------|---------|
| `nativeBuildInputs` | Tools needed at build time (runs on host) | `pkg-config`, `cmake`, `protobuf` |
| `buildInputs` | Libraries needed at build + link time | `openssl.dev`, `zlib`, `libgit2` |
| Environment variables | Control build script behavior | `LIBGIT2_NO_VENDOR = "1"` |

## Full control with defaultCrateOverrides

If you need to replace the entire override stack (bypass both nixpkgs and unit2nix built-ins):

```nix
buildFromUnitGraph {
  inherit pkgs src;
  resolvedJson = ./build-plan.json;
  # Replaces ALL default overrides — you're fully in control
  defaultCrateOverrides = {
    my-sys = attrs: { buildInputs = [ pkgs.mylib ]; };
  };
};
```

> **Note:** When `defaultCrateOverrides` is provided, nixpkgs defaults and unit2nix built-ins are NOT applied. Use `extraCrateOverrides` instead unless you need full control.

## Built-in overrides reference

unit2nix ships overrides for these crates (in addition to nixpkgs' ~60):

| Crate | What it provides |
|-------|-----------------|
| `ring` | perl for build script assembly compilation |
| `tikv-jemalloc-sys` | make for vendored jemalloc build |
| `jemalloc-sys` | make for vendored jemalloc build |
| `onig_sys` | pkg-config + oniguruma |
| `librocksdb-sys` | cmake + rocksdb |
| `zstd-sys` | pkg-config + zstd, `LIBCLANG_PATH` for bindgen |
| `bzip2-sys` | pkg-config + bzip2 |
| `lzma-sys` | pkg-config + xz |
| `liblzma-sys` | pkg-config + xz |
| `clang-sys` | `LIBCLANG_PATH` pointing to libclang |

## Common override recipes

### openssl-sys
Covered by nixpkgs — no override needed.

### libgit2-sys
Covered by nixpkgs — no override needed.

### libz-sys
Covered by nixpkgs — no override needed.

### libsqlite3-sys
Covered by nixpkgs — no override needed.

### ring
Covered by unit2nix built-ins — no override needed.

> **Warning:** Do NOT set `RING_PREGENERATE_ASM = "1"`. That flag tells ring to *regenerate* assembly files, which fails when the source tarball's `pregenerated/` directory already exists.

### prost-build (protobuf)
Covered by nixpkgs — no override needed.

### Custom recipe template

For crates not covered by any default:

```nix
extraCrateOverrides = {
  the-sys-crate = attrs: {
    nativeBuildInputs = [ pkgs.pkg-config ];
    buildInputs = [ pkgs.the-library ];
    # Optional: env vars to control build script behavior
    THE_LIB_DIR = "${pkgs.the-library}/lib";
  };
};
```

## macOS-specific dependencies

The Darwin `stdenv` in current nixpkgs already provides the Apple SDK, including frameworks such as Security and SystemConfiguration. Crates that link those frameworks do not need individual framework packages in `buildInputs`.

If a crate needs an API not present in the default SDK, use a versioned SDK on Darwin only. For example, a crate that needs the macOS 15 SDK can use:

```nix
extraCrateOverrides = {
  my-crate = attrs: {
    buildInputs = pkgs.lib.optionals pkgs.stdenv.hostPlatform.isDarwin [
      pkgs.apple-sdk_15
    ];
  };
};
```

## Eval-time warnings

When a crate has a `links` field but no override is configured, unit2nix emits a trace warning during Nix evaluation:

```
unit2nix: WARNING — crate 'exotic-sys' has links="exotic" but no override found.
```

These warnings are advisory — they don't fail the build. Some crates with `links` fields (like `rayon-core`) are Rust-internal and never need native overrides. unit2nix suppresses warnings for known Rust-internal crates.

## Environment variables

Many `-sys` build scripts check environment variables:

| Variable | Effect |
|----------|--------|
| `OPENSSL_DIR` | Point to OpenSSL installation |
| `LIBGIT2_NO_VENDOR=1` | Use system libgit2 |
| `LIBZ_SYS_STATIC=0` | Use shared zlib |
| `SQLITE3_LIB_DIR` | Point to SQLite lib directory |
| `ROCKSDB_LIB_DIR` | Point to RocksDB lib directory |
| `PROTOC` | Path to protobuf compiler |

## Cargo env vars

unit2nix automatically sets `CARGO_CRATE_NAME` and `CARGO_CFG_FEATURE` for every crate build. If a crate needs other `CARGO_*` env vars:

```nix
extraCrateOverrides = {
  my-crate = attrs: {
    CARGO_BIN_NAME = "my-binary";
  };
};
```

## Troubleshooting

### "pkg-config not found" or "could not find library"

Add `pkg-config` to `nativeBuildInputs` and the library to `buildInputs`:

```nix
extraCrateOverrides = {
  the-sys-crate = attrs: {
    nativeBuildInputs = [ pkgs.pkg-config ];
    buildInputs = [ pkgs.the-library ];
  };
};
```

### "failed to run custom build command"

Check the crate's `build.rs` to see what it needs, then provide via overrides.

### Build works on Linux but fails on macOS

Check whether the crate needs a newer SDK or a higher deployment target. These are separate requirements: use a versioned SDK for newer APIs and `pkgs.darwinMinVersionHook` if the crate requires a newer minimum macOS version. See the [nixpkgs Darwin troubleshooting guide](https://nixos.org/manual/nixpkgs/unstable/#sec-darwin-troubleshooting).

### "linker cc not found" or linking errors

`buildRustCrate` provides a C compiler by default. If you still get errors, check that `pkg-config` is in `nativeBuildInputs` and the library provides a `.pc` file.

## Inspecting available overrides

```bash
# List nixpkgs built-in overrides
nix eval --expr 'builtins.attrNames (import <nixpkgs> {}).defaultCrateOverrides'

# List unit2nix built-in overrides
nix eval .#lib.x86_64-linux.crateOverrides --apply builtins.attrNames
```

## CI integration

### Automatic post-generation check

After writing a build plan, unit2nix automatically prints an override coverage summary. Use `--no-check` to suppress it in scripts:

```bash
unit2nix -o build-plan.json             # prints override summary
unit2nix -o build-plan.json --no-check  # silent
```

### Machine-readable JSON

For CI pipelines, use `--check-overrides --json`:

```bash
unit2nix --check-overrides --json -o build-plan.json
```

Output:
```json
{
  "total": 5,
  "covered": 3,
  "noOverrideNeeded": 2,
  "missing": 0,
  "crates": [...]
}
```

### Flake check

Add to your flake to catch override regressions in CI:

```nix
checks.overrides = pkgs.runCommand "check-overrides" {
  nativeBuildInputs = [ unit2nix pkgs.jq ];
} ''
  unit2nix --check-overrides --json -o ${./build-plan.json} > report.json
  missing=$(jq -r '.missing' report.json)
  if [ "$missing" -gt 0 ]; then
    echo "Missing overrides detected:"
    jq -r '.crates[] | select(.status == "unknown") | "  \(.name) (links=\(.links))"' report.json
    exit 1
  fi
  cp report.json $out
'';
```

## Full working examples

- [`tests/bat/build.nix`](../tests/bat/build.nix) — [bat](https://github.com/sharkdp/bat) (168 crates): zero project-specific overrides
- [`tests/nushell/build.nix`](../tests/nushell/build.nix) — [nushell](https://github.com/nushell/nushell) (519 crates, 29 members): zero overrides
- [`tests/fd/build.nix`](../tests/fd/build.nix) — [fd](https://github.com/sharkdp/fd) (59 crates): zero overrides
- [`tests/ripgrep/build.nix`](../tests/ripgrep/build.nix) — [ripgrep](https://github.com/BurntSushi/ripgrep) (34 crates): zero overrides (pure Rust)
