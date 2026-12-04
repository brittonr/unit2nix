# The recursive evaluator instantiates this aggregate without building its apps.
{ checkout, nixpkgs, apps }:
let
  pkgs = import (builtins.storePath nixpkgs) { system = "x86_64-linux"; };
  replay = import ./replay.nix;
  checkApp = app:
    if !(app ? maxCrates) then app else
    let
      # Match build-from-unit-graph's file reader. Reuse this value for replay
      # so the lean producer checks the crate budget without a second parser.
      plan = builtins.fromJSON (builtins.unsafeDiscardStringContext (builtins.readFile app.planPath));
    in
    assert builtins.length (builtins.attrNames plan.crates) <= app.maxCrates
      || throw "dynamic-fanout: too many crates in ${app.name} (limit ${toString app.maxCrates})";
    builtins.removeAttrs app [ "maxCrates" ] // { resolvedData = plan; };
  checkedApps = map checkApp (builtins.fromJSON apps);
  appDrvs = map (app: replay (app // { inherit checkout nixpkgs pkgs; })) checkedApps;
in
assert builtins.all (app: builtins.seq app true) checkedApps;
pkgs.runCommand "fanout-shared-${toString (builtins.length appDrvs)}" {
  __contentAddressed = true;
  outputHashMode = "recursive";
  outputHashAlgo = "sha256";
} ''
  mkdir -p "$out/bin"
  ${pkgs.lib.concatMapStringsSep "\n" (app: ''ln -s ${app}/bin/* "$out/bin/"'') appDrvs}
''
