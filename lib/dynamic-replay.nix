{ nixpkgs, workspace, membersJson, plan }:
let
  parts = builtins.match "(/nix/store/[^/]+)(/.*)?" workspace;
  suffix = builtins.elemAt parts 1;
  src = builtins.storePath (builtins.head parts) + (if suffix == null then "" else suffix);
  pkgs = import (builtins.storePath nixpkgs) { system = "x86_64-linux"; };
  ws = import ./build-from-unit-graph.nix {
    inherit pkgs src;
    members = builtins.fromJSON membersJson;
    resolvedJson = plan;
    skipStalenessCheck = true;
  };
in
assert parts != null || throw "unit2nix: dynamic replay requires a workspace in the Nix store";
pkgs.runCommand "unit2nix-dynamic-workspace" {
  __contentAddressed = true;
  outputHashMode = "recursive";
  outputHashAlgo = "sha256";
} ''
  ln -s ${ws.allWorkspaceMembers} "$out"
''
