{ snapshot, planner, source }:
let
  system = "x86_64-linux";
  frozen = builtins.getFlake ("path:" + snapshot);
  pkgs = frozen.inputs.nixpkgs.legacyPackages.${system};
  src = builtins.storePath source;
  plan = import (builtins.storePath planner + "/lib/auto.nix") {
    inherit pkgs src;
    package = "bat";
    bin = "bat";
    unit2nix = frozen.packages.${system}.unit2nix;
    planOnly = true;
  };
  workspace = import (frozen.outPath + "/lib/build-from-unit-graph.nix") {
    inherit pkgs src;
    resolvedJson = plan;
    skipStalenessCheck = true;
    extraCrateOverrides.onig_sys = _: {
      nativeBuildInputs = [ pkgs.pkg-config ];
      buildInputs = [ pkgs.oniguruma ];
      RUSTONIG_SYSTEM_LIBONIG = "1";
    };
  };
in {
  inherit plan;
  unit = workspace.workspaceMembers.bat.build;
}
