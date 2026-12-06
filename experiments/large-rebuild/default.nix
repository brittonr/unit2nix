# Paired builds of the same pinned bat checkout (or an edited copy of it).
{ snapshot, source, craneSrc, compileJobs, planFile ? null }:
let
  system = "x86_64-linux";
  frozen = builtins.getFlake ("path:" + snapshot);
  pkgs = frozen.inputs.nixpkgs.legacyPackages.${system};

  # Keep the complete source for both final builds: bat embeds the assets/*.bin
  # files and NOTICE, and its build script reads manpage/completion templates.
  src = builtins.storePath source;
  package = "bat";
  bin = "bat";

  # Only graph discovery needs the CLI's pinned nightly Cargo; both build
  # routes compile bat with the same nixpkgs rustc, Cargo and stdenv.
  plan = import (frozen.outPath + "/lib/auto.nix") {
    inherit pkgs src package bin;
    unit2nix = frozen.packages.${system}.unit2nix;
    planOnly = true;
  };
  unitWorkspace = import (frozen.outPath + "/lib/build-from-unit-graph.nix") {
    inherit pkgs src;
    resolvedJson = if planFile == null then plan else /. + planFile;
    skipStalenessCheck = true;
    # libgit2-sys and libz-sys are already configured by nixpkgs. Force the
    # same system Oniguruma in both routes rather than letting onig_sys vendor it.
    extraCrateOverrides.onig_sys = _: {
      nativeBuildInputs = [ pkgs.pkg-config ];
      buildInputs = [ pkgs.oniguruma ];
      RUSTONIG_SYSTEM_LIBONIG = "1";
    };
  };

  craneLib = import (builtins.storePath craneSrc) { inherit pkgs; };
  craneArgs = {
    # Crane crawls the original tree for manifests. Materialize the filter so
    # it cannot parse bat's syntax-highlighting test fixtures as Cargo metadata.
    src = builtins.path {
      path = src;
      name = "source";
      filter = path: _: toString path != toString src + "/tests";
    };
    pname = "bat-crane";
    # Cargo otherwise inherits --cores (per Nix build), not --max-jobs.
    CARGO_BUILD_JOBS = toString compileJobs;
    version = "0.26.1";
    strictDeps = true;
    doCheck = false;
    CARGO_PROFILE = "release";
    # buildRustCrate uses opt-level=3 and one codegen unit, including for
    # build scripts. Disable Cargo-only fat LTO and let stdenv strip both.
    cargoExtraArgs = pkgs.lib.concatStringsSep " " [
      "--locked --offline --package ${package} --bin ${bin}"
      "--config 'profile.release.lto=\"off\"'"
      "--config 'profile.release.strip=\"none\"'"
      "--config profile.release.build-override.opt-level=3"
      "--config profile.release.build-override.codegen-units=1"
    ];
    nativeBuildInputs = [ pkgs.pkg-config ];
    buildInputs = with pkgs; [ libgit2 oniguruma openssl zlib ];
    env = {
      LIBGIT2_SYS_USE_PKG_CONFIG = "1";
      RUSTONIG_SYSTEM_LIBONIG = "1";
    };
  };

  # Crane computes a dummy tree from Cargo metadata, not the bytes of the real
  # Rust sources or assets. Passing no real-source hooks or lockfile paths
  # keeps this derivation stable across the source-only edit.
  craneDeps = craneLib.buildDepsOnly craneArgs;
in
{
  inherit plan craneDeps;
  unit = unitWorkspace.workspaceMembers.${package}.build;
  crane = craneLib.buildPackage (craneArgs // { cargoArtifacts = craneDeps; });
}
