{ checkout, nixpkgs, src, name, member, bin, planPath }:
let
  repo = builtins.storePath checkout;
  pkgs = import (builtins.storePath nixpkgs) { system = "x86_64-linux"; };
  workspace = import (repo + "/lib/build-from-unit-graph.nix") {
    inherit pkgs;
    src = if name == "sample" then repo + "/sample_workspace" else builtins.storePath src;
    resolvedJson = planPath;
  };
  app = workspace.workspaceMembers.${member}.build;
in
pkgs.runCommand "fanout-${name}" {
  __contentAddressed = true;
  outputHashMode = "recursive";
  outputHashAlgo = "sha256";
} ''
  mkdir -p "$out/bin"
  cp -- ${app}/bin/${bin} "$out/bin/${bin}"
''
