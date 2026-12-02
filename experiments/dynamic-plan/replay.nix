# Shared by IFD and dynamic routes; the producer instantiates this inside its sandbox.
{
  checkout,
  nixpkgs,
  planPath,
}:
let
  source = builtins.storePath checkout;
  pkgs = import (builtins.storePath nixpkgs) { system = "x86_64-linux"; };
  workspace = import (source + "/lib/build-from-unit-graph.nix") {
    inherit pkgs;
    src = source + "/sample_workspace";
    resolvedJson = planPath;
  };
  app = workspace.workspaceMembers.sample-bin.build;
in
pkgs.runCommand "unit2nix-dynamic-sample" {
  __contentAddressed = true;
  outputHashMode = "recursive";
  outputHashAlgo = "sha256";
} ''
  mkdir -p "$out/bin"
  cp -- ${app}/bin/sample-bin "$out/bin/sample-bin"
''
