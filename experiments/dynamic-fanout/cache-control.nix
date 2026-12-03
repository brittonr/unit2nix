# Independent positive control: one input-addressed output with four runtime
# references. No planner, generated .drv, IFD, or CA output identity is needed.
{ bashPath ? null }:
let
  system = builtins.currentSystem;
  make = name: script: builtins.derivation {
    inherit name system;
    builder = "${builtins.storePath bashPath}/bin/bash";
    args = [ "-e" "-c" script ];
  };
  leaves = builtins.genList (i:
    make "fanout-cache-control-leaf-${toString i}" ''
      printf '%s\n' 'cache control leaf ${toString i}' > "$out"
    ''
  ) 4;
in
{
  # Only evaluated in the preparation store. The private stores get the Bash
  # closure, not a nixpkgs checkout or any of the five fixture outputs.
  shell = (builtins.getFlake ("path:" + toString ../..)).inputs.nixpkgs.legacyPackages.${system}.bash;
  control = assert bashPath != null; make "fanout-cache-control" ''
    printf '%s\n' ${builtins.concatStringsSep " " (map toString leaves)} > "$out"
  '';
}
