# Compare one aggregate build with independent Cargo planners.
{ count ? 4, sourceManifest ? null }:
let
  snapshot = builtins.getFlake ("path:" + toString ../..);
  system = "x86_64-linux";
  pkgs = snapshot.inputs.nixpkgs.legacyPackages.${system};
  inherit (pkgs) lib;
  unit2nix = snapshot.packages.${system}.unit2nix;
  replay = import ./replay.nix;
  replayContext = { checkout = snapshot.outPath; nixpkgs = "${pkgs.path}"; };
  replayFlags = args: lib.concatStringsSep " " (lib.mapAttrsToList
    (key: value: "--argstr ${key} ${lib.escapeShellArg value}") args);
  planLimits = plan: ''
    test "$(wc -c < ${plan})" -le 2097152
    jq -e '(.crates | length) <= 256' ${plan} >/dev/null
  '';
  mkProducer = name: command: pkgs.runCommand "${name}.drv" {
    __contentAddressed = true;
    outputHashMode = "text";
    outputHashAlgo = "sha256";
    requiredSystemFeatures = [ "recursive-nix" ];
    nativeBuildInputs = [ pkgs.nix pkgs.jq ];
  } ''
    test "$(nix --version)" = 'nix (Nix) 2.34.6'
    ${command}
  '';
  instantiate = seconds: ''timeout ${toString seconds} nix-instantiate --extra-experimental-features ca-derivations \
    --option allow-import-from-derivation false --option max-call-depth 1000'';
  ordered = [
    { name = "sample"; member = "sample-bin"; bin = "sample-bin"; src = snapshot.outPath + "/sample_workspace"; }
    { name = "ripgrep"; member = "ripgrep"; bin = "rg"; src = pkgs.fetchFromGitHub {
      owner = "BurntSushi"; repo = "ripgrep"; rev = "4519153e5e461527f4bca45b042fff45c4ec6fb9";
      hash = "sha256-sU3qM0qgiEPdBSOVXp/5Nt0m8g8xthuvYO+EPAm/MLQ=";
    }; }
    { name = "fd"; member = "fd-find"; bin = "fd"; src = pkgs.fetchFromGitHub {
      owner = "sharkdp"; repo = "fd"; rev = "c60d0076db720529ba4df167f6130297f4469d11";
      hash = "sha256-gi54cDL3qm01qaV9vlMWjyYbLUxicPFIAjji3DxXkAs=";
    }; }
    { name = "bat"; member = "bat"; bin = "bat"; src = pkgs.fetchFromGitHub {
      owner = "sharkdp"; repo = "bat"; rev = "908b1f22d1a45f93ac5400b3017df11e459d3013";
      hash = "sha256-B22j2UvDj1d6Jdst/PtMAu2Z9ISz+JNiphQyjZNzX+Y=";
    }; }
  ];
  paths = if sourceManifest == null then { } else builtins.fromJSON (builtins.readFile sourceManifest);
  make = { name, member, bin, src }:
    let
      input = if name == "sample" then src else builtins.storePath paths.${name};
      plan = import ../../lib/auto.nix {
        inherit pkgs unit2nix;
        src = input;
        package = member;
        planOnly = true;
      };
      replayArgs = { inherit name member bin; src = toString input; planPath = plan.outPath; };
      producer = mkProducer "fanout-${name}" ''
        ${planLimits plan}
        drv=$(${instantiate 90} ${snapshot.outPath}/experiments/dynamic-fanout/replay.nix \
          ${replayFlags (replayContext // replayArgs)})
        cp -- "$drv" "$out"
      '';
    in {
      inherit name plan producer replayArgs src;
      ifd = replay (replayContext // replayArgs);
      dynamic = builtins.outputOf producer.outPath "out";
    };
  graphs = map make (lib.take count ordered);
  sharedName = "fanout-shared-${toString count}";
  # Emit one text-addressed aggregate .drv; its inputs are the unchanged app drvs.
  # Nix only permits one `out` for producers whose name ends in .drv.
  sharedProducer = mkProducer sharedName ''
    ${lib.concatMapStringsSep "\n" (g: planLimits g.plan) graphs}
    drv=$(${instantiate (90 * count)} ${snapshot.outPath}/experiments/dynamic-fanout/shared-replay.nix \
      ${replayFlags (replayContext // { apps = builtins.toJSON (map (g: g.replayArgs) graphs); })})
    cp -- "$drv" "$out"
  '';
  aggregate = route: pkgs.runCommand "fanout-${route}-${toString count}" { } ''
    mkdir -p "$out/bin"
    ${lib.concatMapStringsSep "\n" (graph: ''ln -s ${graph.${route}}/bin/* "$out/bin/"'') graphs}
  '';
  requireDynamic = value:
    assert builtins.nixVersion == "2.36.0";
    assert builtins ? outputOf;
    value;
in
assert builtins.currentSystem == system;
assert builtins.elem count [ 1 2 4 ];
{
  sources = builtins.listToAttrs (map (g: { inherit (g) name; value = g.src; }) graphs);
  plans = builtins.listToAttrs (map (g: { inherit (g) name; value = g.plan; }) graphs);
  producers = builtins.listToAttrs (map (g: { inherit (g) name; value = g.producer; }) graphs);
  ifdGraphs = builtins.listToAttrs (map (g: { inherit (g) name; value = g.ifd; }) graphs);
  ifd = aggregate "ifd";
  dynamic = requireDynamic (aggregate "dynamic");
  inherit sharedProducer;
  shared = requireDynamic (pkgs.runCommand "${sharedName}-result" { } ''
    ln -s ${builtins.outputOf sharedProducer.outPath "out"} "$out"
  '');
}
