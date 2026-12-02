# Consumed by replay.sh. The repository lock pins both nixpkgs and rust-overlay.
{
  mode,
  member ? "fixture-build",
  plan ? "",
}:
let
  unit2nix = builtins.getFlake ("path:" + toString ../..);
  buildPkgs = unit2nix.inputs.nixpkgs.legacyPackages.${builtins.currentSystem};
  isCross = mode == "cross";
  pkgs = if isCross then buildPkgs.pkgsCross.aarch64-multiplatform else buildPkgs;
  platform = pkgs.stdenv.hostPlatform;
  inherit (buildPkgs) lib;
  unit2nixPkgs = (unit2nix.overlays.default buildPkgs buildPkgs).unit2nix;
  toolchain = unit2nixPkgs.nightlyToolchain.override {
    targets = lib.optional isCross "aarch64-unknown-linux-gnu";
  };
  runner = lib.optionalString isCross (platform.emulator buildPkgs + " ");
  execute = buildPkgs.writeShellScriptBin "execute-fixture" ''
    exec ${runner}"$@"
  '';
  cargoCc = if isCross then pkgs.stdenv.cc else buildPkgs.stdenv.cc;
  cargoLinker = "${cargoCc}/bin/${cargoCc.targetPrefix}cc";
  src = ./workspace;
  resolvedData = builtins.fromJSON (builtins.readFile plan);
  wsFor = data: import ../../lib/build-from-unit-graph.nix {
    inherit pkgs src;
    buildRustCrateForPkgs = p: p.buildRustCrate.override { rustc = toolchain; cargo = toolchain; };
    resolvedData = data;
  };
  ws = wsFor resolvedData;
  helperId = lib.findFirst (id: resolvedData.crates.${id}.crateName == "configured-helper")
    (throw "missing configured-helper in plan") (builtins.attrNames resolvedData.crates);
  helper = resolvedData.crates.${helperId};
  collapsed = wsFor (resolvedData // {
    crates = resolvedData.crates // {
      # Simulate a union that exposes the host-only feature and dependency to the runtime.
      ${helperId} = helper // {
        features = lib.unique (helper.features ++ helper.host.features);
        dependencies = helper.dependencies ++ helper.host.dependencies;
      };
    };
  });
  testBuild = ws.test.workspaceMembers.${member}.build;
  testBin = testBuild.override { buildTests = true; };
in
{
  tools = buildPkgs.symlinkJoin {
    name = "configured-context-fixture-tools";
    paths = [ toolchain execute buildPkgs.jq unit2nixPkgs.cli ];
    postBuild = ''
      ln -s ${cargoLinker} "$out/bin/fixture-linker"
      ln -s ${buildPkgs.stdenv.cc}/bin/cc "$out/bin/cc"
    '';
  };
  inherit testBuild;
  build = ws.workspaceMembers.${member}.build;
  control = collapsed.workspaceMembers.${member}.build;
  check = if !isCross then ws.test.check.${member} else buildPkgs.runCommand "check-${member}-cross" { } ''
    export CARGO_MANIFEST_DIR=${src}/${member}
    cd "$CARGO_MANIFEST_DIR"
    export RUST_TEST_NOCAPTURE=1
    ran=0
    for binary in "${testBin}"/tests/*; do
      if [ -f "$binary" ] && [ -x "$binary" ]; then
        ${execute}/bin/execute-fixture "$binary"
        ran=1
      fi
    done
    test "$ran" -eq 1
    touch "$out"
  '';
}
