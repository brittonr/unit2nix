# Compare one aggregate build with independent Cargo planners.
{ count ? 4, sourceManifest ? null, workload ? null, producerMode ? "control", profileProducer ? false }:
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
  planSizeLimit = graph: ''test "$(wc -c < ${graph.plan})" -le 2097152'';
  planLimits = graph: ''
    ${planSizeLimit graph}
    jq -e '(.crates | length) <= ${toString graph.maxCrates}' ${graph.plan} >/dev/null
  '';
  producerVersion = "test \"$(nix --version)\" = 'nix (Nix) 2.34.6'";
  producerAttrs = {
    __contentAddressed = true;
    outputHashMode = "text";
    outputHashAlgo = "sha256";
    requiredSystemFeatures = [ "recursive-nix" ];
  };
  mkProducer = name: command: pkgs.runCommand "${name}.drv" (producerAttrs // {
    nativeBuildInputs = [ pkgs.nix pkgs.jq ];
  }) (command + "\n");
  instantiate = seconds: ''timeout ${toString seconds} nix-instantiate --extra-experimental-features ca-derivations \
    --option allow-import-from-derivation false --option max-call-depth 1000'';
  apps = rec {
    sample = {
      name = "sample";
      member = "sample-bin";
      bin = "sample-bin";
      src = if paths ? sample then builtins.storePath paths.sample else snapshot.outPath + "/sample_workspace";
      staticPlan = snapshot.outPath + "/sample_workspace/build-plan.json";
    };
    ripgrep = {
      name = "ripgrep";
      member = "ripgrep";
      bin = "rg";
      src = pkgs.fetchFromGitHub {
        owner = "BurntSushi"; repo = "ripgrep"; rev = "4519153e5e461527f4bca45b042fff45c4ec6fb9";
        hash = "sha256-sU3qM0qgiEPdBSOVXp/5Nt0m8g8xthuvYO+EPAm/MLQ=";
      };
      staticPlan = snapshot.outPath + "/tests/ripgrep/build-plan.json";
    };
    ripgrep-pcre2 = ripgrep // {
      name = "ripgrep-pcre2";
      sourceKey = "ripgrep";
      features = [ "pcre2" ];
      # The checked-in ripgrep plan omits the optional PCRE2 graph.
      staticPlan = null;
    };
    fd = {
      name = "fd";
      member = "fd-find";
      bin = "fd";
      src = pkgs.fetchFromGitHub {
        owner = "sharkdp"; repo = "fd"; rev = "c60d0076db720529ba4df167f6130297f4469d11";
        hash = "sha256-gi54cDL3qm01qaV9vlMWjyYbLUxicPFIAjji3DxXkAs=";
      };
      # The checked-in v1 plan lost the binary's default feature flags.
      staticPlan = null;
    };
    bat = {
      name = "bat";
      member = "bat";
      bin = "bat";
      src = pkgs.fetchFromGitHub {
        owner = "sharkdp"; repo = "bat"; rev = "908b1f22d1a45f93ac5400b3017df11e459d3013";
        hash = "sha256-B22j2UvDj1d6Jdst/PtMAu2Z9ISz+JNiphQyjZNzX+Y=";
      };
      staticPlan = snapshot.outPath + "/tests/bat/build-plan.json";
      buildInputs = [ pkgs.libgit2 pkgs.oniguruma pkgs.zlib ];
    };
    nushell = {
      name = "nushell";
      member = "nu";
      bin = "nu";
      src = pkgs.fetchFromGitHub {
        owner = "nushell"; repo = "nushell"; rev = "14f030b9836e87f9436955c677aefe493dbec444";
        hash = "sha256-OBbm6x9ohOKcfBuI2ElcXN1JAVbaI229Gec6+tF+BxY=";
      };
      # The checked-in v1 plan lost the binary's default feature flags.
      staticPlan = null;
      buildInputs = [ pkgs.sqlite ];
      nativeBuildInputs = [ pkgs.python3 ];
      # The pinned default graph has more than 500 crates.
      maxCrates = 768;
      evalSeconds = 180;
    };
  };
  ordered = map (name: apps.${name}) [ "sample" "ripgrep" "fd" "bat" ];
  batches = {
    batch-1 = lib.take 1 ordered;
    batch-2 = lib.take 2 ordered;
    batch-4 = ordered;
  };
  selected =
    if workload == null then lib.take count ordered
    else if builtins.hasAttr workload batches then batches.${workload}
    else if builtins.hasAttr workload apps then [ apps.${workload} ]
    else throw "dynamic-fanout: unknown workload ${workload}";
  label = if workload == null then toString count else workload;
  paths = if sourceManifest == null then { } else builtins.fromJSON (builtins.readFile sourceManifest);
  make = { name, member, bin, src, staticPlan, sourceKey ? name, features ? [ ],
    buildInputs ? [ ], nativeBuildInputs ? [ ], maxCrates ? 256, evalSeconds ? 90 }:
    let
      input = if name == "sample" then src else builtins.storePath
        (paths.${name} or (paths.${sourceKey} or (throw "dynamic-fanout: missing sourceManifest entry for ${name}")));
      plan = import ../../lib/auto.nix {
        inherit pkgs unit2nix;
        src = input;
        package = member;
        features = if features == [ ] then null else lib.concatStringsSep "," features;
        planOnly = true;
      };
      replayArgs = { inherit name member bin; src = toString input; planPath = plan.outPath; };
      producer = mkProducer "fanout-${name}" ''
        ${producerVersion}
        ${planLimits { inherit plan maxCrates; }}
        drv=$(${instantiate evalSeconds} ${snapshot.outPath}/experiments/dynamic-fanout/replay.nix \
          ${replayFlags (replayContext // replayArgs)})
        cp -- "$drv" "$out"
      '';
    in {
      inherit name bin features plan producer replayArgs src maxCrates evalSeconds;
      inherit staticPlan;
      ifd = replay (replayContext // replayArgs);
      static = replay (replayContext // replayArgs // { planPath = staticPlan; });
      brp = pkgs.rustPlatform.buildRustPackage {
        name = "lifecycle-brp-${name}";
        src = input;
        cargoLock.lockFile = input + "/Cargo.lock";
        cargoBuildFlags = [ "--locked" "--package" member "--bin" bin ];
        buildFeatures = features;
        doCheck = false;
        auditable = false;
        inherit buildInputs;
        nativeBuildInputs = nativeBuildInputs ++ lib.optional (buildInputs != [ ]) pkgs.pkg-config;
      };
      dynamic = builtins.outputOf producer.outPath "out";
    };
  graphs = map make selected;
  sharedName = "fanout-shared-${label}";
  # Emit one text-addressed aggregate .drv; its inputs are the unchanged app drvs.
  # Nix only permits one `out` for producers whose name ends in .drv.
  lean = producerMode == "lean";
  phase = name: lib.optionalString profileProducer ''
    printf 'fanout-producer-phase %s %s %s\n' '${producerMode}' '${name}' "$EPOCHREALTIME" >&2
  '';
  sharedApps = map (g: g.replayArgs // lib.optionalAttrs lean { inherit (g) maxCrates; }) graphs;
  sharedCommand = ''
    ${phase "start"}${producerVersion}
    ${phase "version"}${lib.concatMapStringsSep "\n" (if lean then planSizeLimit else planLimits) graphs}
    ${phase "guards"}drv=$(${instantiate (lib.foldl' (total: graph: total + graph.evalSeconds) 0 graphs)} ${snapshot.outPath}/experiments/dynamic-fanout/shared-replay.nix \
      ${replayFlags (replayContext // { apps = builtins.toJSON sharedApps; })})
    ${phase "replay"}cp -- "$drv" "$out"
  '' + phase "copy";
  # Keep Nix's normal .drv registration; only skip stdenv setup and jq.
  sharedProducer = if lean then builtins.derivation (producerAttrs // {
    name = "${sharedName}.drv";
    inherit system;
    builder = "${pkgs.bashNonInteractive}/bin/bash";
    args = [ "-ec" sharedCommand ];
    PATH = lib.makeBinPath [ pkgs.coreutils pkgs.nix ];
  }) else mkProducer sharedName sharedCommand;
  aggregate = route: pkgs.runCommand "fanout-${route}-${label}" { } ''
    mkdir -p "$out/bin"
    ${lib.concatMapStringsSep "\n" (graph:
      let bin = if route == "brp" then graph.bin else "*";
      in ''ln -s ${graph.${route}}/bin/${bin} "$out/bin/"'') graphs}
  '';
  requireDynamic = value:
    assert builtins.nixVersion == "2.36.0";
    assert builtins ? outputOf;
    value;
in
assert builtins.currentSystem == system;
assert workload != null || builtins.elem count [ 1 2 4 ];
assert builtins.elem producerMode [ "control" "lean" ] || throw "dynamic-fanout: unknown producerMode ${producerMode}";
{
  sources = builtins.listToAttrs (map (g: { inherit (g) name; value = g.src; }) graphs);
  plans = builtins.listToAttrs (map (g: { inherit (g) name; value = g.plan; }) graphs);
  producers = builtins.listToAttrs (map (g: { inherit (g) name; value = g.producer; }) graphs);
  ifdGraphs = builtins.listToAttrs (map (g: { inherit (g) name; value = g.ifd; }) graphs);
  binaries = map (g: g.bin) graphs;
  features = builtins.listToAttrs (map (g: { inherit (g) name; value = g.features; }) graphs);
  brp = aggregate "brp";
  ifd = aggregate "ifd";
  dynamic = requireDynamic (aggregate "dynamic");
  inherit sharedProducer;
  shared = requireDynamic (pkgs.runCommand "${sharedName}-result" { } ''
    ln -s ${builtins.outputOf sharedProducer.outPath "out"} "$out"
  '');
} // lib.optionalAttrs (builtins.all (g: g.staticPlan != null) graphs) {
  static = aggregate "static";
}
