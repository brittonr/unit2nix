# One independent root graph per binary, like two `cargo build -p` invocations.
{ snapshot, nixpkgs, source, unitPlans ? "", crateSource ? "", cargoPlan ? "", cargo2nix ? "" }:
let
  system = "x86_64-linux";
  checkout = builtins.storePath snapshot;
  pkgs = import (builtins.storePath nixpkgs) { inherit system; config = {}; overlays = []; };
  inherit (pkgs) lib;
  src = /. + source;
  members = [ "edit-app-a" "edit-app-b" ];
  forMembers = lib.genAttrs members;
  unit2nix = (builtins.getFlake ("path:" + snapshot)).packages.${system}.unit2nix;

  unit = forMembers (member: (import (checkout + "/lib/build-from-unit-graph.nix") {
    inherit pkgs src;
    resolvedJson = (/. + unitPlans) + "/${member}.json";
  }).workspaceMembers.${member}.build);

  # Crate2nix's generated expression resolves local sources relative to itself.
  crate = forMembers (member: (import ((/. + crateSource) + "/Crate2nix.nix") {
    inherit pkgs;
  }).workspaceMembers.${member}.build);

  # Keep the compiler and nixpkgs fixed across routes, rather than using the
  # cargo2nix flake's bootstrap compiler for the fixture.
  cargoPkgs = import (builtins.storePath nixpkgs) {
    inherit system;
    config = {};
    overlays = [ (import ((builtins.storePath cargo2nix) + "/overlay") (_: _: {})).cargo2nix ];
  };
  toolchain = pkgs.symlinkJoin {
    name = "edit-rust-${pkgs.rustc.version}";
    inherit (pkgs.rustc) version;
    paths = [ pkgs.rustc pkgs.cargo ];
  };
  cargo = forMembers (member:
    let
      crates = cargoPkgs.rustBuilder.makePackageSet {
        rustToolchain = toolchain;
        packageFun = import (/. + cargoPlan);
        workspaceSrc = src;
        # Select just one app's default, which forwards to its leaf feature.
        rootFeatures = [ "${member}/default" ];
      };
    in (crates.workspace.${member} {}).bin);

  aggregate = route: apps: pkgs.runCommand "edit-aggregate-${route}" {} ''
    mkdir -p "$out/bin"
    ${lib.concatMapStringsSep "\n" (member: ''ln -s ${apps.${member}}/bin/${member} "$out/bin/"'') members}
  '';
in
{
  inherit toolchain unit2nix;
  inherit (pkgs) crate2nix;
  plans = forMembers (member: import (checkout + "/lib/auto.nix") {
    inherit pkgs unit2nix;
    src = builtins.path { path = src; name = "edit-fixture"; };
    package = member;
    planOnly = true;
  });
  builds = lib.mapAttrs aggregate { inherit unit crate cargo; };

  # Reference outputs come from real offline Cargo releases under the same
  # compiler. Run separately, not as additional inputs to timed builds.
  reference = pkgs.runCommandCC "edit-native-reference" {
    nativeBuildInputs = [ pkgs.cargo pkgs.rustc ];
  } ''
    cp -r ${builtins.path { path = src; name = "edit-fixture"; }} source
    chmod -R u+w source
    cd source
    export CARGO_HOME="$PWD/cargo-home"
    mkdir -p "$out"
    ${lib.concatMapStringsSep "\n" (member: ''
      cargo build --release --locked --offline -p ${member}
      target/release/${member} > "$out/${member}.stdout"
    '') members}
  '';
}
