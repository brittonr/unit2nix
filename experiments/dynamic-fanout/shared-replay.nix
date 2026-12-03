# The recursive evaluator instantiates this aggregate without building its apps.
{ checkout, nixpkgs, apps }:
let
  pkgs = import (builtins.storePath nixpkgs) { system = "x86_64-linux"; };
  replay = import ./replay.nix;
  appDrvs = map (app: replay (app // { inherit checkout nixpkgs pkgs; })) (builtins.fromJSON apps);
in
pkgs.runCommand "fanout-shared-${toString (builtins.length appDrvs)}" {
  __contentAddressed = true;
  outputHashMode = "recursive";
  outputHashAlgo = "sha256";
} ''
  mkdir -p "$out/bin"
  ${pkgs.lib.concatMapStringsSep "\n" (app: ''ln -s ${app}/bin/* "$out/bin/"'') appDrvs}
''
