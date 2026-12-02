# Compare one aggregate build with independent Cargo planners.
{ count ? 4, sourceManifest ? null }:
let
  snapshot = builtins.getFlake ("path:" + toString ../..);
  system = "x86_64-linux";
  pkgs = snapshot.inputs.nixpkgs.legacyPackages.${system};
  inherit (pkgs) lib;
  unit2nix = snapshot.packages.${system}.unit2nix;
  replay = import ./replay.nix;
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
      args = { inherit name member bin; src = toString input; checkout = snapshot.outPath; nixpkgs = "${pkgs.path}"; };
      flags = lib.concatStringsSep " " (lib.mapAttrsToList (key: value: "--argstr ${key} ${lib.escapeShellArg value}") args);
      producer = pkgs.runCommand "fanout-${name}.drv" {
        __contentAddressed = true;
        outputHashMode = "text";
        outputHashAlgo = "sha256";
        requiredSystemFeatures = [ "recursive-nix" ];
        nativeBuildInputs = [ pkgs.nix pkgs.jq ];
      } ''
        test "$(nix --version)" = 'nix (Nix) 2.34.6'
        test "$(wc -c < ${plan})" -le 2097152
        jq -e '(.crates | length) <= 256' ${plan} >/dev/null
        drv=$(timeout 90 nix-instantiate --extra-experimental-features ca-derivations \
          --option allow-import-from-derivation false --option max-call-depth 1000 \
          ${snapshot.outPath}/experiments/dynamic-fanout/replay.nix ${flags} --argstr planPath ${plan})
        cp -- "$drv" "$out"
      '';
    in {
      inherit name plan producer src;
      ifd = replay (args // { planPath = plan.outPath; });
      dynamic = builtins.outputOf producer.outPath "out";
    };
  graphs = map make (lib.take count ordered);
  aggregate = route: pkgs.runCommand "fanout-${route}-${toString count}" { } ''
    mkdir -p "$out/bin"
    ${lib.concatMapStringsSep "\n" (graph: ''ln -s ${graph.${route}}/bin/* "$out/bin/"'') graphs}
  '';
in
assert builtins.currentSystem == system;
assert builtins.elem count [ 1 2 4 ];
{
  sources = builtins.listToAttrs (map (g: { inherit (g) name; value = g.src; }) graphs);
  plans = builtins.listToAttrs (map (g: { inherit (g) name; value = g.plan; }) graphs);
  producers = builtins.listToAttrs (map (g: { inherit (g) name; value = g.producer; }) graphs);
  ifdGraphs = builtins.listToAttrs (map (g: { inherit (g) name; value = g.ifd; }) graphs);
  ifd = aggregate "ifd";
  dynamic = assert builtins.nixVersion == "2.36.0"; assert builtins ? outputOf; aggregate "dynamic";
}
