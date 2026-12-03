{ snapshot, manifest }:
let
  flake = builtins.getFlake ("path:" + snapshot);
  system = "x86_64-linux";
  pkgs = flake.inputs.nixpkgs.legacyPackages.${system};
  cargo2nix = builtins.getFlake "github:cargo2nix/cargo2nix/a709c74619e1a2b68ed12bb398e12fbe29d69657";
  cpkgs = import flake.inputs.nixpkgs { inherit system; overlays = [ cargo2nix.overlays.default ]; };
  toolchain = pkgs.symlinkJoin {
    name = "lifecycle-rust-${pkgs.rustc.version}";
    version = pkgs.rustc.version;
    paths = [ pkgs.rustc pkgs.cargo ];
  };
  apps = builtins.fromJSON (builtins.readFile manifest);
  path = raw: /. + raw;
  crateBuild = app: (import (path app.generated + /Crate2nix.nix) {
    inherit pkgs;
    rootFeatures = [ "default" ] ++ app.features;
  }).workspaceMembers.${app.member}.build;
  cargoBuild = app: ((cpkgs.rustBuilder.makePackageSet {
    packageFun = import (path app.generated + /Cargo.nix);
    workspaceSrc = path app.source;
    rustToolchain = toolchain;
    release = true;
    rootFeatures = map (feature: "${app.member}/${feature}") ([ "default" ] ++ app.features);
  }).workspace.${app.member} { }).bin;
  aggregate = route: builder: pkgs.runCommand "lifecycle-${route}" { } ''
    mkdir -p "$out/bin"
    ${pkgs.lib.concatMapStringsSep "\n" (app: ''cp -- ${builder app}/bin/${app.bin} "$out/bin/"'') apps}
  '';
in {
  crate = aggregate "crate2nix" crateBuild;
  cargo = aggregate "cargo2nix" cargoBuild;
}
