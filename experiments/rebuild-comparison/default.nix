# Compare a warm two-app build before and after a sample source-only edit.
{ snapshot
, sourceManifest
, samplePlans
, editedSamplePlans
, ripgrepPlans
, ripgrepPlan
, editedSrc
, craneSrc ? null
, edited ? false
}:
let
  system = "x86_64-linux";
  frozen = builtins.getFlake ("path:" + snapshot);
  pkgs = frozen.inputs.nixpkgs.legacyPackages.${system};
  inherit (pkgs) lib;
  checkout = frozen.outPath;
  unit2nix = frozen.packages.${system}.unit2nix;

  originalSampleSrc = checkout + "/sample_workspace";
  apps = [
    {
      name = "sample";
      member = "sample-bin";
      bin = "sample-bin";
      src = if edited then builtins.storePath editedSrc else originalSampleSrc;
      generated = if edited then editedSamplePlans else samplePlans;
      unitPlan = originalSampleSrc + "/build-plan.json";
    }
    {
      name = "ripgrep";
      member = "ripgrep";
      bin = "rg";
      src = builtins.storePath (builtins.fromJSON (builtins.readFile sourceManifest)).ripgrep;
      generated = ripgrepPlans;
      unitPlan = ripgrepPlan;
    }
  ];

  buildUnit = app: (import (checkout + "/lib/build-from-unit-graph.nix") {
    inherit pkgs;
    inherit (app) src;
    resolvedJson = app.unitPlan;
  }).workspaceMembers.${app.member}.build;

  # crate2nix resolves local crates relative to the generated expression.
  buildCrate = app: (import (app.generated + "/Crate2nix.nix") {
    inherit pkgs;
  }).workspaceMembers.${app.member}.build;

  cargo2nix = builtins.getFlake "github:cargo2nix/cargo2nix/a709c74619e1a2b68ed12bb398e12fbe29d69657";
  cargoPkgs = import frozen.inputs.nixpkgs {
    inherit system;
    overlays = [ cargo2nix.overlays.default ];
  };
  # Use the same nixpkgs compiler as buildRustCrate, not cargo2nix's toolchain.
  rustToolchain = pkgs.symlinkJoin {
    name = "comparison-rust-${pkgs.rustc.version}";
    inherit (pkgs.rustc) version;
    paths = [ pkgs.rustc pkgs.cargo ];
  };
  buildCargo = app:
    let
      crates = cargoPkgs.rustBuilder.makePackageSet {
        inherit rustToolchain;
        packageFun = import (app.generated + "/Cargo.nix");
        # Cargo.nix uses workspaceSrc + /Cargo.lock; this must be a path.
        workspaceSrc = /. + builtins.unsafeDiscardStringContext app.src;
      };
    in (crates.workspace.${app.member} { }).bin;

  craneLib = import (builtins.storePath craneSrc) { inherit pkgs; };
  buildCrane = app:
    let
      common = {
        # Ripgrep embeds non-Cargo assets; only the edited sample needs filtering.
        src = if app.name == "sample" then craneLib.cleanCargoSource app.src else app.src;
        pname = "rebuild-crane-${app.name}";
        version = "0";
        strictDeps = true;
        doCheck = false;
        cargoExtraArgs = "--locked --package ${app.member} --bin ${app.bin}";
      };
    in craneLib.buildPackage (common // {
      cargoArtifacts = craneLib.buildDepsOnly common;
    });

  aggregate = route: build: pkgs.runCommand "batch-compare-${route}" { } ''
    mkdir -p "$out/bin"
    cp -- ${lib.concatMapStringsSep " " (app: "${build app}/bin/${app.bin}") apps} "$out/bin/"
  '';

  plans = builtins.listToAttrs (map (app: {
    inherit (app) name;
    value = import (checkout + "/lib/auto.nix") {
      inherit pkgs unit2nix;
      inherit (app) src;
      package = app.member;
      planOnly = true;
    };
  }) apps);

  replayFlags = lib.concatStringsSep " " (lib.mapAttrsToList
    (key: value: "--argstr ${key} ${lib.escapeShellArg value}") {
      inherit checkout;
      nixpkgs = "${pkgs.path}";
      apps = builtins.toJSON (map (app: {
        inherit (app) name member bin src;
        planPath = plans.${app.name}.outPath;
      }) apps);
    });

  planLimits = plan: ''
    test "$(wc -c < ${plan})" -le 2097152
    jq -e '(.crates | length) <= 256' ${plan} >/dev/null
  '';
  # One recipe for both arms: the ripgrep planner and replay stay warm.
  producer = pkgs.runCommand "fanout-shared-2.drv" {
    __contentAddressed = true;
    outputHashMode = "text";
    outputHashAlgo = "sha256";
    requiredSystemFeatures = [ "recursive-nix" ];
    nativeBuildInputs = [ pkgs.nix pkgs.jq ];
  } ''
    test "$(nix --version)" = 'nix (Nix) 2.34.6'
    ${planLimits plans.sample}
    ${planLimits plans.ripgrep}
    drv=$(timeout 180 nix-instantiate --extra-experimental-features ca-derivations \
      --option allow-import-from-derivation false --option max-call-depth 1000 ${./replay.nix} \
      ${replayFlags})
    cp -- "$drv" "$out"
  '';
in
assert builtins.currentSystem == system;
{
  inherit plans producer;
  unit = aggregate "unit" buildUnit;
  crate = aggregate "crate" buildCrate;
  cargo = aggregate "cargo" buildCargo;
  dynamic =
    assert builtins.nixVersion == "2.36.0";
    assert builtins ? outputOf;
    pkgs.runCommand "fanout-shared-2-result" { } ''
      ln -s ${builtins.outputOf producer.outPath "out"} "$out"
    '';
} // lib.optionalAttrs (craneSrc != null) {
  crane = aggregate "crane" buildCrane;
}
