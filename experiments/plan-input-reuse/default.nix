# Fixture-only consumer. Pass fresh inputs from project.py; do not supply an
# independently cached plannerSource. Even on a hit, src is the new snapshot.
{ inputs, features ? null }:
let
  selection = builtins.fromJSON inputs;
  src = builtins.storePath selection.source;
  plannerSrc = builtins.storePath selection.plannerSource;
  flake = builtins.getFlake ("path:" + toString ../..);
  system = "x86_64-linux";
  pkgs = flake.inputs.nixpkgs.legacyPackages.${system};
  unit2nix = flake.packages.${system}.unit2nix;
  auto = import (flake.outPath + "/lib/auto.nix");
  args = { inherit pkgs unit2nix features; };

  baseline = {
    plan = auto (args // { inherit src; planOnly = true; });
    workspace = auto (args // { inherit src; });
  };
  projected = if selection.source == selection.plannerSource then baseline else rec {
    plan = auto (args // { src = plannerSrc; planOnly = true; });
    workspace = import (flake.outPath + "/lib/build-from-unit-graph.nix") {
      inherit pkgs src;
      resolvedJson = plan;
    };
  };
in
assert builtins.currentSystem == system || throw "plan-input-reuse requires ${system}";
{ inherit baseline projected; }
