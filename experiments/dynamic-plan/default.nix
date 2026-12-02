# Bounded experiment for one admitted fixture, not a production builder.
let
  flake = builtins.getFlake ("path:" + toString ../..);
  system = "x86_64-linux";
  pkgs = flake.inputs.nixpkgs.legacyPackages.${system};
  unit2nix = flake.packages.${system}.unit2nix;
  replay = import ./replay.nix;
  args = {
    checkout = flake.outPath;
    nixpkgs = pkgs.path;
  };
  plan = import ../../lib/auto.nix {
    inherit pkgs unit2nix;
    src = flake.outPath + "/sample_workspace";
    package = "sample-bin";
    planOnly = true;
  };
  ifd = replay (args // { planPath = plan.outPath; });
  producer = pkgs.runCommand "unit2nix-dynamic-sample.drv" {
    __contentAddressed = true;
    outputHashMode = "text";
    outputHashAlgo = "sha256";
    requiredSystemFeatures = [ "recursive-nix" ];
    nativeBuildInputs = [ pkgs.nix pkgs.jq ];
  } ''
    test "$(nix --version)" = 'nix (Nix) 2.34.6'
    test "$(wc -c < ${plan})" -le 262144
    jq -e '(.crates | length) <= 64' ${plan} >/dev/null
    drv=$(timeout 60 nix-instantiate --extra-experimental-features ca-derivations \
      --option allow-import-from-derivation false --option max-call-depth 500 \
      ${args.checkout}/experiments/dynamic-plan/replay.nix \
      --argstr checkout ${args.checkout} --argstr nixpkgs ${args.nixpkgs} \
      --argstr planPath ${plan})
    test -f "$drv"
    cp -- "$drv" "$out"
  '';
in
assert builtins.currentSystem == system || throw "dynamic pilot only supports ${system}";
{
  inherit plan ifd producer;
  dynamic =
    assert builtins.nixVersion == "2.36.0" || throw "dynamic pilot requires Nix 2.36.0";
    assert builtins ? outputOf || throw "dynamic-derivations is required";
    pkgs.runCommand "unit2nix-dynamic-sample-result" { } ''
      ln -s ${builtins.outputOf producer.outPath "out"} "$out"
    '';
}
