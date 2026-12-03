# Instantiate the same two-app aggregate for the original and edited sources.
{ checkout, nixpkgs, apps }:
let
  repo = builtins.storePath checkout;
  pkgs = import (builtins.storePath nixpkgs) { system = "x86_64-linux"; };
  ca = {
    __contentAddressed = true;
    outputHashMode = "recursive";
    outputHashAlgo = "sha256";
  };

  # The original sample is a subdirectory of the checkout; the edited
  # sample and ripgrep are store roots. Retain the store reference either way.
  storeSource = value:
    let
      parts = builtins.match "(/nix/store/[^/]+)(/.*)?" value;
      suffix = builtins.elemAt parts 1;
    in builtins.storePath (builtins.head parts) + (if suffix == null then "" else suffix);

  replay = { name, member, bin, src, planPath }:
    let
      workspace = import (repo + "/lib/build-from-unit-graph.nix") {
        inherit pkgs;
        src = storeSource src;
        resolvedJson = planPath;
      };
      app = workspace.workspaceMembers.${member}.build;
    in pkgs.runCommand "fanout-${name}" ca ''
      mkdir -p "$out/bin"
      cp -- ${app}/bin/${bin} "$out/bin/${bin}"
    '';
  appDrvs = map replay (builtins.fromJSON apps);
in
pkgs.runCommand "fanout-shared-2" ca ''
  mkdir -p "$out/bin"
  ${pkgs.lib.concatMapStringsSep "\n" (app: ''ln -s ${app}/bin/* "$out/bin/"'') appDrvs}
''
