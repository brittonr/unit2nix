# unit2nix built-in crate overrides.
#
# These supplement nixpkgs' defaultCrateOverrides with overrides for common
# -sys crates that nixpkgs doesn't cover (or covers inadequately for
# buildRustCrate). The merge order is:
#
#   pkgs.defaultCrateOverrides  →  unit2nix overrides  →  user extraCrateOverrides
#
# Each entry is a function: attrs -> { nativeBuildInputs, buildInputs, ... }
# matching the buildRustCrate override convention.

{ pkgs }:

let
  inherit (pkgs) lib;
  registry = builtins.fromJSON (builtins.readFile ./crate-overrides.json);

  # Crates whose `links` field is Rust-internal and never needs native library
  # overrides. Used to suppress eval-time "missing override" warnings.
  knownNoOverrideSet = lib.genAttrs registry.knownNoOverride (_: true);

  # The locked Darwin stdenv already supplies the SDK and its frameworks.
  overrides = {
    # --- Crates NOT in nixpkgs defaultCrateOverrides ---

    # ring: crypto library with assembly routines compiled via cc.
    # Needs perl for its build script. Do NOT set RING_PREGENERATE_ASM —
    # that tries to regenerate asm and fails when pregenerated/ dir exists.
    ring = attrs: {
      nativeBuildInputs = [ pkgs.perl ];
    };

    # tikv-jemalloc-sys: vendors and builds jemalloc from source.
    # Needs make for the vendored C build.
    tikv-jemalloc-sys = attrs: {
      nativeBuildInputs = [ pkgs.gnumake ];
    };

    # onig_sys: Oniguruma regex library bindings.
    onig_sys = attrs: {
      nativeBuildInputs = [ pkgs.pkg-config ];
      buildInputs = [ pkgs.oniguruma ];
    };

    # librocksdb-sys: RocksDB bindings. Can vendor or use system lib.
    librocksdb-sys = attrs: {
      nativeBuildInputs = [ pkgs.cmake ];
      buildInputs = [ pkgs.rocksdb ];
      ROCKSDB_LIB_DIR = "${pkgs.rocksdb}/lib";
    };

    # zstd-sys: Zstandard compression. Common in CLI tools.
    # The "bindgen" feature is ON by default, so the build script runs
    # bindgen to generate Rust FFI bindings, which needs libclang.
    zstd-sys = attrs: {
      nativeBuildInputs = [ pkgs.pkg-config ];
      buildInputs = [ pkgs.zstd ];
      LIBCLANG_PATH = "${pkgs.llvmPackages.libclang.lib}/lib";
    };

    # bzip2-sys: bzip2 compression.
    bzip2-sys = attrs: {
      nativeBuildInputs = [ pkgs.pkg-config ];
      buildInputs = [ pkgs.bzip2 ];
    };

    # lzma-sys: LZMA/XZ compression.
    lzma-sys = attrs: {
      nativeBuildInputs = [ pkgs.pkg-config ];
      buildInputs = [ pkgs.xz ];
    };

    # clang-sys: libclang FFI used by bindgen.
    # Needs LIBCLANG_PATH so its build.rs can locate the shared library.
    clang-sys = attrs: {
      LIBCLANG_PATH = "${pkgs.llvmPackages.libclang.lib}/lib";
    };

    # liblzma-sys: XZ/LZMA compression (distinct from lzma-sys).
    # Uses cc + pkg-config to find or vendor liblzma.
    liblzma-sys = attrs: {
      nativeBuildInputs = [ pkgs.pkg-config ];
      buildInputs = [ pkgs.xz ];
    };

    # jemalloc-sys: jemalloc allocator (non-tikv variant).
    jemalloc-sys = attrs: {
      nativeBuildInputs = [ pkgs.gnumake ];
    };
  };
in
{
  # Set of crate names that have `links` but need no native override.
  # Exported so build-from-unit-graph.nix can suppress warnings for these.
  knownNoOverride = knownNoOverrideSet;

  # Check both exact crate name matches and links value prefix patterns.
  isKnownNoOverride =
    crateName: linksValue:
    knownNoOverrideSet ? ${crateName}
    || builtins.any (prefix: lib.hasPrefix prefix linksValue) registry.knownNoOverridePrefixes;

  # Do not let the CLI's embedded notes drift from the Nix implementations.
  # attrNames returns sorted names without evaluating the override functions.
  overrides =
    assert lib.assertMsg (builtins.attrNames overrides == builtins.attrNames registry.builtIns)
      "unit2nix: built-in override names in crate-overrides.nix and crate-overrides.json must match";
    overrides;
}
