{ checkout
, nixpkgs
, src
, name
, member
, bin
, planPath
, resolvedData ? null
, pkgs ? import (builtins.storePath nixpkgs) { system = "x86_64-linux"; }
}:
let
  repo = builtins.storePath checkout;
  workspace = import (repo + "/lib/build-from-unit-graph.nix") {
    inherit pkgs;
    src = if name == "sample" && src == checkout + "/sample_workspace"
      then repo + "/sample_workspace"
      else builtins.storePath src;
    resolvedJson = planPath;
    inherit resolvedData;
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
