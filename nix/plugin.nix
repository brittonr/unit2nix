{
  lib,
  stdenv,
  nixComponents,
  rustPlatform,
  nightlyToolchain,
  git,
  writeShellScript,
  pkg-config,
  cmake,
  boost,
  nlohmann_json,
}:

let
  # The evaluator's PATH may contain a stable compiler or none at all.
  # Pair nightly Cargo with its matching rustc without changing Nix's environment.
  cargoForPlugin = writeShellScript "unit2nix-plugin-cargo" ''
    export RUSTC=${nightlyToolchain}/bin/rustc
    exec ${nightlyToolchain}/bin/cargo "$@"
  '';

  # Build the Rust static library with a baked-in runtime Cargo path.
  rustLib = rustPlatform.buildRustPackage {
    pname = "unit2nix-plugin-core";
    version = "0.1.0";
    src = lib.cleanSourceWith {
      src = ./..;
      filter = path: type:
        let baseName = builtins.baseNameOf path; in
        (lib.cleanSourceFilter path type)
        && baseName != "target"
        && baseName != "sample_workspace"
        && baseName != "tests"
        && baseName != "openspec"
        && baseName != "result"
        && baseName != "plugin";
    };
    cargoLock.lockFile = ../Cargo.lock;
    nativeCheckInputs = [ git ];

    UNIT2NIX_CARGO_PATH = cargoForPlugin;

    # Only build the static library with FFI symbols, not the binaries.
    buildPhase = ''
      runHook preBuild
      cargo build --release --lib --features ffi
      runHook postBuild
    '';
    
    installPhase = ''
      runHook preInstall
      mkdir -p $out/lib
      cp target/release/libunit2nix.a $out/lib/
      runHook postInstall
    '';
  };
in
stdenv.mkDerivation {
  pname = "unit2nix-plugin";
  version = "0.1.0";

  src = ../plugin;

  nativeBuildInputs = [
    pkg-config
    cmake
  ];

  buildInputs = [
    nixComponents.nix-expr
    boost
    nlohmann_json
  ];

  cmakeFlags = [
    "-DRUST_LIB_DIR=${rustLib}/lib"
  ];

  meta = {
    description = "Nix plugin for unit2nix — resolves Cargo workspaces via unit-graph";
    license = lib.licenses.mit;
    platforms = lib.platforms.linux ++ lib.platforms.darwin;
  };
}
